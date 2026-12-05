"""The accuracy test: ask the real app questions whose right answer we know, and score it.

    uv run --env-file .env python -m nba_query_app.accuracy [--only ID]... [--kind KIND]

Each question (accuracy_cases.py) comes with a hand-checked SQL query. Both that
query and the app run against the real database, so the right answer is worked out
fresh each time and never goes stale ("this season" included). A question passes
when both checks pass:

- rows: the app's result rows hold the correct query's values, in the same order
  (extra columns and extra rows after them are fine: "Who has the most assists?"
  may list the top 10);
- answer: the plain-English answer states the correct values (the first row's),
  wasn't replaced by the "couldn't stick to the results" message, and has any words
  the question requires ("Stephen" when only "Curry" was asked) and none it forbids.

A question meant to be refused passes when the app refuses it.

It makes real AI calls from the free allowance, about 2 per question (about 75
for a full run), so it runs only by hand, with a pause between questions to stay
under the per-minute limit. Needs READER_DATABASE_URL and GEMINI_API_KEY. Prints a
line per question and the score, and saves the details (SQL, rows, answers) to
accuracy_results/ (git-ignored).
"""

import argparse
import json
import os
import sys
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg

from nba_query_app.query.ask import UNGROUNDED_ANSWER, Answer, Answerer
from nba_query_app.query.grounding import ROUNDING, numbers
from nba_query_app.query.run import QueryResult, run_query
from nba_query_app.terminal import line_buffered_stdout

RESULTS_DIR = Path("accuracy_results")
# Seconds between questions: at about 2 AI calls each (3 with a repair), a run stays
# under the free tier's 15 a minute.
PAUSE_SECONDS = 8.0
ROWS_SAVED = 10


@dataclass(frozen=True)
class Case:
    id: str
    kind: str  # the kind of question, for seeing which kinds fail
    question: str
    sql: str | None = None  # the correct query; None means the app should refuse
    # Correct-query columns of which any one is enough (a team's abbreviation or name).
    any_of: tuple[str, ...] = ()
    answer_includes: tuple[str, ...] = ()
    answer_excludes: tuple[str, ...] = ()


@dataclass
class Result:
    id: str
    kind: str
    question: str
    status: str
    rows_ok: bool
    answer_ok: bool
    problems: list[str]
    answer: str
    sql: str | None
    rows: list[list[Any]]
    expected_rows: list[list[Any]]
    model: str | None
    llm_calls: int
    llm_attempts: int
    seconds: float
    cost_usd: float | None
    expected_columns: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.rows_ok and self.answer_ok


def same_value(expected: Any, got: Any) -> bool:
    """Numbers within rounding (37.1 and 37.08), anything else as text, ignoring case."""
    if is_number(expected):
        return is_number(got) and abs(float(expected) - float(got)) < ROUNDING
    if expected is None or got is None:
        return expected is got
    return str(expected).strip().casefold() == str(got).strip().casefold()


def is_number(value: Any) -> bool:
    return isinstance(value, int | float | Decimal) and not isinstance(value, bool)


def row_matches(expected: Sequence[Any], got: Sequence[Any], any_of: Sequence[int] = ()) -> bool:
    """Every expected value is somewhere in `got`; of the `any_of` positions, one is enough."""
    found = [any(same_value(e, g) for g in got) for e in expected]
    required = [ok for i, ok in enumerate(found) if i not in any_of]
    return all(required) and (not any_of or any(found[i] for i in any_of))


def rows_match(expected: QueryResult, got: Answer, any_of: Sequence[int] = ()) -> bool:
    if all(v is None for row in expected.rows for v in row):
        # Nothing to find (a player with no games this season): no rows, or empty ones.
        return all(v is None for row in got.rows for v in row)
    return len(got.rows) >= len(expected.rows) and all(
        row_matches(e, g, any_of) for e, g in zip(expected.rows, got.rows, strict=False)
    )


def mentions(text: str, value: Any) -> bool:
    if is_number(value):
        return any(abs(n - float(value)) < ROUNDING for n in numbers(text))
    return str(value).casefold() in text.casefold()


