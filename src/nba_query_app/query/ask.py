"""Answer a question: the AI writes SQL, we check and run it, the AI phrases the answer.

`Answerer` is the interface the rest of the app uses: a question in, an `Answer`
out (the plain-English answer, the rows, the SQL, and the AI calls and tokens
used). `TwoStepAnswerer` is the base strategy (see docs/PLAN.md step 12):

1. Build the instructions (prompt.py), with today's date, the current season and
   the newest game.
2. AI call 1 writes the SQL, or says the question can't be answered.
3. The SQL is safety-checked and run read-only (run.py). If it fails (refused,
   a database error, a timeout), or a name it searched for matches no player
   (likely a misspelling: "Alan Iversen"), it goes back to the AI once with the
   reason, and the corrected query is run instead.
4. If the rows count a stat that wasn't recorded in every game they cover (Magic
   Johnson's career steals), the code adds a note saying so (recorded.py).
5. AI call 2 phrases the answer from the result rows only. The code checks that
   every figure in it comes from what it was shown (grounding.py); if not, it gets
   one retry, then the user gets a plain message and the rows instead.

A different strategy (e.g. an agent that may run several queries) can replace it
without touching the callers. Failures come back as an Answer with status
"failed" rather than an exception, so the calls and tokens used are still known.
All of a question's AI calls share a QUESTION_SECONDS budget; retries and the
backup model are the LlmClient's job (llm/resilient.py).
"""

import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal, Protocol

import psycopg

from nba_query_app.llm.client import (
    NO_USAGE,
    LlmClient,
    LlmError,
    LlmQuotaError,
    LlmReply,
    LlmUnavailableError,
    Usage,
)
from nba_query_app.llm.prices import cost_usd
from nba_query_app.names import strip_accents
from nba_query_app.query.grounding import unsupported_figures
from nba_query_app.query.prompt import (
    ANSWER_INSTRUCTIONS,
    SQL_REPLY_SCHEMA,
    QuestionContext,
    answer_request,
    describe_schema,
    no_player_matched,
    repair_request,
    sql_instructions,
    sql_request,
)
from nba_query_app.query.recorded import PartlyRecorded, partly_recorded_stats, recording_note
from nba_query_app.query.run import QueryResult, QueryTimeoutError, run_query
from nba_query_app.query.safety import UnsafeSqlError
from nba_query_app.seasons import nba_today, season_for_date

MAX_QUESTION_LENGTH = 500
usage_log = logging.getLogger("nba_query_app.usage")
# Seconds all of a question's AI calls may take together (with retries), so the
# web version answers before CloudFront stops waiting for it at 30 s. The web API
# counts them from when the request arrived (`budget_from`).
QUESTION_SECONDS = 25.0
# A query that fails, or whose name search matches no player, goes back to the AI
# with the reason this many times, if at least MIN_REPAIR_SECONDS are left.
MAX_REPAIRS = 1
# Shown instead of an answer that keeps using figures not in the rows.
UNGROUNDED_ANSWER = (
    "The AI couldn't word an answer that sticks to the results, so here they are as they came back."
)
MIN_REPAIR_SECONDS = 6.0
# A name search the AI writes: full_name ILIKE '%Luka Doncic%' ('' is a quote).
NAME_SEARCH = re.compile(r"full_name\s+I?LIKE\s+'%((?:[^'%]|'')+)%'", re.IGNORECASE)

Status = Literal["answered", "refused", "failed"]
# Why a question failed, so callers can react (the web API picks its HTTP status):
# the question itself (empty or too long), the AI unreachable or out of allowance
# (worth trying again soon), the AI's reply unusable (not in the agreed shape,
# blocked, cut off, or the request refused: trying again won't help), or the query
# refused or failing.
Failure = Literal["question", "ai_unavailable", "ai_reply", "query"]


@dataclass(frozen=True)
class Answer:
    question: str
    status: Status
    # answered: the plain-English answer; refused: why; failed: what went wrong.
    text: str
    failure: Failure | None = None  # set only when status is "failed"
    sql: str | None = None
    columns: list[str] = field(default_factory=list)
    rows: list[tuple[Any, ...]] = field(default_factory=list)
    truncated: bool = False  # the query had more rows than were fetched
    model: str | None = None
    llm_calls: int = 0  # replies received
    llm_attempts: int = 0  # tries, counting overloaded or timed-out ones
    usage: Usage = NO_USAGE
    cost_usd: float | None = 0.0  # if paid (llm/prices.py); None if a model isn't priced
    seconds: float = 0.0


