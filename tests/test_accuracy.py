"""The accuracy test's grading and runner, with a stand-in for the app (no AI calls)."""

import json
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from conftest import NbaData

from nba_query_app import accuracy
from nba_query_app.accuracy import (
    Case,
    grade,
    mentions,
    row_matches,
    rows_match,
    run_cases,
    same_value,
    summary,
)
from nba_query_app.accuracy_cases import CASES
from nba_query_app.query.ask import UNGROUNDED_ANSWER, Answer
from nba_query_app.query.run import QueryResult, run_query

ConnectAs = Callable[[str], psycopg.Connection]


def answered(text: str, *rows: tuple) -> Answer:
    return Answer("q", "answered", text, sql="SELECT 1", rows=list(rows))


def expected(columns: list[str], *rows: tuple) -> QueryResult:
    return QueryResult(columns, list(rows), truncated=False)


@pytest.mark.parametrize(
    ("want", "got", "same"),
    [
        (402, 402, True),
        (Decimal("37.1"), 37.08, True),  # rounding
        (Decimal("37.1"), 37.2, False),
        (402, "402", False),  # a number must come back as a number
        ("LeBron James", "lebron james ", True),
        ("LeBron James", "LeBron", False),
        (None, None, True),
        (None, 0, False),
        (1, True, False),
    ],
)
def test_same_value(want: object, got: object, same: bool) -> None:
    assert same_value(want, got) is same


def test_row_matches_any_column_order_and_extra_columns() -> None:
    assert row_matches(("LeBron James", 208), (2016, 208, "LeBron James"))
    assert not row_matches(("LeBron James", 208), ("LeBron James", 207))


def test_row_matches_any_of_needs_only_one() -> None:
    assert row_matches(("TOR", "Toronto Raptors"), ("Toronto Raptors", 81), any_of=[0, 1])
    assert row_matches(("TOR", "Toronto Raptors"), ("TOR",), any_of=[0, 1])
    assert not row_matches(("TOR", "Toronto Raptors"), ("LAL",), any_of=[0, 1])


def test_rows_match_in_order_with_extra_rows_after() -> None:
    want = expected(["full_name"], ("Derek Fisher",), ("Tim Duncan",))

    assert rows_match(want, answered("", ("Derek Fisher",), ("Tim Duncan",), ("Someone",)))
    assert not rows_match(want, answered("", ("Tim Duncan",), ("Derek Fisher",)))
    assert not rows_match(want, answered("", ("Derek Fisher",)))


def test_rows_match_nothing_to_find() -> None:
    want = expected(["sum"], (None,))  # a player with no games this season

    assert rows_match(want, answered("He hasn't played."))
    assert rows_match(want, answered("He hasn't played.", (None,)))
    assert not rows_match(want, answered("He has 3.", (3,)))


def test_mentions() -> None:
    assert mentions("He scored 38,387 points.", 38387)
    assert mentions("He averaged 37.1 points.", Decimal("37.1"))
    assert not mentions("He scored 38,386 points.", 38387)
    assert mentions("Toronto Raptors", "toronto raptors")


def test_grade_right_answer() -> None:
    case = Case("c", "season", "q", "SELECT 402")

    assert grade(case, answered("Curry made 402.", (402,)), expected(["sum"], (402,))) == (
        True,
        True,
        [],
    )


def test_grade_wrong_rows_and_answer() -> None:
    case = Case("c", "season", "q", "SELECT 402")

    rows_ok, answer_ok, problems = grade(
        case, answered("Curry made 400.", (400,)), expected(["sum"], (402,))
    )

    assert (rows_ok, answer_ok) == (False, False)
    assert problems == ["rows don't match the correct query's", "answer doesn't say 402"]


def test_grade_right_rows_but_answer_from_memory() -> None:
    case = Case("c", "early", "q", "SELECT 1597")

    rows_ok, answer_ok, problems = grade(
        case, answered(UNGROUNDED_ANSWER, (1597,)), expected(["sum"], (1597,))
    )

    assert (rows_ok, answer_ok) == (True, False)
    assert problems[0] == "answer used figures not in its rows"


def test_grade_required_and_forbidden_words() -> None:
    case = Case(
        "c", "names", "q", "SELECT 39", answer_includes=("Stephen",), answer_excludes=("recorded",)
    )
    want = expected(["sum"], (39,))

    assert grade(case, answered("Stephen Curry has 39.", (39,)), want)[1] is True
    assert grade(case, answered("Curry has 39.", (39,)), want)[2] == ["answer doesn't say Stephen"]
    assert grade(case, answered("Stephen Curry has 39, as recorded.", (39,)), want)[2] == [
        "answer says recorded"
    ]


