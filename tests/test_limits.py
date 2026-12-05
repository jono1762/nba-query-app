"""Per-visitor and daily question limits, counted in app.rate_limits as the API's role."""

from collections.abc import Callable
from datetime import UTC, datetime

import psycopg
import pytest

from nba_query_app.api.limits import (
    count_ai_question,
    count_visitor,
    viewer_address,
    visitor_id,
)

ConnectAs = Callable[[str], psycopg.Connection]
KEY = "test-key"
VISITOR = visitor_id("203.0.113.7", KEY)


@pytest.fixture
def api(connect_as: ConnectAs) -> psycopg.Connection:
    return connect_as("nba_api")


def test_visitor_is_allowed_up_to_the_limit_then_refused(api: psycopg.Connection) -> None:
    at = datetime(2026, 12, 5, 10, 59, 30, tzinfo=UTC)

    counts = [count_visitor(api, VISITOR, per_hour=2, at=at) for _ in range(3)]

    assert [c.requests for c in counts] == [1, 2, 3]
    assert [c.allowed for c in counts] == [True, True, False]
    assert counts[-1].retry_after == 30  # the hour ends at 11:00


def test_visitors_are_counted_separately(api: psycopg.Connection) -> None:
    at = datetime(2026, 12, 5, 10, tzinfo=UTC)
    count_visitor(api, VISITOR, per_hour=1, at=at)

    assert count_visitor(api, visitor_id("198.51.100.2", KEY), per_hour=1, at=at).allowed


def test_a_new_hour_starts_a_new_count(api: psycopg.Connection) -> None:
    count_visitor(api, VISITOR, per_hour=1, at=datetime(2026, 12, 5, 10, 59, tzinfo=UTC))

    later = count_visitor(api, VISITOR, per_hour=1, at=datetime(2026, 12, 5, 11, tzinfo=UTC))

    assert later.requests == 1
    assert later.allowed


def test_visitor_id_is_a_keyed_hash_of_the_address() -> None:
    assert VISITOR.startswith("visitor:")
    assert "203.0.113.7" not in VISITOR
    assert visitor_id("203.0.113.7", "another-key") != VISITOR  # depends on the secret key
    assert visitor_id("203.0.113.8", KEY) != VISITOR


def test_ipv6_visitors_count_by_their_64_block() -> None:
    home = visitor_id("2001:db8:1234:5678::1", KEY)

    assert visitor_id("2001:db8:1234:5678:abcd:ef01:2345:6789", KEY) == home
    assert visitor_id("2001:DB8:1234:5678:0:0:0:2", KEY) == home  # however it's written
    assert visitor_id("2001:db8:1234:5679::1", KEY) != home  # the next block


def test_ipv4_written_as_ipv6_is_the_ipv4_visitor() -> None:
    assert visitor_id("::ffff:203.0.113.7", KEY) == VISITOR


def test_text_that_isnt_an_address_is_still_a_visitor() -> None:
    assert visitor_id("testclient", KEY) == visitor_id("testclient", KEY) != VISITOR


def test_ai_day_is_pacific_time(api: psycopg.Connection) -> None:
    # 07:59 UTC on 5 Dec is 23:59 on 4 Dec in Los Angeles (UTC-8): the day ends in a minute.
    before = count_ai_question(api, per_day=1, at=datetime(2026, 12, 5, 7, 59, tzinfo=UTC))
    after = count_ai_question(api, per_day=1, at=datetime(2026, 12, 5, 8, 0, tzinfo=UTC))

    assert before.retry_after == 60
    assert (before.requests, after.requests) == (1, 1)
    assert after.retry_after == 24 * 3600


def test_ai_day_is_25_hours_when_the_clocks_go_back(api: psycopg.Connection) -> None:
    # US daylight saving ends on Sunday 1 Nov 2026: midnight PDT is 07:00 UTC.
    count = count_ai_question(api, per_day=1, at=datetime(2026, 11, 1, 7, 0, tzinfo=UTC))

    assert count.retry_after == 25 * 3600


def test_old_counts_are_deleted(api: psycopg.Connection) -> None:
    count_visitor(api, VISITOR, per_hour=1, at=datetime(2026, 12, 1, tzinfo=UTC))

    count_ai_question(api, per_day=1, at=datetime(2026, 12, 5, tzinfo=UTC))

    assert api.execute("SELECT bucket FROM app.rate_limits").fetchall() == [("ai",)]


@pytest.mark.parametrize(
    ("header", "ip"),
    [
        ("198.51.100.10:46532", "198.51.100.10"),  # AWS's example
        (" 198.51.100.10:46532 ", "198.51.100.10"),
        ("2001:db8:1234:5678::1:46532", "2001:db8:1234:5678::1"),  # port after the last colon
        ("[2001:db8::1]:443", "2001:db8::1"),
        ("2001:0DB8:0000:0000:0000:0000:0000:0001:443", "2001:db8::1"),
    ],
)
def test_viewer_address_is_the_ip_without_the_port(header: str, ip: str) -> None:
    assert viewer_address(header) == ip


@pytest.mark.parametrize("header", [None, "", "not an address", "198.51.100:80", ":443"])
def test_viewer_address_that_isnt_an_address_is_none(header: str | None) -> None:
    assert viewer_address(header) is None
