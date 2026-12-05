"""Snapshots of the NBA data: every row of the nba tables in one zip file.

A snapshot holds rows only, never table definitions: the migrations stay the one
source of the schema. So it's restored into a database that has been migrated
and holds no NBA data yet, which is how a new local database or Neon gets the
full history in about a minute, without downloading 80 seasons from stats.nba.com.
After restoring, `backfill --from <current season>` tops up the newest games.

    uv run --env-file .env python -m nba_query_app.db.snapshot restore [FILE] [--neon]
    uv run --env-file .env python -m nba_query_app.db.snapshot export [FILE] [--neon]

Both use DATABASE_URL (the admin login), or NEON_DATABASE_URL with --neon. Nothing
but Python is needed: no pg_dump or pg_restore. `restore` without a FILE downloads
the latest published snapshot (LATEST_URL): the data release on GitHub carries
one, always named nba-snapshot.zip, which is also what `export` writes by default.
db/publish.py publishes a new one (the daily update runs it when the data changed).

Inside the zip: one CSV per table (with a header row, compressed), and
manifest.json saying which migration the data was taken at, the data version, the
newest game, and each table's columns and row count. Restoring checks the
database has that migration applied, loads every table in one transaction (so a
failure leaves it empty), checks the row counts, and sets nba.meta from the
manifest. nba.meta itself isn't a CSV: migration 001 creates its single row.
"""

import argparse
import json
import sys
import tempfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import psycopg
import requests
from psycopg import sql

from nba_query_app.db.target import add_neon_option, admin_url
from nba_query_app.seasons import season_for_date
from nba_query_app.terminal import line_buffered_stdout

FORMAT = 1
MANIFEST = "manifest.json"
# Every nba table except meta, parents before the tables that refer to them.
TABLES = (
    "teams",
    "players",
    "games",
    "player_details",
    "player_game_stats",
    "team_game_stats",
)
CHUNK_BYTES = 1 << 20
FILE_NAME = "nba-snapshot.zip"
REPO = "jono1762/nba-query-app"  # where snapshots are published (db/publish.py)
# GitHub redirects this to the file attached to the newest release.
LATEST_URL = f"https://github.com/{REPO}/releases/latest/download/{FILE_NAME}"
DOWNLOAD_TIMEOUT_SECONDS = 60


class SnapshotError(Exception):
    """The snapshot can't be restored here; the message says why."""


@dataclass(frozen=True)
class SnapshotInfo:
    migration: str
    data_version: int
    latest_game_date: str | None
    rows: dict[str, int]


def export_snapshot(conn: psycopg.Connection, path: Path) -> SnapshotInfo:
    """Write every row of the nba tables to `path`, as of one moment (a single
    read-only transaction, so a load running at the same time can't half-appear)."""
    conn.autocommit = False
    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
    try:
        migration = _latest_migration(conn)
        data_version, latest = conn.execute(
            "SELECT data_version, latest_game_date FROM nba.meta"
        ).fetchone()
        tables: dict[str, Any] = {}
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            for table in TABLES:
                columns = _columns(conn, table)
                copy_sql = sql.SQL("COPY nba.{} ({}) TO STDOUT (FORMAT csv, HEADER true)").format(
                    sql.Identifier(table), sql.SQL(", ").join(map(sql.Identifier, columns))
                )
                out = zf.open(f"{table}.csv", "w", force_zip64=True)
                with out, conn.cursor().copy(copy_sql) as copy:
                    for data in copy:
                        out.write(data)
                rows = conn.execute(
                    sql.SQL("SELECT count(*) FROM nba.{}").format(sql.Identifier(table))
                ).fetchone()[0]
                tables[table] = {"columns": columns, "rows": rows}
            manifest = {
                "format": FORMAT,
                "created": datetime.now(UTC).isoformat(timespec="seconds"),
                "migration": migration,
                "data_version": data_version,
                "latest_game_date": latest.isoformat() if latest else None,
                "tables": tables,
            }
            zf.writestr(MANIFEST, json.dumps(manifest, indent=2) + "\n")
    finally:
        conn.rollback()
    return _info(manifest)


