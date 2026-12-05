"""Saved answers in app.answer_cache, read and written as the API's role."""

from collections.abc import Callable
from datetime import date

import psycopg
import pytest

from nba_query_app.api.cache import data_version, question_key, save_response, saved_response

ConnectAs = Callable[[str], psycopg.Connection]
DAY = date(2026, 12, 5)


@pytest.fixture
def api(connect_as: ConnectAs) -> psycopg.Connection:
    return connect_as("nba_api")


@pytest.mark.parametrize(
    ("question", "key"),
    [
        ("  Who scored  the most points in 2025-26?? ", "who scored the most points in 2025-26"),
        ("How many assists did Luka Dončić have?", "how many assists did luka doncic have"),
        ("Points per game, J. R. Smith.", "points per game, j. r. smith"),
        ("What's 3.5?", "what's 3.5"),
    ],
)
def test_question_key(question: str, key: str) -> None:
    assert question_key(question) == key


def test_saved_answer_is_found_for_the_same_version_and_day(api: psycopg.Connection) -> None:
    save_response(api, "q", 3, DAY, {"answer": "LeBron", "rows": [[1, "2026-01-02"]]})

    assert saved_response(api, "q", 3, DAY) == {"answer": "LeBron", "rows": [[1, "2026-01-02"]]}
    assert saved_response(api, "other", 3, DAY) is None


def test_saved_answer_is_not_used_after_the_data_or_day_changes(api: psycopg.Connection) -> None:
    save_response(api, "q", 3, DAY, {"answer": "old"})

    assert saved_response(api, "q", 4, DAY) is None
    assert saved_response(api, "q", 3, date(2026, 12, 6)) is None


def test_saving_replaces_the_answer_and_deletes_unusable_ones(api: psycopg.Connection) -> None:
    save_response(api, "q", 3, DAY, {"answer": "old"})
    save_response(api, "stale", 2, DAY, {"answer": "older data"})
    save_response(api, "yesterday", 3, date(2026, 12, 4), {"answer": "earlier day"})

    save_response(api, "q", 3, DAY, {"answer": "new"})

    rows = api.execute("SELECT question_key, response FROM app.answer_cache").fetchall()
    assert rows == [("q", {"answer": "new"})]


def test_data_version_is_read_from_meta(api: psycopg.Connection, db: psycopg.Connection) -> None:
    db.execute("UPDATE nba.meta SET data_version = 7")

    assert data_version(api) == 7
