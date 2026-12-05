"""The note for stats not recorded in every game counted (recorded.py)."""

from collections.abc import Callable

import psycopg
import pytest
from conftest import NbaData

from nba_query_app.query.recorded import (
    filtered_values,
    partly_recorded_stats,
    recording_note,
    stats_used,
)
from nba_query_app.query.run import QueryResult

ConnectAs = Callable[[str], psycopg.Connection]
STEALS = {"stl": ("1970-71", "1983-84")}
STEALS_NOTE = (
    "Steals were recorded from 1970-71, and not in every game until 1983-84, "
    "so games without them aren't counted."
)
CAREER_STEALS = (
    "SELECT p.full_name, sum(s.stl) FROM player_game_stats s JOIN games g USING (game_id) "
    "JOIN players p USING (player_id) WHERE p.full_name ILIKE '%{}%' "
    "AND g.season_type = 'Regular Season' GROUP BY p.player_id, p.full_name"
)


def test_stats_used() -> None:
    assert stats_used("SELECT sum(s.stl), sum(pts), sum(blk) FROM t", STEALS) == ["stl"]
    assert stats_used("SELECT sum(pts) FROM t", STEALS) == []
    assert stats_used("not sql (((", STEALS) == []


def test_filtered_values() -> None:
    sql = (
        "SELECT 1 FROM games g WHERE g.season = '1981-82' AND season_type IN "
        "('Regular Season', 'Playoffs') AND '1990-91' = g.season"
    )
    assert filtered_values(sql, "season") == ["1981-82", "1990-91"]
    assert filtered_values(sql, "season_type") == ["Playoffs", "Regular Season"]
    assert filtered_values("SELECT 1 FROM games", "season") == []


@pytest.fixture
def reader(connect_as: ConnectAs, nba_data: NbaData) -> psycopg.Connection:
    """Magic Johnson: one 1981-82 game without steals, one 1990-91 game with them.
    Nikola Jokic: one 2020-21 game. Someone else has steals in 1981-82."""
    nba_data.player(1, "Magic Johnson")
    nba_data.player(2, "Nikola Jokic")
    nba_data.game("g1", "1981-82")
    nba_data.stats("g1", 1, 1, won=True, pts=20, fgm=8, ftm=4, stl=None)
    nba_data.stats("g1", 3, 2, won=False, pts=10, fgm=5, stl=2)
    nba_data.game("g2", "1990-91")
    nba_data.stats("g2", 1, 1, won=True, pts=20, fgm=8, ftm=4, stl=2)
    nba_data.game("g3", "2020-21")
    nba_data.stats("g3", 2, 1, won=True, pts=30, fgm=12, ftm=6, stl=1)
    return connect_as("nba_reader")


def note(conn: psycopg.Connection, sql: str, *rows: tuple) -> str:
    return recording_note(conn, sql, QueryResult(["full_name", "sum"], list(rows), False), STEALS)


def test_note_for_a_player_with_games_missing_the_stat(reader: psycopg.Connection) -> None:
    assert note(reader, CAREER_STEALS.format("Magic"), ("Magic Johnson", 2)) == STEALS_NOTE
    assert reader.info.transaction_status == psycopg.pq.TransactionStatus.IDLE


def test_no_note_for_a_player_whose_seasons_were_fully_recorded(
    reader: psycopg.Connection,
) -> None:
    assert note(reader, CAREER_STEALS.format("Jokic"), ("Nikola Jokic", 1)) == ""


def test_a_leaderboard_gets_the_note_if_anyone_in_it_has_gaps(reader: psycopg.Connection) -> None:
    rows = [("Nikola Jokic", 1), ("Magic Johnson", 2)]
    assert note(reader, "SELECT full_name, sum(stl) FROM t", *rows) == STEALS_NOTE


def test_only_the_seasons_and_season_types_asked_about_count(reader: psycopg.Connection) -> None:
    one_season = CAREER_STEALS.format("Magic").replace(
        "GROUP", "AND g.season = '{}' GROUP"
    )  # e.g. "Magic's steals in 1990-91"
    assert note(reader, one_season.format("1990-91"), ("Magic Johnson", 2)) == ""
    assert note(reader, one_season.format("1981-82"), ("Magic Johnson", None)) == STEALS_NOTE
    playoffs = CAREER_STEALS.format("Magic").replace("Regular Season", "Playoffs")
    assert note(reader, playoffs, ("Magic Johnson", None)) == ""


def test_no_note_without_a_partly_recorded_stat_or_a_player(reader: psycopg.Connection) -> None:
    assert note(reader, "SELECT full_name, sum(pts) FROM t", ("Magic Johnson", 40)) == ""
    assert note(reader, "SELECT sum(stl) FROM t", (4,)) == ""


def test_partly_recorded_stats_come_from_the_data(
    connect_as: ConnectAs, reader: psycopg.Connection
) -> None:
    # Steals are in half the 1981-82 rows and in every row from 1990-91.
    assert partly_recorded_stats(reader) == {"stl": ("1981-82", "1990-91")}
