"""The daily update: bring the current season up to date on Neon (the live site's
database) and, if it's running, the local database too.

    uv run --env-file .env python -m nba_query_app.ingest.update

A Windows scheduled task runs it daily (4 pm Perth time) and whenever you sign in to Windows
(scripts/daily_update.sh, installed by scripts/schedule_update.sh). Each run:
1. downloads the current season once: each season type's player and team logs
   (two requests each, so at most 8);
2. loads them into each database (unchanged rows are skipped, so a run with
   nothing new changes nothing, and a missed day is caught up by the next run);
3. refreshes player details (new players and their birth dates), and re-checks
   today's share of the season's birth dates (player_details.recheck_birth_dates);
4. runs the data-quality checks;
5. after a run with no problems that updated the local database, publishes a new
   data snapshot on GitHub (db/publish.py) if that database's data changed since
   the last one published (PUBLISHED_FILE). --no-publish skips it.
Nothing is loaded anywhere unless every download worked, and a problem with one
season type leaves the data as it was.

It's quiet on a normal day. If something needs a person (a download or load
failed, Neon couldn't be reached, the quality checks found something not already
explained, or publishing the snapshot failed), it shows a Windows notification
(nba_query_app.notify) and exits with status 1. With --retry-later, problems that
may clear up by themselves (NBA.com or Neon not answering) don't notify: it exits
with status 75 instead, and daily_update.sh tries once more an hour later, which
notifies if it fails again.

Scheduled runs update once a day, from 4 pm Perth time (DAILY_TIME), when the
night's games are finished (about 2 pm Perth), and never before it, even after a
missed day, so the site never shows a night half loaded. Each update that loaded
Neon records its time in STATE_FILE; `--is-due` says whether one is due (exit 0) or
not (exit NOT_DUE), which daily_update.sh asks first, so the other runs that day
stop at once. Run by hand, the update always runs.

The local database is optional: if it can't be reached (its container or Docker
stopped), it's skipped with a note, not an alert, and no snapshot is published
that day. daily_update.sh starts the container first when Docker Desktop is running.
"""

import argparse
import os
import time
import traceback
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from datetime import time as clock
from functools import cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import psycopg

from nba_query_app.db.publish import publish_snapshot
from nba_query_app.db.target import LOCAL, NEON
from nba_query_app.ingest.backfill import FetchedSeason, fetch_season, jobs, load_season
from nba_query_app.ingest.fetch import (
    SEASON_TYPES,
    FetchError,
    fetch_league_game_log,
    fetch_player_index,
    fetch_player_info,
)
from nba_query_app.ingest.player_details import recheck_birth_dates, refresh_player_details
from nba_query_app.notify import windows_notification
from nba_query_app.quality import report, run_checks
from nba_query_app.seasons import nba_today, season_for_date
from nba_query_app.terminal import line_buffered_stdout

LOG_FILE = "logs/daily-update.log"  # in the project folder; written by daily_update.sh
STATE_FILE = Path("logs/last-update.txt")  # when the last update loaded Neon (UTC)
# The local database's data version when its snapshot was last published.
PUBLISHED_FILE = Path("logs/last-published.txt")
# New games are complete by this time each day (keep in step with schedule_update.sh).
DAILY_TIME = (ZoneInfo("Australia/Perth"), clock(16, 0))
NOT_DUE = 10  # --is-due's exit status when the last update is still current
# The exit status for "only temporary problems, not notified": daily_update.sh tries
# again later (75 is the usual code for "temporary failure, try again").
TRY_AGAIN_LATER = 75


@dataclass(frozen=True)
class Target:
    name: str  # "Neon" or "local", for the log and the notification
    url: str
    required: bool  # if it can't be reached: an alert (Neon), or skipped (local)


@dataclass
class UpdateResult:
    season: str
    problems: list[str] = field(default_factory=list)  # each needs a person; empty is good
    # The ones that may well clear up by themselves (NBA.com or Neon not answering).
    temporary: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)  # targets whose data was loaded
    notes: list[str] = field(default_factory=list)  # worth a line in the log, no more


def check_quality(conn: psycopg.Connection, season: str, log: Callable[[str], None]) -> int:
    """Run the data-quality checks and log the report; returns the unexplained count."""
    return report(run_checks(conn, season), log=log)


def targets_from_env(include_local: bool = True) -> list[Target]:
    """Neon always (the live site), then the local database if its setting exists."""
    neon = os.environ.get(NEON)
    if not neon:
        raise SystemExit(f"{NEON} isn't set: add it to .env (see .env.example)")
    targets = [Target("Neon", neon, required=True)]
    local = os.environ.get(LOCAL)
    if include_local and local:
        targets.append(Target("local", local, required=False))
    return targets


