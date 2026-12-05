"""Publishing the data snapshot as a GitHub release, with a fake gh command."""

import json
import zipfile
from pathlib import Path

import psycopg
import pytest
from conftest import NbaData

from nba_query_app.db.publish import PublishError, publish_snapshot
from nba_query_app.db.snapshot import FILE_NAME, MANIFEST


class FakeGh:
    """Records each gh call; `release list` returns the given tags. A created or
    uploaded zip is copied so the test can open it after its folder is deleted."""

    def __init__(self, tmp_path: Path, tags: list[str]) -> None:
        self.tmp_path = tmp_path
        self.tags = tags
        self.calls: list[tuple[str, ...]] = []
        self.uploaded: Path | None = None

    def __call__(self, *args: str) -> str:
        self.calls.append(args)
        if args[:2] == ("release", "list"):
            return json.dumps([{"tagName": tag} for tag in self.tags])
        if args[:2] in (("release", "create"), ("release", "upload")):
            self.uploaded = self.tmp_path / "uploaded.zip"
            self.uploaded.write_bytes(Path(args[3]).read_bytes())
            assert Path(args[3]).name == FILE_NAME  # the name restore downloads
        return ""

    def commands(self) -> list[tuple[str, ...]]:
        return [call[:3] for call in self.calls]


@pytest.fixture
def source(db: psycopg.Connection, nba_data: NbaData) -> psycopg.Connection:
    nba_data.player(1, "Luka Doncic")
    nba_data.game("g1", "2025-26", game_date="2026-01-26")
    nba_data.stats("g1", 1, 1, won=True, pts=73, fgm=25, ftm=12)
    db.execute("UPDATE nba.meta SET latest_game_date = '2026-01-26'")
    return db


def test_a_new_date_gets_a_new_release_and_the_old_ones_go(
    source: psycopg.Connection, tmp_path: Path
) -> None:
    gh = FakeGh(tmp_path, ["data-2026-01-20", "v1.0", "data-2026-01-25"])

    published = publish_snapshot(source, gh=gh, log=lambda line: None)

    assert published.tag == "data-2026-01-26"
    assert published.deleted == ["data-2026-01-20", "data-2026-01-25"]  # not "v1.0"
    assert gh.commands() == [
        ("release", "list", "--json"),
        ("release", "create", "data-2026-01-26"),  # before anything is deleted
        ("release", "delete", "data-2026-01-20"),
        ("release", "delete", "data-2026-01-25"),
    ]
    create = gh.calls[1]
    assert create[create.index("--title") + 1] == "NBA data up to 2026-01-26"
    assert "--latest" in create
    assert "1 player rows" in create[create.index("--notes") + 1]
    assert all("--cleanup-tag" in call for call in gh.calls[2:])
    with zipfile.ZipFile(gh.uploaded) as zf:
        assert json.loads(zf.read(MANIFEST))["latest_game_date"] == "2026-01-26"


def test_the_same_date_replaces_the_zip(source: psycopg.Connection, tmp_path: Path) -> None:
    gh = FakeGh(tmp_path, ["data-2026-01-26"])

    published = publish_snapshot(source, gh=gh, log=lambda line: None)

    assert (published.replaced, published.deleted) == (True, [])
    assert gh.commands() == [
        ("release", "list", "--json"),
        ("release", "upload", "data-2026-01-26"),
        ("release", "edit", "data-2026-01-26"),
    ]
    assert "--clobber" in gh.calls[1]


def test_no_games_publishes_nothing(nba_data: NbaData, tmp_path: Path) -> None:
    gh = FakeGh(tmp_path, [])

    with pytest.raises(PublishError, match="no games"):
        publish_snapshot(nba_data.conn, gh=gh, log=lambda line: None)

    assert gh.calls == []
