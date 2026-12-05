"""The daily update: download once, load every database, alert only when needed."""

import base64
import json
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
import pytest

from nba_query_app.db.migrate import apply_migrations
from nba_query_app.ingest import update as update_module
from nba_query_app.ingest.fetch import FetchError
from nba_query_app.ingest.update import (
    TRY_AGAIN_LATER,
    Target,
    UpdateResult,
    notification_text,
    only_temporary,
    publish_if_changed,
    run_update,
    targets_from_env,
)
from nba_query_app.notify import notification_script, windows_notification

FIXTURES = Path(__file__).parent / "fixtures"
PLAYER_LOG = FIXTURES / "leaguegamelog_2026-27_two_games.json"
TEAM_LOG = FIXTURES / "leaguegamelog_2026-27_two_games_team.json"
INDEX = FIXTURES / "playerindex_sample.json"
TODAY = date(2026, 11, 20)  # in the 2026-27 season
UNREACHABLE = "postgresql://nobody:x@127.0.0.1:1/none"  # nothing listens on port 1


def empty_log() -> dict:
    headers = json.loads(PLAYER_LOG.read_text())["resultSets"][0]["headers"]
    return {"resultSets": [{"headers": headers, "rowSet": []}]}


class FakeNba:
    """stats.nba.com: two real 2026-27 regular-season games, nothing else; counts calls."""

    def __init__(self, fail_on: str | None = None) -> None:
        self.calls: list[tuple] = []
        self.fail_on = fail_on

    def log(self, season: str, season_type: str, level: str) -> dict:
        self.calls.append((season_type, level))
        if season_type == self.fail_on:
            raise FetchError(f"Giving up on {season} {season_type}")
        if season_type == "Regular Season":
            return json.loads((PLAYER_LOG if level == "player" else TEAM_LOG).read_text())
        return empty_log()

    def index(self) -> dict:
        self.calls.append(("index",))
        return json.loads(INDEX.read_text())

    def info(self, player_id: int) -> None:
        self.calls.append(("info", player_id))
        return None


@pytest.fixture
def migrated_url(db: psycopg.Connection, test_db_url: str) -> str:
    apply_migrations(db)
    return test_db_url


def update(targets, nba, quality=lambda conn, season, log: 0, logs=None):
    return run_update(
        targets,
        TODAY,
        fetch=nba.log,
        fetch_index=nba.index,
        fetch_info=nba.info,
        quality=quality,
        sleep=lambda s: None,
        log=(logs if logs is not None else []).append,
    )


def game_log_calls(nba: FakeNba) -> list[tuple]:
    return [call for call in nba.calls if call[0] not in ("index", "info")]


def game_rows(url: str) -> int:
    with psycopg.connect(url) as conn:
        return conn.execute("SELECT count(*) FROM nba.player_game_stats").fetchone()[0]


def test_a_normal_day_loads_the_season_with_no_problems(migrated_url: str) -> None:
    nba = FakeNba()
    result = update([Target("Neon", migrated_url, required=True)], nba)

    assert result.season == "2026-27"
    assert result.problems == []
    assert game_rows(migrated_url) > 0
    # Every season type for 2026-27, player and team logs: 8 requests.
    assert len(game_log_calls(nba)) == 8


def test_two_databases_share_one_download(migrated_url: str) -> None:
    nba = FakeNba()
    targets = [Target("Neon", migrated_url, True), Target("local", migrated_url, False)]
    result = update(targets, nba)

    assert result.problems == []
    assert len(game_log_calls(nba)) == 8  # not 16
    assert nba.calls.count(("index",)) == 1  # the player index too
    infos = [c for c in nba.calls if c[0] == "info"]
    assert len(infos) == len(set(infos))  # each birth date asked for once


def test_a_failed_download_loads_nothing_and_is_a_problem(migrated_url: str) -> None:
    nba = FakeNba(fail_on="Playoffs")  # the last season type, after the others worked
    result = update([Target("Neon", migrated_url, True)], nba)

    assert result.problems == ["Downloading 2026-27 failed: Giving up on 2026-27 Playoffs"]
    assert game_rows(migrated_url) == 0  # the regular season wasn't loaded either