def test_grade_any_of_in_the_answer() -> None:
    case = Case("c", "game", "q", "SELECT 1", any_of=("abbreviation", "name"))
    want = expected(["abbreviation", "name"], ("TOR", "Toronto Raptors"))

    assert grade(case, answered("Against the Toronto Raptors.", ("TOR",)), want) == (
        True,
        True,
        [],
    )
    assert grade(case, answered("Against the Lakers.", ("TOR",)), want)[2] == [
        "answer doesn't say TOR or Toronto Raptors"
    ]


def test_grade_refusals() -> None:
    case = Case("c", "refuse", "What's the weather?")

    assert grade(case, Answer("q", "refused", "Not NBA stats."), None) == (True, True, [])
    assert grade(case, answered("Sunny."), None)[2] == ["should have been refused, was answered"]


def test_grade_not_answered() -> None:
    case = Case("c", "season", "q", "SELECT 402")

    assert grade(case, Answer("q", "failed", "AI unreachable"), expected(["sum"], (402,))) == (
        False,
        False,
        ["failed: AI unreachable"],
    )


class FakeApp:
    def __init__(self, *answers: Answer) -> None:
        self.answers = list(answers)
        self.questions: list[str] = []

    def ask(self, question: str, *, budget_from: float | None = None) -> Answer:
        self.questions.append(question)
        return self.answers.pop(0)


@pytest.fixture
def reader(connect_as: ConnectAs, nba_data: NbaData) -> psycopg.Connection:
    nba_data.player(1, "Stephen Curry")
    nba_data.game("g1", "2015-16")
    nba_data.stats("g1", 1, 1, won=True, pts=40, fgm=14, ftm=2, fg3m=10)
    return connect_as("nba_reader")


def test_run_cases(reader: psycopg.Connection) -> None:
    cases = [
        Case("threes", "season", "How many threes?", "SELECT sum(fg3m) FROM player_game_stats"),
        Case("weather", "refuse", "Weather?"),
    ]
    app = FakeApp(answered("He made 10.", (10,)), Answer("q", "answered", "Sunny."))
    pauses: list[float] = []
    lines: list[str] = []

    results = run_cases(cases, app, reader, pause=3, sleep=pauses.append, log=lines.append)

    assert app.questions == ["How many threes?", "Weather?"]
    assert pauses == [3]  # between questions only
    assert [r.passed for r in results] == [True, False]
    assert results[0].expected_rows == [[10]]
    assert lines == ["PASS  threes", "FAIL  weather  (should have been refused, was answered)"]
    assert summary(results).splitlines() == [
        "Score: 1/2 (rows right 1/2)",
        "  season: 1/1",
        "  refuse: 0/1",
    ]


def test_main_saves_results(
    reader: psycopg.Connection,
    test_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app = FakeApp(Answer("q", "refused", "Not NBA stats."))
    monkeypatch.setattr("nba_query_app.query.ask.TwoStepAnswerer", lambda llm, conn: app)
    monkeypatch.setattr("nba_query_app.llm.gemini.gemini_from_env", lambda: None)
    monkeypatch.setattr(accuracy, "RESULTS_DIR", tmp_path)
    monkeypatch.setenv("READER_DATABASE_URL", reader.info.dsn + f" password={reader.info.password}")

    assert accuracy.main(["--only", "weather"]) == 0

    assert "Score: 1/1" in capsys.readouterr().out
    [saved] = tmp_path.glob("accuracy_*.json")
    [result] = json.loads(saved.read_text())
    assert (result["id"], result["status"], result["passed"]) == ("weather", "refused", True)


def test_main_without_matching_questions() -> None:
    assert accuracy.main(["--only", "no-such-question"]) == 1


def test_case_ids_are_unique_and_kinds_known() -> None:
    assert len({c.id for c in CASES}) == len(CASES)
    assert {c.kind for c in CASES} == {
        "season",
        "career",
        "game",
        "team",
        "names",
        "early",
        "multi-step",
        "dates",
        "refuse",
    }


def test_every_correct_query_passes_the_safety_check_and_runs(
    connect_as: ConnectAs, nba_data: NbaData
) -> None:
    """On an empty database: catches typos, unknown columns and bad any_of names."""
    conn = connect_as("nba_reader")
    for case in CASES:
        if case.sql:
            result = run_query(conn, case.sql)
            assert set(case.any_of) <= set(result.columns), case.id
