"""Snapshots: export a small database, restore it into another, and compare every row."""

import json
import uuid
import zipfile
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from conftest import NbaData
from psycopg import sql
from psycopg.conninfo import make_conninfo

from nba_query_app.db import snapshot
from nba_query_app.db.migrate import apply_migrations
from nba_query_app.db.snapshot import (
    LATEST_URL,
    MANIFEST,
    TABLES,
    SnapshotError,
    download,
    export_snapshot,
    restore_snapshot,
)


@pytest.fixture
def other_db(server_url: str) -> Iterator[psycopg.Connection]:
    """A second throwaway database (not migrated), as the admin user."""
    name = f"test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(server_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        with psycopg.connect(make_conninfo(server_url, dbname=name), autocommit=True) as conn:
            yield conn
    finally:
        with psycopg.connect(server_url, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def source(db: psycopg.Connection, nba_data: NbaData) -> psycopg.Connection:
    """Two games, details with awkward values (NULL, empty text, commas, quotes)."""
    nba_data.player(1, "Shaquille O'Neal")
    nba_data.player(2, "Gary Payton, Jr.")
    nba_data.game("g1", "2025-26", game_date="2026-01-26")
    nba_data.game("g2", "2025-26", game_date="2026-01-28", home=2, away=1)
    nba_data.stats("g1", 1, 1, won=True, pts=30, fgm=12, ftm=6)
    nba_data.stats("g1", 2, 2, won=False, pts=10, fgm=4, ftm=2, stl=None)
    nba_data.stats("g2", 1, 1, won=False, pts=25, fgm=10, ftm=5)
    nba_data.team_stats("g1", 1, pts=100, opponent_pts=90)
    nba_data.team_stats("g1", 2, pts=90, opponent_pts=100)
    db.execute(
        "INSERT INTO nba.player_details (player_id, position, college, country, birth_date, "
        "birth_date_checked) VALUES (1, 'C', 'Louisiana State', 'USA', '1972-03-06', true), "
        "(2, 'G', '', NULL, NULL, false)"
    )
    db.execute("UPDATE nba.meta SET data_version = 42, latest_game_date = '2026-01-28'")
    return db


def all_rows(conn: psycopg.Connection) -> dict[str, list[tuple]]:
    # Every table has at least 3 columns, and its key is among the first 3.
    return {
        table: conn.execute(
            sql.SQL("SELECT * FROM nba.{} ORDER BY 1, 2, 3").format(sql.Identifier(table))
        ).fetchall()
        for table in TABLES
    }


def test_restore_gives_back_every_row(
    source: psycopg.Connection, other_db: psycopg.Connection, tmp_path: Path
) -> None:
    path = tmp_path / "snapshot.zip"
    exported = export_snapshot(source, path)
    apply_migrations(other_db)

    restored = restore_snapshot(other_db, path)

    assert all_rows(other_db) == all_rows(source)
    assert restored == exported
    assert exported.rows == {
        "teams": 2,
        "players": 2,
        "games": 2,
        "player_details": 2,
        "player_game_stats": 3,
        "team_game_stats": 2,
    }
    meta = other_db.execute("SELECT data_version, latest_game_date::text FROM nba.meta").fetchone()
    assert meta == (42, "2026-01-28")
    details = other_db.execute(
        "SELECT college, country FROM nba.player_details WHERE player_id = 2"
    ).fetchone()
    assert details == ("", None)  # empty text and NULL stay different


def test_manifest_says_what_the_snapshot_holds(source: psycopg.Connection, tmp_path: Path) -> None:
    path = tmp_path / "snapshot.zip"
    export_snapshot(source, path)

    with zipfile.ZipFile(path) as zf:
        manifest = json.loads(zf.read(MANIFEST))
        assert sorted(zf.namelist()) == sorted([MANIFEST, *(f"{t}.csv" for t in TABLES)])
    latest = source.execute("SELECT max(version) FROM public.schema_migrations").fetchone()[0]
    assert manifest["migration"] == latest
    assert manifest["latest_game_date"] == "2026-01-28"
    assert manifest["tables"]["players"]["columns"] == ["player_id", "full_name", "name_as_of"]


def test_restore_refuses_a_database_that_already_has_data(
    source: psycopg.Connection, tmp_path: Path
) -> None:
    path = tmp_path / "snapshot.zip"
    export_snapshot(source, path)

    with pytest.raises(SnapshotError, match="already has rows"):
        restore_snapshot(source, path)


def test_restore_refuses_a_database_without_the_migrations(
    source: psycopg.Connection, other_db: psycopg.Connection, tmp_path: Path
) -> None:
    path = tmp_path / "snapshot.zip"
    export_snapshot(source, path)

    with pytest.raises(SnapshotError, match="run `python -m nba_query_app.db.migrate` first"):
        restore_snapshot(other_db, path)


def test_a_failed_restore_leaves_the_database_empty(
    source: psycopg.Connection, other_db: psycopg.Connection, tmp_path: Path
) -> None:
    good, bad = tmp_path / "good.zip", tmp_path / "bad.zip"
    export_snapshot(source, good)
    with zipfile.ZipFile(good) as zin, zipfile.ZipFile(bad, "w") as zout:
        for name in zin.namelist():
            data = zin.read(name)
            if name == MANIFEST:
                manifest = json.loads(data)
                manifest["tables"]["team_game_stats"]["rows"] = 99  # the last table
                data = json.dumps(manifest).encode()
            zout.writestr(name, data)
    apply_migrations(other_db)

    with pytest.raises(SnapshotError, match="team_game_stats: loaded 2 rows, expected 99"):
        restore_snapshot(other_db, bad)

    other_db.autocommit = True
    assert all(rows == [] for rows in all_rows(other_db).values())


def test_tables_are_every_nba_table_but_meta(nba_data: NbaData, db: psycopg.Connection) -> None:
    rows = db.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = 'nba' AND table_type = 'BASE TABLE'"
    ).fetchall()
    assert sorted(TABLES) == sorted(row[0] for row in rows if row[0] != "meta")


