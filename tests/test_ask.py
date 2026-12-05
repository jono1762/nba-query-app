"""Answering a question end to end, with a fake AI and a real read-only connection."""

import json
import time
from collections.abc import Callable
from datetime import date

import psycopg
import pytest
from conftest import NbaData

from nba_query_app.llm.client import (
    LlmError,
    LlmQuotaError,
    LlmReply,
    LlmUnavailableError,
    Usage,
)
from nba_query_app.query.ask import (
    MAX_QUESTION_LENGTH,
    QUESTION_SECONDS,
    UNGROUNDED_ANSWER,
    TwoStepAnswerer,
)
from nba_query_app.query.prompt import ANSWER_INSTRUCTIONS, SQL_REPLY_SCHEMA

ConnectAs = Callable[[str], psycopg.Connection]
TOP_SCORER = (
    "SELECT p.full_name, s.pts FROM player_game_stats s JOIN players p USING (player_id) "
    "ORDER BY s.pts DESC LIMIT 1"
)


class FakeLlm:
    """Replies with the given texts (or raises the given errors) in order, recording calls."""

    def __init__(self, *outcomes: str | Exception) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict] = []

    def generate(
        self,
        *,
        system: str,
        prompt: str,
        json_schema: dict | None = None,
        timeout: float | None = None,
    ) -> LlmReply:
        self.calls.append(
            {"system": system, "prompt": prompt, "json_schema": json_schema, "timeout": timeout}
        )
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return LlmReply(outcome, "fake-model", Usage(100, 10, 1), 0.01)


def sql_reply(sql: str, answerable: bool = True, reason: str = "From the box scores.") -> str:
    return json.dumps({"answerable": answerable, "reason": reason, "sql": sql})


@pytest.fixture
def reader(connect_as: ConnectAs, nba_data: NbaData) -> psycopg.Connection:
    """A read-only connection to a database holding one game, with Luka Doncic in it."""
    nba_data.player(1629029, "Luka Doncic")
    nba_data.player(2, "Someone Else")
    nba_data.game("g1", "2025-26", game_date="2026-01-26")
    nba_data.stats("g1", 1629029, 1, won=True, pts=73, fgm=25, ftm=12)
    nba_data.stats("g1", 2, 2, won=False, pts=20, fgm=8, ftm=4)
    nba_data.conn.execute("UPDATE nba.meta SET latest_game_date = '2026-01-26'")
    return connect_as("nba_reader")


def answerer(llm: FakeLlm, conn: psycopg.Connection) -> TwoStepAnswerer:
    return TwoStepAnswerer(llm, conn, today=lambda: date(2026, 11, 23))


def test_answered_question(reader: psycopg.Connection) -> None:
    llm = FakeLlm(sql_reply(TOP_SCORER), "Luka Doncic scored 73 points.")

    answer = answerer(llm, reader).ask("  Who scored the most points in a game? ")

    assert answer.status == "answered"
    assert answer.text == "Luka Doncic scored 73 points."
    assert answer.question == "Who scored the most points in a game?"
    assert answer.sql == TOP_SCORER
    assert (answer.columns, answer.rows, answer.truncated) == (
        ["full_name", "pts"],
        [("Luka Doncic", 73)],
        False,
    )
    assert (answer.model, answer.llm_calls, answer.usage) == ("fake-model", 2, Usage(200, 20, 2))


def test_first_call_asks_for_sql_with_the_date_season_and_no_accents(
    reader: psycopg.Connection,
) -> None:
    llm = FakeLlm(sql_reply(TOP_SCORER), "answer")

    answerer(llm, reader).ask("How many points did Luka Dončić score?")

    first = llm.calls[0]
    assert first["json_schema"] == SQL_REPLY_SCHEMA
    assert "TABLE nba.player_game_stats" in first["system"]
    assert (
        "Today is 2026-11-23 (US Eastern time). The current season is 2026-27." in first["prompt"]
    )
    assert "newest game in the database was played on 2026-01-26" in first["prompt"]
    assert first["prompt"].endswith("Question: How many points did Luka Doncic score?")


def test_second_call_gets_only_the_question_sql_and_rows(reader: psycopg.Connection) -> None:
    llm = FakeLlm(sql_reply(TOP_SCORER), "answer")

    answerer(llm, reader).ask("Who scored the most?")

    second = llm.calls[1]
    assert second["system"] == ANSWER_INSTRUCTIONS
    assert second["json_schema"] is None
    assert "Question: Who scored the most?" in second["prompt"]
    assert "Query note: From the box scores." in second["prompt"]
    assert "Luka Doncic | 73" in second["prompt"]
    assert "TABLE nba" not in second["prompt"]