def restore_snapshot(conn: psycopg.Connection, path: Path) -> SnapshotInfo:
    """Load the snapshot at `path` into a migrated database with no NBA data yet."""
    with zipfile.ZipFile(path) as zf:
        manifest = json.loads(zf.read(MANIFEST))
        if manifest.get("format") != FORMAT:
            raise SnapshotError(f"unknown snapshot format {manifest.get('format')!r}")
        conn.autocommit = False
        try:
            _check_target(conn, manifest)
            for table in TABLES:
                spec = manifest["tables"][table]
                copy_sql = sql.SQL("COPY nba.{} ({}) FROM STDIN (FORMAT csv, HEADER MATCH)").format(
                    sql.Identifier(table), sql.SQL(", ").join(map(sql.Identifier, spec["columns"]))
                )
                with zf.open(f"{table}.csv") as data, conn.cursor().copy(copy_sql) as copy:
                    while chunk := data.read(CHUNK_BYTES):
                        copy.write(chunk)
                loaded = conn.execute(
                    sql.SQL("SELECT count(*) FROM nba.{}").format(sql.Identifier(table))
                ).fetchone()[0]
                if loaded != spec["rows"]:
                    raise SnapshotError(f"{table}: loaded {loaded} rows, expected {spec['rows']}")
            conn.execute(
                "UPDATE nba.meta SET data_version = %s, latest_game_date = %s, updated_at = now()",
                (manifest["data_version"], manifest["latest_game_date"]),
            )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return _info(manifest)


def download(url: str, path: Path, get: Callable[..., Any] = requests.get) -> None:
    """Save the file at `url` to `path`."""
    with get(url, stream=True, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
        response.raise_for_status()
        with path.open("wb") as out:
            for chunk in response.iter_content(CHUNK_BYTES):
                out.write(chunk)


def _check_target(conn: psycopg.Connection, manifest: dict[str, Any]) -> None:
    try:
        rows = conn.execute("SELECT version FROM public.schema_migrations").fetchall()
    except psycopg.errors.UndefinedTable:
        rows = []  # never migrated
    if manifest["migration"] not in {row[0] for row in rows}:
        raise SnapshotError(
            f"the snapshot was taken at migration {manifest['migration']}, which this database "
            "hasn't applied: run `python -m nba_query_app.db.migrate` first"
        )
    for table in TABLES:
        if conn.execute(
            sql.SQL("SELECT EXISTS (SELECT FROM nba.{})").format(sql.Identifier(table))
        ).fetchone()[0]:
            raise SnapshotError(
                f"nba.{table} already has rows: a snapshot goes into a database with no NBA "
                "data yet (to update one, run the backfill instead)"
            )


def _latest_migration(conn: psycopg.Connection) -> str:
    return conn.execute("SELECT max(version) FROM public.schema_migrations").fetchone()[0]


def _columns(conn: psycopg.Connection, table: str) -> list[str]:
    rows = conn.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = 'nba' AND table_name = %s ORDER BY ordinal_position",
        (table,),
    ).fetchall()
    return [row[0] for row in rows]


def _info(manifest: dict[str, Any]) -> SnapshotInfo:
    return SnapshotInfo(
        migration=manifest["migration"],
        data_version=manifest["data_version"],
        latest_game_date=manifest["latest_game_date"],
        rows={table: spec["rows"] for table, spec in manifest["tables"].items()},
    )


def main(argv: list[str] | None = None) -> int:
    line_buffered_stdout()
    parser = argparse.ArgumentParser(description="Restore or export a snapshot of the NBA data.")
    commands = parser.add_subparsers(dest="command", required=True)
    restore = commands.add_parser("restore", help="load a snapshot into a new database")
    restore.add_argument("file", nargs="?", help="default: download the latest published one")
    add_neon_option(restore)
    export = commands.add_parser("export", help="write the nba tables' rows to a zip file")
    export.add_argument("file", nargs="?", default=FILE_NAME, help=f"default: {FILE_NAME}")
    add_neon_option(export)
    args = parser.parse_args(argv)

    with psycopg.connect(admin_url(args.neon)) as conn:
        if args.command == "export":
            path = Path(args.file)
            info = export_snapshot(conn, path)
            print(f"Wrote {path} ({path.stat().st_size / 1e6:.1f} MB): {_summary(info)}")
            return 0
        with tempfile.TemporaryDirectory() as folder:
            if args.file:
                path = Path(args.file)
            else:
                path = Path(folder) / FILE_NAME
                print(f"Downloading {LATEST_URL} ...")
                download(LATEST_URL, path)
            try:
                info = restore_snapshot(conn, path)
            except SnapshotError as error:
                print(f"Can't restore: {error}", file=sys.stderr)
                return 1
        print(f"Restored: {_summary(info)}")
    if info.latest_game_date:
        season = season_for_date(date.fromisoformat(info.latest_game_date))
        neon = " --neon" if args.neon else ""
        print(
            "Next, add the games since then (from a home connection): uv run --env-file .env "
            f"python -m nba_query_app.ingest.backfill --from {season}{neon}"
        )
    return 0


def _summary(info: SnapshotInfo) -> str:
    counts = ", ".join(f"{table} {n:,}" for table, n in info.rows.items())
    return f"games up to {info.latest_game_date}, at migration {info.migration}; {counts}"


if __name__ == "__main__":
    sys.exit(main())
