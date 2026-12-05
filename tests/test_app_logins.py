"""Setting up the app's database logins: created with the right groups, and their
connection strings saved (to a fake SSM here), never printed."""

import uuid
from collections.abc import Iterator

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from nba_query_app.db.app_logins import login_url, set_up_logins
from nba_query_app.db.migrate import apply_migrations


def test_login_url_swaps_the_user_and_password() -> None:
    owner = (
        "postgresql://neondb_owner:secret@ep-x.ap-southeast-2.aws.neon.tech/neondb?sslmode=require"
    )

    url = login_url(owner, "nba_app_reader", "p@ss/word")

    assert url == (
        "postgresql://nba_app_reader:p%40ss%2Fword@ep-x.ap-southeast-2.aws.neon.tech/neondb"
        "?sslmode=require"
    )


class FakeSsm:
    def __init__(self, existing: set[str] = frozenset()) -> None:
        self.values: dict[str, tuple[str, bool]] = {}
        self.existing = set(existing)

    def put(self, name: str, value: str, overwrite: bool) -> None:
        self.values[name] = (value, overwrite)

    def exists(self, name: str) -> bool:
        return name in self.existing or name in self.values


@pytest.fixture
def logins(db: psycopg.Connection) -> Iterator[tuple[tuple[str, str, str], ...]]:
    apply_migrations(db)
    suffix = uuid.uuid4().hex[:8]
    names = (
        (f"test_reader_{suffix}", "nba_reader", "READER_DATABASE_URL"),
        (f"test_api_{suffix}", "nba_api", "API_DATABASE_URL"),
    )
    yield names
    for user, _, _ in names:
        db.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = %s", (user,)
        )
        db.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(user)))


def as_url(conninfo: str) -> str:
    d = conninfo_to_dict(conninfo)
    return f"postgresql://{d['user']}:{d.get('password', '')}@{d['host']}:{d['port']}/{d['dbname']}"


def test_logins_are_created_in_their_groups_and_saved(
    db: psycopg.Connection, test_db_url: str, logins
) -> None:
    ssm = FakeSsm()

    written = set_up_logins(db, as_url(test_db_url), ssm.put, ssm.exists, "/test", logins)

    assert written == [
        "/test/READER_DATABASE_URL",
        "/test/API_DATABASE_URL",
        "/test/VISITOR_HASH_KEY",
    ]
    reader_url, overwrite = ssm.values["/test/READER_DATABASE_URL"]
    assert overwrite is True
    with psycopg.connect(reader_url) as reader:  # the saved URL really logs in
        assert reader.execute("SELECT count(*) FROM nba.players").fetchone() == (0,)
        assert reader.execute("SELECT pg_has_role('nba_reader', 'member')").fetchone() == (True,)
        assert reader.execute("SELECT pg_has_role('nba_api', 'member')").fetchone() == (False,)
    with psycopg.connect(ssm.values["/test/API_DATABASE_URL"][0]) as api:
        assert api.execute("SELECT pg_has_role('nba_api', 'member')").fetchone() == (True,)
    key, overwrite = ssm.values["/test/VISITOR_HASH_KEY"]
    assert len(key) == 64 and overwrite is False


def test_running_again_changes_the_passwords_but_keeps_the_hash_key(
    db: psycopg.Connection, test_db_url: str, logins
) -> None:
    ssm = FakeSsm()
    set_up_logins(db, as_url(test_db_url), ssm.put, ssm.exists, "/test", logins)
    first = dict(ssm.values)

    written = set_up_logins(db, as_url(test_db_url), ssm.put, ssm.exists, "/test", logins)

    assert "/test/VISITOR_HASH_KEY" not in written
    assert ssm.values["/test/VISITOR_HASH_KEY"] == first["/test/VISITOR_HASH_KEY"]
    old_reader = first["/test/READER_DATABASE_URL"][0]
    assert ssm.values["/test/READER_DATABASE_URL"][0] != old_reader
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(old_reader).close()  # the old password no longer works


def test_a_failed_save_leaves_that_password_unchanged(
    db: psycopg.Connection, test_db_url: str, logins
) -> None:
    # Saved to SSM before it's set on Neon, so the live site keeps working.
    ssm = FakeSsm()
    set_up_logins(db, as_url(test_db_url), ssm.put, ssm.exists, "/test", logins)
    old_api = ssm.values["/test/API_DATABASE_URL"][0]

    def put(name: str, value: str, overwrite: bool) -> None:
        if name.endswith("API_DATABASE_URL"):
            raise SystemExit("Couldn't save it")
        ssm.put(name, value, overwrite)

    with pytest.raises(SystemExit):
        set_up_logins(db, as_url(test_db_url), put, ssm.exists, "/test", logins)

    psycopg.connect(old_api).close()  # still logs in