class FakeResponse:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self.body, self.status = body, status

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        pass

    def raise_for_status(self) -> None:
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")

    def iter_content(self, size: int):
        for i in range(0, len(self.body), size):
            yield self.body[i : i + size]


def test_download_saves_the_file(tmp_path: Path) -> None:
    calls = []

    def get(url, **kwargs):
        calls.append((url, kwargs))
        return FakeResponse(b"zip bytes")

    download("https://example.com/s.zip", tmp_path / "s.zip", get)

    assert (tmp_path / "s.zip").read_bytes() == b"zip bytes"
    assert calls[0][1]["stream"] is True and calls[0][1]["timeout"] > 0


def test_download_refuses_an_error_page(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="HTTP 404"):
        download("https://example.com/s.zip", tmp_path / "s", lambda u, **k: FakeResponse(b"", 404))


def test_restore_without_a_file_downloads_the_latest(
    source: psycopg.Connection,
    server_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    published = tmp_path / "published.zip"
    export_snapshot(source, published)
    downloads = []

    def fake_download(url: str, path: Path) -> None:
        downloads.append(url)
        path.write_bytes(published.read_bytes())

    monkeypatch.setattr(snapshot, "download", fake_download)
    name = f"test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(server_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    target = make_conninfo(server_url, dbname=name)
    try:
        with psycopg.connect(target, autocommit=True) as conn:
            apply_migrations(conn)
        monkeypatch.setenv("DATABASE_URL", target)

        assert snapshot.main(["restore"]) == 0

        assert downloads == [LATEST_URL]
        out = capsys.readouterr().out
        assert "Restored: games up to 2026-01-28" in out
        assert "ingest.backfill --from 2025-26" in out  # the snapshot's season, not today's
        with psycopg.connect(target) as conn:
            assert conn.execute("SELECT count(*) FROM nba.player_game_stats").fetchone()[0] == 3
    finally:
        with psycopg.connect(server_url, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