def run_update(
    targets: Sequence[Target],
    today: date,
    *,
    fetch: Callable[[str, str, str], dict[str, Any]] = fetch_league_game_log,
    fetch_index: Callable[[], dict[str, Any]] = fetch_player_index,
    fetch_info: Callable[[int], dict[str, Any] | None] = fetch_player_info,
    connect: Callable[..., psycopg.Connection] = psycopg.connect,
    quality: Callable[[psycopg.Connection, str, Callable[[str], None]], int] = check_quality,
    pause_seconds: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = print,
) -> UpdateResult:
    """Download the season once, then load and check each target. Never raises for
    an expected failure: each goes in the result's problems."""
    season = season_for_date(today)
    result = UpdateResult(season)

    # 1. Download everything first, so a failure leaves every database as it was.
    fetched: list[FetchedSeason] = []
    try:
        for index, (season_, season_type) in enumerate(jobs([season], SEASON_TYPES)):
            if index:
                sleep(pause_seconds)  # be polite to stats.nba.com
            fetched.append(
                fetch_season(
                    season_, season_type, fetch=fetch, pause_seconds=pause_seconds, sleep=sleep
                )
            )
    except Exception as error:  # FetchError, NormalizeError, or anything unexpected
        result.problems.append(f"Downloading {season} failed: {error}")
        if isinstance(error, FetchError):  # not a NormalizeError: retrying won't fix data
            result.temporary.append(result.problems[-1])
        log(traceback.format_exc())
        return result

    # Each target looks up the same players: ask NBA.com once for each.
    index_once = cache(fetch_index)
    info_once = cache(fetch_info)

    for target in targets:
        log(f"--- {target.name} ---")
        try:
            conn = connect(target.url, connect_timeout=15)
        except psycopg.OperationalError as error:
            if target.required:
                result.problems.append(f"Couldn't connect to {target.name}: {error}")
                result.temporary.append(result.problems[-1])
            else:
                result.notes.append(f"{target.name} database not running; skipped.")
                log(result.notes[-1])
            continue
        try:
            with conn:
                _update_target(
                    conn, target, fetched, today, result, index_once, info_once, quality,
                    pause_seconds, sleep, log,
                )  # fmt: skip
        except Exception as error:
            result.problems.append(f"Updating {target.name} failed: {error}")
            log(traceback.format_exc())
    return result


def _update_target(
    conn: psycopg.Connection,
    target: Target,
    fetched: list[FetchedSeason],
    today: date,
    result: UpdateResult,
    fetch_index: Callable[[], dict[str, Any]],
    fetch_info: Callable[[int], dict[str, Any] | None],
    quality: Callable[[psycopg.Connection, str, Callable[[str], None]], int],
    pause_seconds: float,
    sleep: Callable[[float], None],
    log: Callable[[str], None],
) -> None:
    for season in fetched:
        load_season(conn, season, log=log)
    refresh_player_details(
        conn, fetch_index=fetch_index, fetch_info=fetch_info, pause_seconds=pause_seconds,
        sleep=sleep, log=log,
    )  # fmt: skip
    changes = recheck_birth_dates(
        conn, result.season, today, fetch_info=fetch_info, pause_seconds=pause_seconds,
        sleep=sleep, log=log,
    )  # fmt: skip
    result.updated.append(target.name)
    for change in changes:
        result.notes.append(
            f"{target.name}: {change.full_name}'s birth date changed, {change.old} to {change.new}."
        )
    version, latest = conn.execute("SELECT data_version, latest_game_date FROM nba.meta").fetchone()
    log(f"{target.name}: data version {version}, latest game {latest}.")
    found = quality(conn, result.season, log)
    if found:
        result.problems.append(
            f"{target.name}: the data-quality checks found {found} unexplained problem(s)."
        )


def utc_now() -> datetime:  # a function, so tests can set the time
    return datetime.now(UTC)


def todays_daily_time(now: datetime) -> datetime:
    """Today's DAILY_TIME (today in its own zone), for an aware datetime `now`."""
    zone, at = DAILY_TIME
    return datetime.combine(now.astimezone(zone).date(), at, zone)


def is_due(now: datetime, state_file: Path | None = None) -> bool:
    """Whether a scheduled update should run: it's today's DAILY_TIME or later, and
    none has worked since (or none is recorded, or the record can't be read). Never
    earlier in the day, even after a missed day: that night's games may still be in
    progress, and loading part of a night would be out of date within hours."""
    daily_time = todays_daily_time(now)
    if now < daily_time:
        return False
    try:
        last = datetime.fromisoformat((state_file or STATE_FILE).read_text().strip())
    except (OSError, ValueError):
        return True
    return last < daily_time


