"""Create the web app's database logins on Neon and store them in SSM Parameter Store.

    uv run --env-file .env python -m nba_query_app.db.app_logins

On Neon (NEON_DATABASE_URL, the owner login), it creates or updates two logins,
each with a new random password:
- nba_app_reader, in the nba_reader group: the read-only login AI-written SQL runs as;
- nba_app_api, in the nba_api group: the web API's limits and saved answers.
Then it saves each login's connection string to SSM Parameter Store, encrypted
(SecureString), as READER_DATABASE_URL and API_DATABASE_URL under SSM_PREFIX, where
the Lambda reads them (api/lambda_handler.py). It also creates VISITOR_HASH_KEY
there, a random key for hashing visitors' IP addresses, unless it already exists.
The passwords go only to Neon and to SSM: nothing prints them, and the file that
hands each one to the `aws` command is private and deleted at once. Running it again
changes both passwords and updates SSM to match. Each is saved to SSM before it's
set on Neon, so a failed save (an expired `aws login`) changes nothing. The live API
keeps working through a change: its open connections stay logged in, and when it
can't open a new one it reads the settings from SSM again (api/app.py).

GEMINI_API_KEY is added to SSM by hand (Systems Manager > Parameter Store), so the
key never passes through here. Uses the `aws` command with your current login
(`aws login`) and its default region.
"""

import argparse
import json
import secrets
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

import psycopg
from psycopg import sql

from nba_query_app.db.target import admin_url
from nba_query_app.terminal import line_buffered_stdout

SSM_PREFIX = "/nba-query-app"
# (login, the group it joins, the setting its connection string is saved as)
LOGINS = (
    ("nba_app_reader", "nba_reader", "READER_DATABASE_URL"),
    ("nba_app_api", "nba_api", "API_DATABASE_URL"),
)
VISITOR_HASH_KEY = "VISITOR_HASH_KEY"

# put(name, value, overwrite) saves an encrypted parameter; exists(name) checks one.
Put = Callable[[str, str, bool], None]
Exists = Callable[[str], bool]


def login_url(owner_url: str, user: str, password: str) -> str:
    """The owner's connection string with another user and password."""
    parts = urlsplit(owner_url)
    host = parts.netloc.rpartition("@")[2]
    netloc = f"{quote(user, safe='')}:{quote(password, safe='')}@{host}"
    return urlunsplit(parts._replace(netloc=netloc))


def set_up_logins(
    conn: psycopg.Connection,
    owner_url: str,
    put: Put,
    exists: Exists,
    prefix: str = SSM_PREFIX,
    logins: tuple[tuple[str, str, str], ...] = LOGINS,
) -> list[str]:
    """Create or update the logins, save their URLs (and a new VISITOR_HASH_KEY if
    there's none); returns the parameter names written. (Tests pass other login
    names, since logins belong to the whole server, not one database.)"""
    written = []
    for user, group, setting in logins:
        password = secrets.token_urlsafe(32)
        role_exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (user,)).fetchone()
        # Saved first: saving is what's likely to fail (an expired `aws login`), and
        # then nothing has changed and the site keeps working.
        put(f"{prefix}/{setting}", login_url(owner_url, user, password), True)
        try:
            verb = "ALTER" if role_exists else "CREATE"
            conn.execute(
                sql.SQL(verb + " ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(user), sql.Literal(password)
                )
            )
        except psycopg.Error as error:
            raise SystemExit(
                f"Saved {prefix}/{setting} but couldn't set {user}'s password on Neon "
                f"({error}). Run this again: until then the site can't open new "
                "connections as that login."
            ) from error
        conn.execute(sql.SQL("GRANT {} TO {}").format(sql.Identifier(group), sql.Identifier(user)))
        written.append(f"{prefix}/{setting}")
    key_name = f"{prefix}/{VISITOR_HASH_KEY}"
    if not exists(key_name):
        put(key_name, secrets.token_hex(32), False)
        written.append(key_name)
    return written


def ssm_put(name: str, value: str, overwrite: bool) -> None:
    """Save an encrypted parameter with the aws command. The value goes in through a
    temporary file only this user can read, deleted straight after, so it never
    appears in a command line other programs could see."""
    request = {"Name": name, "Value": value, "Type": "SecureString", "Overwrite": overwrite}
    with tempfile.TemporaryDirectory() as folder:  # created readable by this user only
        path = Path(folder) / "request.json"
        path.write_text(json.dumps(request))
        done = subprocess.run(
            ["aws", "ssm", "put-parameter", "--cli-input-json", f"file://{path}"],
            capture_output=True,
            text=True,
        )
    if done.returncode:
        # aws's own message (e.g. an expired login); it never contains the value.
        message = done.stderr.strip().splitlines()[-1] if done.stderr.strip() else "no details"
        raise SystemExit(
            f"Couldn't save {name} to SSM ({message}), so it wasn't changed. "
            "Run this again (after `aws login` if that has expired)."
        )


def ssm_exists(name: str) -> bool:
    found = subprocess.run(
        ["aws", "ssm", "get-parameters", "--names", name, "--query", "length(Parameters)"],
        check=True,
        capture_output=True,
        text=True,
    )
    return found.stdout.strip() == "1"


def main(argv: list[str] | None = None) -> None:
    line_buffered_stdout()
    parser = argparse.ArgumentParser(
        description="Create the web app's Neon logins and store them in SSM Parameter Store."
    )
    parser.parse_args(argv)
    owner_url = admin_url(neon=True)
    with psycopg.connect(owner_url, autocommit=True) as conn:
        written = set_up_logins(conn, owner_url, ssm_put, ssm_exists)
    for name in written:
        print(f"Saved {name} (encrypted)")
    print(
        f"Still to add by hand: {SSM_PREFIX}/GEMINI_API_KEY "
        "(Systems Manager > Parameter Store, type SecureString)"
    )


if __name__ == "__main__":
    main()
