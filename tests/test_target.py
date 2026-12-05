"""--neon: the data commands connect to Neon's admin login instead of the local one."""

import pytest

from nba_query_app import quality
from nba_query_app.db import migrate, snapshot
from nba_query_app.db.target import admin_url
from nba_query_app.ingest import backfill, player_details


def test_admin_url_is_local_unless_neon(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://local")
    monkeypatch.setenv("NEON_DATABASE_URL", "postgresql://neon")

    assert admin_url() == "postgresql://local"
    assert admin_url(neon=True) == "postgresql://neon"


def test_a_missing_setting_says_which(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NEON_DATABASE_URL", raising=False)

    with pytest.raises(SystemExit, match="NEON_DATABASE_URL isn't set"):
        admin_url(neon=True)


@pytest.mark.parametrize(
    "run",
    [
        lambda: migrate.main(["--neon"]),
        lambda: snapshot.main(["restore", "x.zip", "--neon"]),
        lambda: snapshot.main(["export", "--neon"]),
        lambda: backfill.main(["--from", "2026-27", "--neon"]),
        lambda: player_details.main(["--neon"]),
        lambda: quality.main(["--neon"]),
    ],
)
def test_every_data_command_takes_neon(run, monkeypatch: pytest.MonkeyPatch) -> None:
    # With Neon's setting missing, each command stops before touching any database.
    monkeypatch.setenv("DATABASE_URL", "postgresql://never-used")
    monkeypatch.delenv("NEON_DATABASE_URL", raising=False)

    with pytest.raises(SystemExit, match="NEON_DATABASE_URL isn't set"):
        run()