def record_update(now: datetime, state_file: Path | None = None) -> None:
    state_file = state_file or STATE_FILE
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(now.astimezone(UTC).isoformat() + "\n")


def publish_if_changed(
    url: str,
    *,
    connect: Callable[..., psycopg.Connection] = psycopg.connect,
    publish: Callable[..., Any] = publish_snapshot,
    state_file: Path | None = None,
    log: Callable[[str], None] = print,
) -> bool:
    """Publish the snapshot of the database at `url` (the local one) unless its data
    version is the one last published (PUBLISHED_FILE), so a day with nothing new
    uploads nothing. Returns whether it published; a failure raises (and isn't
    recorded, so the next update tries again)."""
    state_file = state_file or PUBLISHED_FILE
    with connect(url, connect_timeout=15) as conn:
        (version,) = conn.execute("SELECT data_version FROM nba.meta").fetchone()
        conn.rollback()  # the export starts its own transaction
        try:
            last = int(state_file.read_text().strip())
        except (OSError, ValueError):
            last = None
        if last == version:
            log(f"Snapshot: already published at data version {version}.")
            return False
        publish(conn, log=log)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(f"{version}\n")
    return True


def only_temporary(result: UpdateResult) -> bool:
    """Whether every problem may clear up by itself, so it's worth one more try."""
    return bool(result.problems) and len(result.temporary) == len(result.problems)


def notification_text(result: UpdateResult) -> tuple[str, str]:
    """The notification's title and message for a run with problems."""
    title = "NBA data update needs a look"
    message = " ".join(result.problems) + f" Details: {LOG_FILE} in the project folder."
    return title, message


def main(argv: Sequence[str] | None = None) -> None:
    line_buffered_stdout()
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--no-local", action="store_true", help="update Neon only, not the local database"
    )
    parser.add_argument(
        "--retry-later",
        action="store_true",
        help=f"if every problem is temporary (NBA.com or Neon not answering), don't notify: "
        f"exit with status {TRY_AGAIN_LATER} so the caller can try again later",
    )
    parser.add_argument(
        "--is-due",
        action="store_true",
        help=f"only check whether an update is due: exit 0 if so, {NOT_DUE} if the last "
        "one is still current (nothing new can have finished since)",
    )
    parser.add_argument(
        "--no-publish",
        action="store_true",
        help="don't publish a new data snapshot to GitHub, even if the data changed",
    )
    args = parser.parse_args(argv)
    if args.is_due:
        now = utc_now()
        if is_due(now):
            return
        daily_time = todays_daily_time(now)
        reason = (
            f"waiting for {daily_time:%H:%M %Z}, when the night's games are finished"
            if now < daily_time
            else f"already updated since {daily_time:%H:%M %Z}"
        )
        print(f"{now.astimezone():%Y-%m-%d %H:%M %Z}: not due ({reason}).")
        raise SystemExit(NOT_DUE)
    started = time.perf_counter()
    today = nba_today()
    print(f"Daily update for {season_for_date(today)} (NBA date {today}).")
    targets: list[Target] = []
    try:
        targets = targets_from_env(include_local=not args.no_local)
        result = run_update(targets, today)
    except SystemExit as error:  # a missing setting
        result = UpdateResult(season_for_date(today), problems=[str(error)])
    except Exception as error:  # a bug, not an expected failure: still say so
        traceback.print_exc()
        result = UpdateResult(season_for_date(today), problems=[f"The update crashed: {error}"])

    if "Neon" in result.updated:  # the live site's data is current, even if not all is well
        record_update(utc_now())
    # Only a clean run publishes, from the local copy (see db/publish.py).
    local = next((t for t in targets if t.name == "local"), None)
    if not result.problems and local and local.name in result.updated and not args.no_publish:
        try:
            publish_if_changed(local.url)
        except Exception as error:
            traceback.print_exc()
            result.problems.append(f"Publishing the data snapshot failed: {error}")
    for note in result.notes:
        print(f"Note: {note}")
    seconds = time.perf_counter() - started
    if not result.problems:
        print(f"Done in {seconds:.0f}s: all good.")
        return
    for problem in result.problems:
        print(f"PROBLEM: {problem}")
    if args.retry_later and only_temporary(result):
        print(f"Finished in {seconds:.0f}s; only temporary problems, so not notifying yet.")
        raise SystemExit(TRY_AGAIN_LATER)
    title, message = notification_text(result)
    if not windows_notification(title, message):
        print("(Couldn't show a Windows notification.)")
    print(f"Finished in {seconds:.0f}s with {len(result.problems)} problem(s).")
    raise SystemExit(1)


if __name__ == "__main__":
    main()
