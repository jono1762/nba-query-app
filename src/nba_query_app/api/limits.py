"""How many questions a visitor, and everyone together, may ask (docs/PLAN.md step 15).

Two limits, each a counter in app.rate_limits per bucket and time window:
- each visitor: a number of questions per hour, cached answers included, so one
  person can't keep the site to themselves;
- everyone: a number of questions per day that go to the AI (cache misses), so the
  free Gemini allowance is never used up. The day is Pacific time, because that's
  when Gemini's daily allowance starts again.

The windows are fixed (this hour, this day), not rolling: simple, and one counter
per window. Every request counts, even a refused one, so retrying straight away
doesn't help. Visitors are stored as a hash of their IP address, not the address.
`conn` is the API's login (role nba_api), in autocommit mode, so each count is
saved at once.
"""

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime

import psycopg

VISITOR_TIME_ZONE = "UTC"  # an hour is an hour anywhere
AI_TIME_ZONE = "America/Los_Angeles"  # when Gemini's daily allowance resets
AI_BUCKET = "ai"
# Counters older than this are deleted, since no window is longer than a day.
KEEP_COUNTS_FOR = "2 days"


@dataclass(frozen=True)
class Count:
    requests: int  # in this window, including this one
    allowed: bool  # requests <= the limit
    retry_after: int  # seconds until the window ends and the count starts again


def visitor_bucket(ip_address: str) -> str:
    return "visitor:" + hashlib.sha256(ip_address.encode()).hexdigest()[:16]


def count_visitor(
    conn: psycopg.Connection, ip_address: str, per_hour: int, at: datetime | None = None
) -> Count:
    """Count one question from this visitor this hour."""
    return _count(conn, visitor_bucket(ip_address), "hour", VISITOR_TIME_ZONE, per_hour, at)


def count_ai_question(conn: psycopg.Connection, per_day: int, at: datetime | None = None) -> Count:
    """Count one question going to the AI today (Pacific time), and delete old counters."""
    count = _count(conn, AI_BUCKET, "day", AI_TIME_ZONE, per_day, at)
    conn.execute(
        "DELETE FROM app.rate_limits WHERE window_start < %s - %s::interval",
        (at or datetime.now(UTC), KEEP_COUNTS_FOR),
    )
    return count


def _count(
    conn: psycopg.Connection,
    bucket: str,
    unit: str,
    time_zone: str,
    limit: int,
    at: datetime | None,
) -> Count:
    # The window starts at the top of the hour, or midnight, in time_zone; it ends
    # one unit later in that zone (so a day is 23 or 25 hours when the clocks change).
    requests, seconds_left = conn.execute(
        """
        INSERT INTO app.rate_limits AS r (bucket, window_start, requests)
        VALUES (%(bucket)s, date_trunc(%(unit)s, %(at)s, %(tz)s), 1)
        ON CONFLICT (bucket, window_start) DO UPDATE SET requests = r.requests + 1
        RETURNING requests, ceil(extract(epoch FROM
            ((window_start AT TIME ZONE %(tz)s) + ('1 ' || %(unit)s)::interval)
                AT TIME ZONE %(tz)s - %(at)s))::int
        """,
        {"bucket": bucket, "unit": unit, "tz": time_zone, "at": at or datetime.now(UTC)},
    ).fetchone()
    return Count(requests, requests <= limit, max(seconds_left, 1))
