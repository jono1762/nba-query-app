"""Which database a data command works on: the local one, or Neon with --neon.

The data commands (migrate, snapshot, backfill, player_details, quality) connect as
the database's admin login: DATABASE_URL locally, NEON_DATABASE_URL (Neon's owner
login, a direct connection, not the pooler) with --neon. So the hosted database is
set up and kept up to date with the same commands, without editing .env.
"""

import argparse
import os

LOCAL = "DATABASE_URL"
NEON = "NEON_DATABASE_URL"


def add_neon_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--neon",
        action="store_true",
        help=f"work on Neon ({NEON}) instead of the local database ({LOCAL})",
    )


def admin_url(neon: bool = False) -> str:
    """The admin connection string for the chosen database; exits with a message
    if its setting is missing."""
    name = NEON if neon else LOCAL
    url = os.environ.get(name)
    if not url:
        raise SystemExit(f"{name} isn't set: add it to .env (see .env.example)")
    return url
