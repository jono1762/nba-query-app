"""Publish the data snapshot as the newest GitHub release, replacing the older one.

    uv run --env-file .env python -m nba_query_app.db.publish [--neon]

Exports the database (db/snapshot.py) and attaches the zip to a release named after
its newest game, `data-2026-12-04` ("NBA data up to 2026-12-04"), which becomes the
latest one that `snapshot restore` downloads (snapshot.LATEST_URL). Then every older
data release is deleted, with its tag, so the releases page shows one snapshot,
correctly dated. The new release exists before the old one goes, so the download
link always works. If a release for that date already exists (the data changed with
no newer games, e.g. a corrected birth date), its zip is replaced instead, which
leaves the file missing for a moment during the upload.

The daily update (ingest/update.py) runs this after a clean run that changed the
local database. It exports the local copy rather than Neon's: an export reads every
row, about 300 MB over the network each time, and Neon's free plan allows 5 GB of
network transfer a month before it suspends the database (the live site's); after
the update the two hold the same data.

Uses the `gh` command (GitHub's), signed in as someone who can create releases
in REPO (`gh auth login`).
"""

import argparse
import json
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import psycopg

from nba_query_app.db.snapshot import FILE_NAME, REPO, SnapshotInfo, export_snapshot
from nba_query_app.db.target import add_neon_option, admin_url
from nba_query_app.terminal import line_buffered_stdout

TAG_PREFIX = "data-"
GH_TIMEOUT_SECONDS = 900  # an upload of about 26 MB from home

# gh(args...) runs the gh command with those arguments and returns what it printed.
Gh = Callable[..., str]


class PublishError(RuntimeError):
    """The snapshot couldn't be published; the message says why."""


@dataclass(frozen=True)
class Published:
    tag: str
    replaced: bool  # an existing release for the same date got the new zip
    deleted: list[str]  # older data releases removed


def run_gh(*args: str) -> str:
    try:
        done = subprocess.run(
            ["gh", *args, "--repo", REPO],
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT_SECONDS,
        )
    except FileNotFoundError:
        raise PublishError("the gh command isn't installed") from None
    except subprocess.TimeoutExpired:
        raise PublishError(f"gh {args[0]} {args[1]} took over {GH_TIMEOUT_SECONDS} s") from None
    if done.returncode:
        detail = done.stderr.strip().splitlines()[-1] if done.stderr.strip() else "no details"
        raise PublishError(f"gh {args[0]} {args[1]} failed: {detail}")
    return done.stdout


def release_notes(info: SnapshotInfo) -> str:
    rows = info.rows
    return (
        f"Every official game from 1946-47 to {info.latest_game_date} (regular season, "
        "NBA Cup final, play-in, playoffs), with player details: "
        f"{rows['player_game_stats']:,} player rows, {rows['team_game_stats']:,} team rows, "
        f"{rows['games']:,} games, {rows['players']:,} players. Taken at migration "
        f"{info.migration}. Restore with `uv run --env-file .env python -m "
        "nba_query_app.db.snapshot restore` (see the README's Getting started)."
    )


def data_releases(gh: Gh) -> list[str]:
    """The tags of the data releases on GitHub (any others are left alone)."""
    releases = json.loads(gh("release", "list", "--json", "tagName", "--limit", "100"))
    return [r["tagName"] for r in releases if r["tagName"].startswith(TAG_PREFIX)]


def publish_snapshot(
    conn: psycopg.Connection, *, gh: Gh = run_gh, log: Callable[[str], None] = print
) -> Published:
    """Export `conn`'s data and publish it as the latest release; delete older ones."""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / FILE_NAME
        info = export_snapshot(conn, path)
        if info.latest_game_date is None:
            raise PublishError("the database has no games")
        tag = f"{TAG_PREFIX}{info.latest_game_date}"
        title = f"NBA data up to {info.latest_game_date}"
        notes = release_notes(info)
        existing = data_releases(gh)
        replaced = tag in existing
        if replaced:
            gh("release", "upload", tag, str(path), "--clobber")
            gh("release", "edit", tag, "--title", title, "--notes", notes, "--latest")
        else:
            gh("release", "create", tag, str(path), "--title", title, "--notes", notes, "--latest")
    deleted = [old for old in existing if old != tag]
    for old in deleted:
        gh("release", "delete", old, "--yes", "--cleanup-tag")
    log(
        f"Snapshot published: {tag} ({'zip replaced' if replaced else 'new release'}"
        + (f", deleted {', '.join(deleted)}" if deleted else "")
        + ")."
    )
    return Published(tag, replaced, deleted)


def main(argv: Sequence[str] | None = None) -> None:
    line_buffered_stdout()
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    add_neon_option(parser)
    args = parser.parse_args(argv)
    with psycopg.connect(admin_url(args.neon)) as conn:
        try:
            publish_snapshot(conn)
        except PublishError as error:
            raise SystemExit(f"Couldn't publish: {error}") from None


if __name__ == "__main__":
    main()