def test_neon_unreachable_is_a_problem_but_local_unreachable_is_only_a_note() -> None:
    result = update(
        [Target("Neon", UNREACHABLE, True), Target("local", UNREACHABLE, False)], FakeNba()
    )

    assert len(result.problems) == 1
    assert result.problems[0].startswith("Couldn't connect to Neon:")
    assert result.notes == ["local database not running; skipped."]


def test_unexplained_quality_problems_need_a_person(migrated_url: str) -> None:
    result = update(
        [Target("Neon", migrated_url, True)], FakeNba(), quality=lambda conn, season, log: 2
    )
    assert result.problems == ["Neon: the data-quality checks found 2 unexplained problem(s)."]


def test_an_error_while_loading_one_database_is_a_problem_and_the_next_still_runs(
    migrated_url: str,
) -> None:
    def broken_quality(conn, season, log):
        raise RuntimeError("boom")

    targets = [Target("Neon", migrated_url, True), Target("local", UNREACHABLE, False)]
    result = update(targets, FakeNba(), quality=broken_quality)

    assert result.problems == ["Updating Neon failed: boom"]
    assert result.notes == ["local database not running; skipped."]


def test_the_notification_says_what_went_wrong_and_where_to_look(migrated_url: str) -> None:
    result = update([Target("Neon", UNREACHABLE, True)], FakeNba())
    title, message = notification_text(result)

    assert title == "NBA data update needs a look"
    assert message.startswith("Couldn't connect to Neon:")
    assert message.endswith("Details: logs/daily-update.log in the project folder.")


