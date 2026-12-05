"""How many questions a visitor, and everyone together, may ask (docs/PLAN.md step 15).

Two limits, each a counter in app.rate_limits per bucket and time window:
- each visitor: a number of questions per hour, cached answers included, so one
  person can't keep the site to themselves;
- everyone: a number of questions per day that go to the AI (cache misses), so the
  free Gemini allowance is never used up. The day is Pacific time, because that's
  when Gemini's daily allowance starts again.

The windows are fixed (this hour, this day), not rolling: simple, and one counter
per window. Every request counts, even a refused one, so retrying straight away
doesn't help.

A visitor is their IP address (`visitor_id`), with two adjustments:
- IPv6 addresses count by their first half (the /64 block), since a home connection
  usually gets a whole block and could otherwise switch addresses at will;
- only a keyed hash (HMAC) is stored, never the address. The key is a setting kept
  outside the database (VISITOR_HASH_KEY), so the stored hashes can't be turned back
  into addresses by trying all 4 billion IPv4 ones, as a plain hash could.
On AWS every request reaches the API through CloudFront, so the connecting address
is CloudFront's own; the visitor's is in the CloudFront-Viewer-Address header
(`viewer_address`). Only CloudFront can reach the Lambda there (AWS refuses requests
CloudFront didn't sign), so the header can be trusted; locally, where anyone could
send it, it's ignored (see BEHIND_CLOUDFRONT in app.py).
`conn` is the API's login (role nba_api), in autocommit mode, so each count is
saved at once.
"""

import hashlib
import hmac
import ipaddress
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


# Added by CloudFront (through an origin request policy): the visitor's IP and port.
VIEWER_ADDRESS_HEADER = "cloudfront-viewer-address"


def viewer_address(header: str | None) -> str | None:
    """The visitor's IP from a CloudFront-Viewer-Address value, or None if it's
    missing or not an address. The value is the IP, a colon and the port
    ('198.51.100.10:46532'), so the port is whatever follows the last colon; an IPv6
    address may also come in brackets ('[2001:db8::1]:46532')."""
    if not header:
        return None
    host = header.strip().rpartition(":")[0].removeprefix("[").removesuffix("]")
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return None


def visitor_id(ip_address: str, key: str) -> str:
    """'visitor:<keyed hash>' of the address, or of its /64 block for IPv6. An IPv4
    address written as IPv6 (::ffff:203.0.113.7) counts as the IPv4 one. Text that
    isn't an address (a test client's "testclient") is hashed as it is."""
    try:
        address = ipaddress.ip_address(ip_address.strip())
    except ValueError:
        visitor = ip_address
    else:
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        if isinstance(address, ipaddress.IPv6Address):
            visitor = str(ipaddress.IPv6Network((address, 64), strict=False))
        else:
            visitor = str(address)
    digest = hmac.new(key.encode(), visitor.encode(), hashlib.sha256).hexdigest()
    return "visitor:" + digest[:32]


def count_visitor(
    conn: psycopg.Connection, visitor: str, per_hour: int, at: datetime | None = None
) -> Count:
    """Count one question from this visitor (a `visitor_id`) this hour."""
    return _count(conn, visitor, "hour", VISITOR_TIME_ZONE, per_hour, at)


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