def grade(case: Case, answer: Answer, expected: QueryResult | None) -> tuple[bool, bool, list[str]]:
    """(rows right, answer right, what went wrong)."""
    if expected is None:
        if answer.status == "refused":
            return True, True, []
        return False, False, [f"should have been refused, was {answer.status}"]
    if answer.status != "answered":
        return False, False, [f"{answer.status}: {answer.text}"]

    any_of = [expected.columns.index(c) for c in case.any_of]
    rows_ok = rows_match(expected, answer, any_of)

    wrong = []  # what's wrong with the answer's text
    if answer.text == UNGROUNDED_ANSWER:
        wrong.append("answer used figures not in its rows")
    first = expected.rows[0] if expected.rows else ()
    missing = [v for i, v in enumerate(first) if i not in any_of and not mentions(answer.text, v)]
    if any_of and not any(mentions(answer.text, first[i]) for i in any_of):
        missing.append(" or ".join(str(first[i]) for i in any_of))
    missing += [w for w in case.answer_includes if w.casefold() not in answer.text.casefold()]
    if missing:
        wrong.append("answer doesn't say " + ", ".join(map(str, missing)))
    unwanted = [w for w in case.answer_excludes if w.casefold() in answer.text.casefold()]
    if unwanted:
        wrong.append("answer says " + ", ".join(unwanted))
    problems = ([] if rows_ok else ["rows don't match the correct query's"]) + wrong
    return rows_ok, not wrong, problems


def run_cases(
    cases: Sequence[Case],
    answerer: Answerer,
    conn: psycopg.Connection,
    pause: float = PAUSE_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = print,
) -> list[Result]:
    results = []
    for n, case in enumerate(cases):
        if n:
            sleep(pause)
        # A correct query that fails is a bug in the test, so it's raised.
        expected = run_query(conn, case.sql) if case.sql else None
        answer = answerer.ask(case.question)
        rows_ok, answer_ok, problems = grade(case, answer, expected)
        result = Result(
            id=case.id,
            kind=case.kind,
            question=case.question,
            status=answer.status,
            rows_ok=rows_ok,
            answer_ok=answer_ok,
            problems=problems,
            answer=answer.text,
            sql=answer.sql,
            rows=[list(r) for r in answer.rows[:ROWS_SAVED]],
            expected_rows=[list(r) for r in expected.rows] if expected else [],
            expected_columns=expected.columns if expected else [],
            model=answer.model,
            llm_calls=answer.llm_calls,
            llm_attempts=answer.llm_attempts,
            seconds=round(answer.seconds, 1),
            cost_usd=answer.cost_usd,
        )
        log(
            f"{'PASS' if result.passed else 'FAIL'}  {case.id}"
            + (f"  ({'; '.join(problems)})" if problems else "")
        )
        results.append(result)
    return results


def summary(results: Sequence[Result]) -> str:
    passed = Counter(r.kind for r in results if r.passed)
    total = Counter(r.kind for r in results)
    lines = [f"  {kind}: {passed[kind]}/{n}" for kind, n in total.items()]
    rows_ok = sum(r.rows_ok for r in results)
    return "\n".join(
        [
            f"Score: {sum(passed.values())}/{len(results)} (rows right {rows_ok}/{len(results)})",
            *lines,
        ]
    )


def main(argv: list[str] | None = None) -> int:
    line_buffered_stdout()
    from nba_query_app.accuracy_cases import CASES
    from nba_query_app.llm.gemini import gemini_from_env
    from nba_query_app.query.ask import TwoStepAnswerer

    parser = argparse.ArgumentParser(description="Score the app on questions with known answers.")
    parser.add_argument("--only", action="append", help="a question's id (repeatable)")
    parser.add_argument("--kind", help="only this kind of question")
    parser.add_argument("--pause", type=float, default=PAUSE_SECONDS, help="seconds between")
    args = parser.parse_args(argv)

    cases = [
        c
        for c in CASES
        if (not args.only or c.id in args.only) and (not args.kind or c.kind == args.kind)
    ]
    if not cases:
        print("No questions match.", file=sys.stderr)
        return 1
    db_url = os.environ.get("READER_DATABASE_URL")
    if not db_url:
        print("READER_DATABASE_URL is not set (run with --env-file .env)", file=sys.stderr)
        return 1

    with psycopg.connect(db_url, autocommit=True) as conn:
        results = run_cases(cases, TwoStepAnswerer(gemini_from_env(), conn), conn, args.pause)

    print(summary(results))
    RESULTS_DIR.mkdir(exist_ok=True)
    path = RESULTS_DIR / f"accuracy_{datetime.now():%Y%m%d-%H%M}.json"
    path.write_text(
        json.dumps([asdict(r) | {"passed": r.passed} for r in results], indent=1, default=str)
    )
    print(f"Details: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