def test_targets_are_neon_then_local(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEON_DATABASE_URL", "postgresql://neon")
    monkeypatch.setenv("DATABASE_URL", "postgresql://local")

    assert targets_from_env() == [
        Target("Neon", "postgresql://neon", True),
        Target("local", "postgresql://local", False),
    ]
    assert targets_from_env(include_local=False) == [Target("Neon", "postgresql://neon", True)]

    monkeypatch.delenv("NEON_DATABASE_URL")
    with pytest.raises(SystemExit, match="NEON_DATABASE_URL isn't set"):
        targets_from_env()


# --- Trying again later --------------------------------------------------------------


def test_nba_or_neon_not_answering_is_temporary(migrated_url: str) -> None:
    download = update([Target("Neon", migrated_url, True)], FakeNba(fail_on="Playoffs"))
    neon = update([Target("Neon", UNREACHABLE, True)], FakeNba())

    assert only_temporary(download) and only_temporary(neon)


def test_bad_data_or_quality_problems_are_not_temporary(migrated_url: str) -> None:
    def bad_data(season, season_type, level):
        return {"resultSets": [{"headers": ["GAME_ID"], "rowSet": [["x"]]}]}

    nba = FakeNba()
    nba.log = bad_data  # a response normalize rejects: retrying won't change it
    quality = update(
        [Target("Neon", migrated_url, True)], FakeNba(), quality=lambda conn, season, log: 1
    )

    assert not only_temporary(update([Target("Neon", migrated_url, True)], nba))
    assert not only_temporary(quality)
    assert not only_temporary(UpdateResult("2026-27"))  # no problems: nothing to retry


def run_main(monkeypatch, result: UpdateResult, *args: str) -> tuple[int, list]:
    """Run the command with run_update replaced; returns (exit status, notifications)."""
    shown: list = []
    monkeypatch.setenv("NEON_DATABASE_URL", "postgresql://neon")
    monkeypatch.setattr(update_module, "run_update", lambda targets, today: result)
    monkeypatch.setattr(
        update_module, "windows_notification", lambda title, message: shown.append(title) or True
    )
    try:
        update_module.main(list(args))
    except SystemExit as exit_:
        return exit_.code, shown
    return 0, shown


def test_retry_later_holds_back_the_notification_for_temporary_problems(monkeypatch) -> None:
    temporary = UpdateResult("2026-27", problems=["Couldn't connect to Neon: x"])
    temporary.temporary = list(temporary.problems)

    assert run_main(monkeypatch, temporary, "--retry-later") == (TRY_AGAIN_LATER, [])
    # Without it (the retry an hour later), the same problem notifies.
    assert run_main(monkeypatch, temporary) == (1, ["NBA data update needs a look"])


def test_retry_later_still_notifies_at_once_for_other_problems(monkeypatch) -> None:
    mixed = UpdateResult("2026-27", problems=["Couldn't connect to Neon: x", "Neon: quality"])
    mixed.temporary = mixed.problems[:1]

    assert run_main(monkeypatch, mixed, "--retry-later") == (1, ["NBA data update needs a look"])
    assert run_main(monkeypatch, UpdateResult("2026-27"), "--retry-later") == (0, [])


# --- Notifications --------------------------------------------------------------------


def test_notification_text_cannot_break_out_of_its_quotes() -> None:
    script = notification_script("Title", "it's \u2019quoted\u2019; Remove-Item C:\\")
    assert "'it''s \u2019\u2019quoted\u2019\u2019; Remove-Item C:\\'" in script


def test_long_messages_are_shortened() -> None:
    script = notification_script("Title", "x" * 1000)
    assert "x" * 399 + "…'" in script
    assert "x" * 400 not in script


def test_the_script_is_sent_encoded_to_powershell() -> None:
    sent = []
    assert windows_notification("T", "M", run=lambda args, **kw: sent.append(args))

    program, *options, encoded = sent[0]
    assert program.endswith("powershell.exe")
    assert options == ["-NoProfile", "-NonInteractive", "-EncodedCommand"]
    assert base64.b64decode(encoded).decode("utf-16-le") == notification_script("T", "M")


def test_no_powershell_means_no_notification_rather_than_a_crash() -> None:
    def missing(args, **kw):
        raise FileNotFoundError("powershell.exe")

    assert windows_notification("T", "M", run=missing) is False


# --- Once a day ------------------------------------------------------------------------


def perth(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo("Australia/Perth"))


def test_todays_daily_time_is_4pm_perth_on_perths_date() -> None:
    from nba_query_app.ingest.update import todays_daily_time

    assert todays_daily_time(perth("2026-12-06 09:00")) == perth("2026-12-06 16:00")
    # 11 pm on the 5th in New York is already the 6th in Perth.
    new_york = datetime(2026, 12, 5, 23, 0, tzinfo=ZoneInfo("America/New_York"))
    assert todays_daily_time(new_york) == perth("2026-12-06 16:00")


def test_an_update_is_due_once_from_each_4pm_perth(tmp_path: Path) -> None:
    from nba_query_app.ingest.update import is_due, record_update

    state = tmp_path / "logs" / "last-update.txt"
    assert not is_due(perth("2026-12-06 09:00"), state)  # never before 4 pm...
    assert is_due(perth("2026-12-06 16:00"), state)  # ...nothing recorded yet

    record_update(perth("2026-12-06 16:05"), state)
    assert not is_due(perth("2026-12-06 19:00"), state)  # done for today
    assert not is_due(perth("2026-12-07 15:59"), state)
    assert is_due(perth("2026-12-07 16:00"), state)  # the next night's games are in


def test_a_missed_day_still_waits_for_4pm(tmp_path: Path) -> None:
    from nba_query_app.ingest.update import is_due, record_update

    state = tmp_path / "last-update.txt"
    record_update(perth("2026-12-04 17:00"), state)  # the 5th was missed
    # The 6th's games may still be in progress in the morning: don't load half a night.
    assert not is_due(perth("2026-12-06 09:00"), state)
    assert is_due(perth("2026-12-06 16:00"), state)  # catches up both nights at once


def test_an_unreadable_record_means_due(tmp_path: Path) -> None:
    from nba_query_app.ingest.update import is_due

    state = tmp_path / "last-update.txt"
    state.write_text("not a time")
    assert is_due(perth("2026-12-06 16:30"), state)


def test_only_an_update_that_loaded_neon_is_recorded(monkeypatch, tmp_path: Path) -> None:
    state = tmp_path / "last-update.txt"
    monkeypatch.setattr(update_module, "STATE_FILE", state)
    failed = UpdateResult("2026-27", problems=["Downloading 2026-27 failed: x"])
    assert run_main(monkeypatch, failed)[0] == 1
    assert not state.exists()

    # Loaded, but the quality checks found something: the data is current, so it counts.
    loaded = UpdateResult("2026-27", problems=["Neon: quality"], updated=["Neon"])
    assert run_main(monkeypatch, loaded)[0] == 1
    assert state.exists()


def test_is_due_exits_quietly_with_its_own_status(monkeypatch, tmp_path: Path) -> None:
    from nba_query_app.ingest.update import NOT_DUE, record_update

    state = tmp_path / "last-update.txt"
    monkeypatch.setattr(update_module, "STATE_FILE", state)
    monkeypatch.setattr(update_module, "utc_now", lambda: perth("2026-12-06 09:00"))
    assert run_main(monkeypatch, UpdateResult("2026-27"), "--is-due") == (NOT_DUE, [])

    monkeypatch.setattr(update_module, "utc_now", lambda: perth("2026-12-06 17:00"))
    assert run_main(monkeypatch, UpdateResult("2026-27"), "--is-due") == (0, [])
    record_update(perth("2026-12-06 16:30"), state)
    assert run_main(monkeypatch, UpdateResult("2026-27"), "--is-due") == (NOT_DUE, [])


# --- Publishing the snapshot ----------------------------------------------------------


def test_the_snapshot_is_published_only_when_the_data_changed(
    migrated_url: str, tmp_path: Path
) -> None:
    state = tmp_path / "last-published.txt"
    published: list[int] = []

    def publish(conn: psycopg.Connection, log) -> None:
        published.append(conn.execute("SELECT data_version FROM nba.meta").fetchone()[0])

    def run() -> bool:
        return publish_if_changed(
            migrated_url, publish=publish, state_file=state, log=lambda line: None
        )

    assert run() is True
    assert run() is False  # same data version: nothing to upload
    with psycopg.connect(migrated_url, autocommit=True) as conn:
        conn.execute("UPDATE nba.meta SET data_version = data_version + 1")
    assert run() is True
    assert published == [published[0], published[0] + 1]
    assert state.read_text() == f"{published[1]}\n"


def test_a_failed_publish_is_tried_again_next_time(migrated_url: str, tmp_path: Path) -> None:
    state = tmp_path / "last-published.txt"

    def fail(conn: psycopg.Connection, log) -> None:
        raise RuntimeError("gh release create failed: HTTP 401")

    with pytest.raises(RuntimeError):
        publish_if_changed(migrated_url, publish=fail, state_file=state, log=lambda line: None)

    assert not state.exists()


def run_main_publishing(monkeypatch, tmp_path: Path, result: UpdateResult, *args: str):
    """run_main with the local database set, recording which URLs were published."""
    published: list[str] = []
    monkeypatch.setattr(update_module, "STATE_FILE", tmp_path / "last-update.txt")
    monkeypatch.setenv("DATABASE_URL", "postgresql://local")
    monkeypatch.setattr(
        update_module, "publish_if_changed", lambda url: published.append(url) or True
    )
    return run_main(monkeypatch, result, *args), published


def test_a_clean_run_that_updated_the_local_database_publishes(monkeypatch, tmp_path) -> None:
    clean = UpdateResult("2026-27", updated=["Neon", "local"])

    assert run_main_publishing(monkeypatch, tmp_path, clean) == ((0, []), ["postgresql://local"])
    assert run_main_publishing(monkeypatch, tmp_path, clean, "--no-publish")[1] == []
    neon_only = UpdateResult("2026-27", updated=["Neon"])  # local skipped
    assert run_main_publishing(monkeypatch, tmp_path, neon_only)[1] == []


def test_a_run_with_problems_doesnt_publish(monkeypatch, tmp_path) -> None:
    quality = UpdateResult("2026-27", problems=["local: quality"], updated=["Neon", "local"])

    assert run_main_publishing(monkeypatch, tmp_path, quality)[1] == []


def test_a_failed_publish_needs_a_person(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(update_module, "STATE_FILE", tmp_path / "last-update.txt")
    monkeypatch.setenv("DATABASE_URL", "postgresql://local")

    def fail(url: str) -> bool:
        raise RuntimeError("gh release create failed: HTTP 401")

    monkeypatch.setattr(update_module, "publish_if_changed", fail)
    clean = UpdateResult("2026-27", updated=["Neon", "local"])

    assert run_main(monkeypatch, clean, "--retry-later") == (1, ["NBA data update needs a look"])
    assert "Publishing the data snapshot failed" in clean.problems[0]
