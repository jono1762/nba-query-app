"""Download from stats.nba.com: game logs (one row per player per game, or per team
per game) and player details (the player index, and one player's info).

stats.nba.com blocks cloud servers, so this only works from a home connection.
It is also occasionally slow or flaky, so failed requests are retried with
increasing waits (5s, 10s, ...) before giving up.

Each attempt also has a hard total time limit (`deadline`). The `timeout` passed
to requests only limits each wait for the next piece of data, so a server that
keeps sending a trickle could hold a request open for ever; past the deadline the
attempt counts as failed (the stuck request is left to finish in the background).
That lets the unattended daily update fail and say so rather than hang.
"""

import threading
import time
from collections.abc import Callable
from typing import Any

import requests
from nba_api.stats.endpoints import commonplayerinfo, leaguegamelog, playerindex

# Official, competitive games only; exhibitions (All-Star, preseason) are excluded.
# The NBA Cup final exists from 2023-24, play-in from 2019-20.
SEASON_TYPES = ("Regular Season", "NBA Cup Final", "Play-In", "Playoffs")
# stats.nba.com's names. "IST" (in-season tournament) returns every Cup game, not
# just the final; ingest/cup.py splits that response (see backfill.py).
API_SEASON_TYPE = {
    "Regular Season": "Regular Season",
    "NBA Cup Final": "IST",
    "Play-In": "PlayIn",
    "Playoffs": "Playoffs",
}


# "player": one row per player per game (box score lines).
# "team": one row per team per game (final score and team totals).
LEVELS = {"player": "P", "team": "T"}


class FetchError(RuntimeError):
    """stats.nba.com didn't return usable data after all retries."""


class DeadlineError(TimeoutError):
    """One attempt took longer than its total time limit."""


def _within(call: Callable[[], dict[str, Any]], seconds: float) -> dict[str, Any]:
    """Run call() and return its result, or raise DeadlineError after `seconds`.

    It runs on a daemon thread, which can't be stopped: past the deadline it's
    abandoned, and it can't keep the program from exiting."""
    outcome: dict[str, Any] = {}

    def run() -> None:
        try:
            outcome["value"] = call()
        except BaseException as error:  # handed back to the caller below
            outcome["error"] = error

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        raise DeadlineError(f"no complete response within {seconds:g}s")
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


def _with_retries(
    call: Callable[[], dict[str, Any]],
    what: str,
    attempts: int,
    backoff_seconds: float,
    sleep: Callable[[float], None],
    deadline: float,
    empty_means_no_record: bool = False,
) -> dict[str, Any]:
    """Make the request, retrying with increasing waits; check the shape we rely on.
    Each attempt gets at most `deadline` seconds in all.

    With empty_means_no_record, an empty response ({}) is a valid answer ("the source
    has no record"); otherwise it counts as a failure and is retried.
    """
    for attempt in range(1, attempts + 1):
        try:
            response = _within(call, deadline)
            if empty_means_no_record and response == {}:
                return response
            response["resultSets"][0]["rowSet"]  # noqa: B018 - check the shape we rely on
            return response
        # RequestException: network/timeout. DeadlineError: over the total time limit.
        # ValueError: body wasn't JSON (often a block page).
        # KeyError/IndexError/TypeError: JSON, but not the shape we expect.
        except (
            requests.RequestException,
            DeadlineError,
            ValueError,
            KeyError,
            IndexError,
            TypeError,
        ) as error:
            if attempt == attempts:
                raise FetchError(
                    f"Giving up on {what} after {attempts} attempts: {error!r}"
                ) from error
            sleep(backoff_seconds * attempt)
    raise AssertionError("unreachable")


def _request_league_game_log(
    season: str, season_type: str, level: str, timeout: float
) -> dict[str, Any]:
    endpoint = leaguegamelog.LeagueGameLog(
        season=season,
        season_type_all_star=API_SEASON_TYPE[season_type],
        player_or_team_abbreviation=LEVELS[level],
        timeout=timeout,
    )
    return endpoint.get_dict()


def fetch_league_game_log(
    season: str,
    season_type: str,
    level: str = "player",
    *,
    attempts: int = 3,
    backoff_seconds: float = 5.0,
    timeout: float = 60.0,
    deadline: float = 120.0,
    request: Callable[[str, str, str, float], dict[str, Any]] = _request_league_game_log,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Return the raw LeagueGameLog response for one season, season type and level.

    `timeout` limits each wait for data, `deadline` each attempt in all (seconds).
    `request` and `sleep` can be swapped out in tests so nothing hits the network.
    """
    if season_type not in SEASON_TYPES:
        raise ValueError(f"season_type must be one of {SEASON_TYPES}, got {season_type!r}")
    if level not in LEVELS:
        raise ValueError(f"level must be one of {tuple(LEVELS)}, got {level!r}")

    return _with_retries(
        lambda: request(season, season_type, level, timeout),
        f"{season} {season_type} ({level} log)",
        attempts,
        backoff_seconds,
        sleep,
        deadline,
    )


def _request_player_index(timeout: float) -> dict[str, Any]:
    # Any current season works: "historical" includes every player who ever played.
    endpoint = playerindex.PlayerIndex(historical_nullable="1", timeout=timeout)
    return endpoint.get_dict()


def fetch_player_index(
    *,
    attempts: int = 3,
    backoff_seconds: float = 5.0,
    timeout: float = 60.0,
    deadline: float = 120.0,
    request: Callable[[float], dict[str, Any]] = _request_player_index,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Every player in history, one row each: position, height, weight, college,
    country and draft. One request. No birth dates (see fetch_player_info)."""
    return _with_retries(
        lambda: request(timeout), "the player index", attempts, backoff_seconds, sleep, deadline
    )


def _request_player_info(player_id: int, timeout: float) -> dict[str, Any]:
    endpoint = commonplayerinfo.CommonPlayerInfo(
        player_id=player_id, timeout=timeout, get_request=False
    )
    try:
        endpoint.get_request()
    except KeyError:
        # nba_api fails to parse the empty body the source sends for an unknown player.
        if endpoint.nba_response.get_dict() == {}:
            return {}
        raise
    return endpoint.get_dict()


def fetch_player_info(
    player_id: int,
    *,
    attempts: int = 3,
    backoff_seconds: float = 5.0,
    timeout: float = 60.0,
    deadline: float = 120.0,
    request: Callable[[int, float], dict[str, Any]] = _request_player_info,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any] | None:
    """One player's info, including birth date. One request per player.

    Returns None if the source has no record of the player (it sends an empty body).
    """
    response = _with_retries(
        lambda: request(player_id, timeout),
        f"player {player_id}'s info",
        attempts,
        backoff_seconds,
        sleep,
        deadline,
        empty_means_no_record=True,
    )
    return response or None
