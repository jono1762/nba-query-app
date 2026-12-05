"""Saved answers, so a question asked again costs no AI calls (docs/PLAN.md step 15).

A saved answer is reused for the same question while two things are unchanged:
- the data: nba.meta.data_version, which goes up only when a load changes something
  (the daily update with new games), so there's nothing to clear by hand;
- the day it was asked (US Eastern, like the rest of the app), since "this season"
  or "how old is" can change with the date even when the data doesn't.

"The same question" means the same after `question_key`: lower case, no accents,
single spaces and no punctuation at the end, so "Who scored most?" and "who scored
most" share one answer. Only answers and refusals are saved, never failures.
`conn` is the API's login (role nba_api), in autocommit mode.
"""

import re
from datetime import date
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from nba_query_app.names import strip_accents

END_PUNCTUATION = re.compile(r"[\s?!.]+$")


def question_key(question: str) -> str:
    """'  Who scored  the most points in 2025-26?? ' -> 'who scored the most points in 2025-26'"""
    return END_PUNCTUATION.sub("", " ".join(strip_accents(question).lower().split()))


def data_version(conn: psycopg.Connection) -> int:
    return conn.execute("SELECT data_version FROM nba.meta").fetchone()[0]


def saved_response(
    conn: psycopg.Connection, key: str, version: int, asked_on: date
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT response FROM app.answer_cache "
        "WHERE question_key = %s AND data_version = %s AND asked_on = %s",
        (key, version, asked_on),
    ).fetchone()
    return row[0] if row else None


def save_response(
    conn: psycopg.Connection, key: str, version: int, asked_on: date, response: dict[str, Any]
) -> None:
    """Save (or replace) the answer to `key`, and delete answers that can't be reused
    any more (older data, or an earlier day)."""
    conn.execute(
        """
        INSERT INTO app.answer_cache (question_key, data_version, asked_on, response)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (question_key) DO UPDATE SET
            data_version = EXCLUDED.data_version,
            asked_on = EXCLUDED.asked_on,
            response = EXCLUDED.response,
            created_at = now()
        """,
        (key, version, asked_on, Jsonb(response)),
    )
    conn.execute(
        "DELETE FROM app.answer_cache WHERE data_version < %s OR asked_on < %s",
        (version, asked_on),
    )