class Answerer(Protocol):
    def ask(self, question: str, *, budget_from: float | None = None) -> Answer: ...


class TwoStepAnswerer:
    """`conn` must be a read-only user's connection (see run.py), not in a transaction."""

    def __init__(
        self,
        llm: LlmClient,
        conn: psycopg.Connection,
        today: Callable[[], date] = nba_today,
    ) -> None:
        self._llm = llm
        self._conn = conn
        self._today = today
        self._instructions: str | None = None  # read from the database on first use
        self._partly: PartlyRecorded | None = None  # likewise

    def ask(self, question: str, *, budget_from: float | None = None) -> Answer:
        """`budget_from` is when QUESTION_SECONDS starts counting (a time.perf_counter()
        value): the web API passes when the request arrived, so the work before this
        call (on a new Lambda instance, reading the settings and connecting to Neon)
        counts too. Default: now."""
        started = time.perf_counter()
        budget_start = started if budget_from is None else min(budget_from, started)
        # Stored names have no accents (names.py), so neither does the question the
        # AI sees: "Dončić" arrives as "Doncic".
        question = strip_accents(" ".join(question.split()))
        if not question:
            return Answer(question, "failed", "Please ask a question.", failure="question")
        if len(question) > MAX_QUESTION_LENGTH:
            return Answer(
                question,
                "failed",
                f"Please keep questions under {MAX_QUESTION_LENGTH} characters.",
                failure="question",
            )

        calls: list[LlmReply] = []

        def time_left() -> float:
            return QUESTION_SECONDS - (time.perf_counter() - budget_start)

        def finish(status: Status, text: str, **rest: Any) -> Answer:
            costs = [cost_usd(c.model, c.usage) for c in calls]
            answer = Answer(
                question,
                status,
                text,
                model=calls[-1].model if calls else None,
                llm_calls=len(calls),
                llm_attempts=sum(c.attempts for c in calls),
                usage=sum((c.usage for c in calls), NO_USAGE),
                cost_usd=None if None in costs else sum(costs),
                seconds=time.perf_counter() - started,
                **rest,
            )
            log_usage(answer, [c.model for c in calls])
            return answer

        context = self._context()
        prompt = sql_request(question, context)
        repairs_left = MAX_REPAIRS
        while True:
            try:
                calls.append(
                    self._llm.generate(
                        system=self._sql_instructions(),
                        prompt=prompt,
                        json_schema=SQL_REPLY_SCHEMA,
                        timeout=time_left(),
                    )
                )
            except LlmError as error:
                text, failure = _llm_failure("The AI couldn't be reached", error)
                return finish("failed", text, failure=failure)

            reply = _parse_sql_reply(calls[-1].text)
            if reply is None:
                return finish(
                    "failed", "The AI's reply wasn't in the expected format.", failure="ai_reply"
                )
            answerable, reason, sql = reply
            if not answerable:
                return finish(
                    "refused", reason or "That question can't be answered from this data."
                )

            problem, result = self._run(sql)
            if result is not None and not result.rows:
                missing = self._names_matching_nobody(sql)
                if missing:
                    problem = no_player_matched(missing)
            if problem is None:
                break
            if repairs_left == 0 or time_left() < MIN_REPAIR_SECONDS:
                if result is None:  # the query itself failed
                    return finish("failed", problem, failure="query", sql=sql)
                break  # still no player matched: answer from the empty rows
            repairs_left -= 1
            prompt = repair_request(question, context, sql, problem)

        found = {
            "sql": sql,
            "columns": result.columns,
            "rows": result.rows,
            "truncated": result.truncated,
        }
        if self._partly is None:
            self._partly = partly_recorded_stats(self._conn)
        note = " ".join(
            filter(None, [reason, recording_note(self._conn, sql, result, self._partly)])
        )
        # The answer may only use figures from what it was shown (grounding.py): the
        # question, SQL, note and rows. One retry if it doesn't, then a plain message.
        # The retry's answer is checked against the original request, not the retry's,
        # which names the invented figures (repeating them mustn't make them pass).
        shown = answer_request(question, sql, result, note=note)
        prompt = shown
        for attempt in range(2):
            try:
                calls.append(
                    self._llm.generate(
                        system=ANSWER_INSTRUCTIONS, prompt=prompt, timeout=time_left()
                    )
                )
            except LlmError as error:
                text, failure = _llm_failure("The AI couldn't phrase the answer", error)
                return finish("failed", text, failure=failure, **found)
            text = calls[-1].text.strip()
            invented = unsupported_figures(text, [shown])
            if not invented:
                return finish("answered", text, **found)
            if attempt == 0 and time_left() >= MIN_REPAIR_SECONDS:
                prompt = (
                    f"{prompt}\n\nYour previous answer used figures that aren't in the result "
                    f"rows: {', '.join(invented)}. Answer again, using only the rows."
                )
            else:
                break
        return finish("answered", UNGROUNDED_ANSWER, **found)

    def _run(self, sql: str) -> tuple[str | None, QueryResult | None]:
        """(None, result), or (what went wrong, None): words fit to show the AI."""
        try:
            return None, run_query(self._conn, sql)
        except UnsafeSqlError as error:
            return f"The query was refused by the safety check: {error}", None
        except QueryTimeoutError as error:
            return str(error), None
        except psycopg.Error as error:
            first_line = str(error).splitlines()[0] if str(error) else type(error).__name__
            return f"The query failed: {first_line}", None

    def _names_matching_nobody(self, sql: str) -> list[str]:
        """The names the query searched for (full_name ILIKE '%...%') that no player's
        name contains. A name that exists but found no rows (a retired player "this
        season") isn't one: that empty answer is right."""
        names = [n.replace("''", "'") for n in NAME_SEARCH.findall(sql)]
        missing = [
            name
            for name in dict.fromkeys(names)
            if not self._conn.execute(
                "SELECT EXISTS (SELECT 1 FROM nba.players WHERE full_name ILIKE %s)",
                (f"%{name}%",),
            ).fetchone()[0]
        ]
        self._conn.rollback()  # leave no transaction open (run_query needs that)
        return missing

    def _sql_instructions(self) -> str:
        if self._instructions is None:
            self._instructions = sql_instructions(describe_schema(self._conn))
        return self._instructions

    def _context(self) -> QuestionContext:
        row = self._conn.execute("SELECT latest_game_date FROM nba.meta").fetchone()
        self._conn.rollback()  # leave no transaction open (run_query needs that)
        today = self._today()
        return QuestionContext(today, season_for_date(today), row[0] if row else None)