def test_the_recording_note_follows_the_first_calls_note(
    reader: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = []

    def fake_note(conn: psycopg.Connection, sql: str, result: object, partly: object) -> str:
        seen.append((sql, partly))
        return "Steals were recorded from 1970-71."

    monkeypatch.setattr("nba_query_app.query.ask.recording_note", fake_note)
    llm = FakeLlm(sql_reply(TOP_SCORER, reason="Assuming Luka Doncic."), "answer")

    answerer(llm, reader).ask("Who scored the most?")

    assert seen == [(TOP_SCORER, {})]  # the test data has no partly recorded stats
    note = "Query note: Assuming Luka Doncic. Steals were recorded from 1970-71."
    assert note in llm.calls[1]["prompt"]


def test_refused_question_makes_one_call(reader: psycopg.Connection) -> None:
    llm = FakeLlm(sql_reply("", answerable=False, reason="Awards aren't in the data."))

    answer = answerer(llm, reader).ask("Who won MVP in 2023?")

    assert (answer.status, answer.text, answer.sql) == (
        "refused",
        "Awards aren't in the data.",
        None,
    )
    assert answer.llm_calls == 1


@pytest.mark.parametrize(
    "reply",
    ["not json", "[1, 2]", '{"answerable": true, "reason": "x"}', sql_reply("", answerable=True)],
)
def test_reply_in_the_wrong_shape_fails(reader: psycopg.Connection, reply: str) -> None:
    answer = answerer(FakeLlm(reply), reader).ask("q?")

    assert answer.status == "failed"
    assert answer.failure == "ai_reply"
    assert "expected format" in answer.text


def test_unsafe_sql_is_refused_and_not_run(reader: psycopg.Connection) -> None:
    llm = FakeLlm(sql_reply("DELETE FROM players"), sql_reply("DROP TABLE players"))

    answer = answerer(llm, reader).ask("Delete everyone")

    assert answer.status == "failed"
    assert answer.failure == "query"
    assert "safety check" in answer.text
    assert answer.sql == "DROP TABLE players"  # the one repair didn't help either
    assert answer.llm_calls == 2
    assert reader.execute("SELECT count(*) FROM nba.players").fetchone()[0] == 2


def test_database_error_fails_and_the_connection_still_works(reader: psycopg.Connection) -> None:
    bad = sql_reply("SELECT no_such_column FROM players")
    llm = FakeLlm(bad, bad, sql_reply(TOP_SCORER), "answer")
    ask = answerer(llm, reader)

    failed = ask.ask("q1?")
    worked = ask.ask("q2?")

    assert failed.status == "failed"
    assert failed.failure == "query"
    assert "no_such_column" in failed.text
    assert worked.status == "answered"
    assert worked.failure is None


def test_ai_unreachable_on_the_first_call(reader: psycopg.Connection) -> None:
    answer = answerer(FakeLlm(LlmQuotaError("HTTP 429: quota")), reader).ask("q?")

    assert answer.status == "failed"
    assert answer.failure == "ai_unavailable"
    assert "couldn't be reached" in answer.text
    assert answer.llm_calls == 0


def test_ai_unreachable_on_the_second_call_keeps_the_rows(reader: psycopg.Connection) -> None:
    answer = answerer(FakeLlm(sql_reply(TOP_SCORER), LlmQuotaError("quota")), reader).ask("q?")

    assert answer.status == "failed"
    assert answer.failure == "ai_unavailable"
    assert answer.rows == [("Luka Doncic", 73)]
    assert answer.llm_calls == 1


def test_a_blocked_or_cut_off_reply_is_an_ai_reply_failure(reader: psycopg.Connection) -> None:
    # Asking again would get the same, so it isn't reported as the AI being busy.
    first = answerer(FakeLlm(LlmError("stopped early (SAFETY)")), reader).ask("q?")
    second = answerer(
        FakeLlm(sql_reply(TOP_SCORER), LlmError("stopped early (MAX_TOKENS)")), reader
    ).ask("q?")

    assert (first.status, first.failure) == ("failed", "ai_reply")
    assert "SAFETY" in first.text
    assert (second.failure, second.rows) == ("ai_reply", [("Luka Doncic", 73)])


def test_an_overloaded_ai_is_unavailable(reader: psycopg.Connection) -> None:
    answer = answerer(FakeLlm(LlmUnavailableError("HTTP 503")), reader).ask("q?")

    assert answer.failure == "ai_unavailable"


@pytest.mark.parametrize("question", ["", "   ", "x" * (MAX_QUESTION_LENGTH + 1)])
def test_empty_or_long_question_makes_no_calls(reader: psycopg.Connection, question: str) -> None:
    llm = FakeLlm()

    answer = answerer(llm, reader).ask(question)

    assert answer.status == "failed"
    assert answer.failure == "question"
    assert llm.calls == []


def test_calls_share_the_question_time_budget(reader: psycopg.Connection) -> None:
    llm = FakeLlm(sql_reply(TOP_SCORER), "answer")

    answerer(llm, reader).ask("Who scored the most?")

    first, second = (call["timeout"] for call in llm.calls)
    assert QUESTION_SECONDS >= first >= second > 0


def test_the_budget_can_start_before_the_call(reader: psycopg.Connection) -> None:
    # The web API counts from when the request arrived, so work before (connecting,
    # the limits) comes out of the same budget.
    llm = FakeLlm(sql_reply(TOP_SCORER), "answer")

    answerer(llm, reader).ask("Who scored the most?", budget_from=time.perf_counter() - 10)

    assert llm.calls[0]["timeout"] <= QUESTION_SECONDS - 10


def test_a_failed_query_goes_back_to_the_ai_once(reader: psycopg.Connection) -> None:
    bad = "SELECT no_such_column FROM players"
    llm = FakeLlm(sql_reply(bad), sql_reply(TOP_SCORER), "Luka Doncic scored 73.")

    answer = answerer(llm, reader).ask("Who scored the most?")

    assert (answer.status, answer.sql, answer.llm_calls) == ("answered", TOP_SCORER, 3)
    repair = llm.calls[1]["prompt"]
    assert f"Your previous query for this question:\n{bad}" in repair
    assert 'The query failed: column "no_such_column" does not exist' in repair
    assert repair.endswith("Question: Who scored the most?")


def name_query(name: str) -> str:
    return (
        "SELECT full_name, sum(pts) AS points FROM nba.player_season_stats "
        f"WHERE full_name ILIKE '%{name}%' GROUP BY player_id, full_name"
    )


def test_a_name_matching_no_player_goes_back_to_the_ai(reader: psycopg.Connection) -> None:
    llm = FakeLlm(sql_reply(name_query("Luka Donkic")), sql_reply(name_query("Luka Doncic")), "ok")

    answer = answerer(llm, reader).ask("Points by Luka Donkic?")

    assert answer.rows == [("Luka Doncic", 73)]
    assert "no player's name contains 'Luka Donkic'" in llm.calls[1]["prompt"]


def test_still_no_player_after_the_repair_is_answered_from_no_rows(
    reader: psycopg.Connection,
) -> None:
    llm = FakeLlm(sql_reply(name_query("Dybanza")), sql_reply(name_query("Dybanza")), "No data.")

    answer = answerer(llm, reader).ask("Points by Dybanza?")

    assert (answer.status, answer.rows, answer.llm_calls) == ("answered", [], 3)


def test_no_rows_for_a_player_who_exists_is_not_repaired(reader: psycopg.Connection) -> None:
    query = name_query("Luka Doncic").replace("GROUP BY", "AND season = '1990-91' GROUP BY")
    llm = FakeLlm(sql_reply(query), "He didn't play then.")

    answer = answerer(llm, reader).ask("Luka Doncic points in 1990-91?")

    assert (answer.status, answer.rows, answer.llm_calls) == ("answered", [], 2)


def test_an_apostrophe_in_a_name_search(reader: psycopg.Connection) -> None:
    llm = FakeLlm(sql_reply(name_query("Shaquille O''Neal")), sql_reply(TOP_SCORER), "ok")

    answerer(llm, reader).ask("Shaq?")

    assert "no player's name contains 'Shaquille O'Neal'" in llm.calls[1]["prompt"]


def test_each_question_logs_its_usage(
    reader: psycopg.Connection, caplog: pytest.LogCaptureFixture
) -> None:
    llm = FakeLlm(sql_reply(TOP_SCORER), "answer")

    with caplog.at_level("INFO", logger="nba_query_app.usage"):
        answerer(llm, reader).ask("Who scored the most?")

    [record] = caplog.records
    logged = json.loads(record.getMessage())
    assert logged["question"] == "Who scored the most?"
    assert logged["status"] == "answered"
    assert logged["models"] == ["fake-model", "fake-model"]
    assert (logged["llm_calls"], logged["input_tokens"]) == (2, 200)
    assert logged["cost_usd"] is None  # the fake model has no price


def test_an_answer_with_a_figure_not_in_the_rows_is_retried(reader: psycopg.Connection) -> None:
    llm = FakeLlm(sql_reply(TOP_SCORER), "Luka Doncic scored 81 points.", "He scored 73.")

    answer = answerer(llm, reader).ask("Who scored the most?")

    assert (answer.text, answer.llm_calls) == ("He scored 73.", 3)
    assert "figures that aren't in the result rows: 81" in llm.calls[2]["prompt"]


def test_an_answer_that_keeps_inventing_figures_is_replaced(reader: psycopg.Connection) -> None:
    llm = FakeLlm(sql_reply(TOP_SCORER), "He scored 81.", "He scored 100.")

    answer = answerer(llm, reader).ask("Who scored the most?")

    assert (answer.status, answer.text) == ("answered", UNGROUNDED_ANSWER)
    assert answer.rows == [("Luka Doncic", 73)]


def test_repeating_an_invented_figure_on_the_retry_doesnt_make_it_pass(
    reader: psycopg.Connection,
) -> None:
    # The retry's request names the invented figure, so it mustn't count as a source.
    llm = FakeLlm(sql_reply(TOP_SCORER), "He scored 81.", "He scored 81.")

    answer = answerer(llm, reader).ask("Who scored the most?")

    assert (answer.status, answer.text) == ("answered", UNGROUNDED_ANSWER)