def log_usage(answer: Answer, models: list[str]) -> None:
    """One JSON line per question on the "nba_query_app.usage" logger: what it cost
    in calls, tries, tokens, money (if paid) and time. On AWS it lands in the logs
    (CloudWatch), so usage can be totalled per day."""
    usage_log.info(
        json.dumps(
            {
                "question": answer.question[:200],
                "status": answer.status,
                "models": models,
                "llm_calls": answer.llm_calls,
                "llm_attempts": answer.llm_attempts,
                "input_tokens": answer.usage.input_tokens,
                "output_tokens": answer.usage.output_tokens,
                "thinking_tokens": answer.usage.thinking_tokens,
                "cost_usd": None if answer.cost_usd is None else round(answer.cost_usd, 6),
                "seconds": round(answer.seconds, 2),
            }
        )
    )


def _llm_failure(unavailable: str, error: LlmError) -> tuple[str, Failure]:
    """(text, failure) for an AI call that failed (`unavailable` begins the text when
    it's worth trying again). Unreachable or out of allowance is
    "ai_unavailable", worth trying again in a minute; anything else (a blocked or
    cut-off reply, a request Gemini refused) is "ai_reply", since asking again would
    get the same."""
    if isinstance(error, LlmUnavailableError | LlmQuotaError):
        return f"{unavailable}: {error}", "ai_unavailable"
    return f"The AI's reply couldn't be used: {error}", "ai_reply"


def _parse_sql_reply(text: str) -> tuple[bool, str, str] | None:
    """(answerable, reason, sql), or None if the reply isn't the agreed shape."""
    try:
        reply = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(reply, dict):
        return None
    answerable, reason, sql = reply.get("answerable"), reply.get("reason"), reply.get("sql")
    if not isinstance(answerable, bool) or not isinstance(reason, str) or not isinstance(sql, str):
        return None
    if answerable and not sql.strip():
        return None
    return answerable, reason.strip(), sql.strip()
