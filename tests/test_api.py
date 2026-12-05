"""The web API end to end: a fake AI, and real logins in the reader and API roles."""

import json
import uuid
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import date
from decimal import Decimal

import psycopg
import pytest
from conftest import NbaData
from fastapi.testclient import TestClient
from mangum import Mangum
from psycopg import sql
from psycopg.conninfo import make_conninfo
from test_ask import TOP_SCORER, FakeLlm, sql_reply

from nba_query_app.api.app import (
    AI_RETRY_SECONDS,
    BAD_REQUEST_TEXT,
    ERROR_TEXT,
    FAILED_TEXT,
    NOT_FOUND_TEXT,
    WEB_DIR,
    WRONG_METHOD_TEXT,
    ApiConfig,
    _json_value,
    add_webpage,
    create_app,
)
from nba_query_app.llm.client import LlmError, LlmUnavailableError

TODAY = date(2026, 11, 23)
MakeClient = Callable[..., TestClient]


@pytest.fixture
def logins(db: psycopg.Connection, test_db_url: str, nba_data: NbaData) -> Iterator[dict[str, str]]:
    """Connection URLs for new login users in nba_reader and nba_api, over a database
    holding one game, with Luka Doncic in it."""
    nba_data.player(1629029, "Luka Doncic")
    nba_data.player(2, "Someone Else")
    nba_data.game("g1", "2025-26", game_date="2026-01-26")
    nba_data.stats("g1", 1629029, 1, won=True, pts=73, fgm=25, ftm=12)
    nba_data.stats("g1", 2, 2, won=False, pts=20, fgm=8, ftm=4)
    db.execute("UPDATE nba.meta SET latest_game_date = '2026-01-26'")
    urls, users = {}, []
    for role in ("nba_reader", "nba_api"):
        user, password = f"test_{role}_{uuid.uuid4().hex[:8]}", uuid.uuid4().hex
        db.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} IN ROLE {}").format(
                sql.Identifier(user), sql.Literal(password), sql.Identifier(role)
            )
        )
        urls[role] = make_conninfo(test_db_url, user=user, password=password)
        users.append(user)
    yield urls
    db.execute(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = ANY(%s)", (users,)
    )
    for user in users:
        db.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(user)))


@pytest.fixture
def make_client(logins: dict[str, str]) -> Iterator[MakeClient]:
    """make_client(llm, per_hour=..., per_day=...) -> a TestClient for a new app."""
    clients: list[TestClient] = []

    def _make(
        llm: FakeLlm,
        per_hour: int = 10,
        per_day: int = 100,
        webpage: bool = False,
        behind_cloudfront: bool = False,
    ) -> TestClient:
        config = make_config(logins, llm, per_hour, per_day, behind_cloudfront)
        app = create_app(lambda: config)
        client = TestClient(add_webpage(app) if webpage else app)
        client.__enter__()  # runs the app's startup; __exit__ closes its connections
        clients.append(client)
        return client

    yield _make
    for client in clients:
        client.__exit__(None, None, None)


def make_config(
    logins: dict[str, str],
    llm: FakeLlm,
    per_hour: int = 10,
    per_day: int = 100,
    behind_cloudfront: bool = False,
) -> ApiConfig:
    return ApiConfig(
        reader_url=logins["nba_reader"],
        api_url=logins["nba_api"],
        llm=llm,
        visitor_hash_key="test-key",
        questions_per_visitor_per_hour=per_hour,
        ai_questions_per_day=per_day,
        behind_cloudfront=behind_cloudfront,
        today=lambda: TODAY,
    )


def ask(client: TestClient, question: str):
    return client.post("/api/ask", json={"question": question})


def test_answered_question(make_client: MakeClient) -> None:
    llm = FakeLlm(sql_reply(TOP_SCORER), "Luka Doncic scored 73 points.")

    response = ask(make_client(llm), "Who scored the most points in a game?")

    assert response.status_code == 200
    assert response.json() == {
        "status": "answered",
        "text": "Luka Doncic scored 73 points.",
        "sql": TOP_SCORER,
        "columns": ["full_name", "pts"],
        "rows": [["Luka Doncic", 73]],
        "truncated": False,
        "cached": False,
    }


def test_the_same_question_again_is_answered_from_the_cache(make_client: MakeClient) -> None:
    llm = FakeLlm(sql_reply(TOP_SCORER), "Luka Doncic scored 73 points.")
    client = make_client(llm)
    first = ask(client, "Who scored the most points in a game?").json()

    again = ask(client, "  who scored the most points in a game ").json()

    assert again == {**first, "cached": True}
    assert len(llm.calls) == 2  # only the first time


def test_refusal_is_saved_too(make_client: MakeClient) -> None:
    llm = FakeLlm(sql_reply("", answerable=False, reason="No salary data."))
    client = make_client(llm)

    first, again = ask(client, "Who earns most?"), ask(client, "Who earns most?")

    assert first.status_code == 200
    assert first.json()["status"] == "refused"
    assert first.json()["text"] == "No salary data."
    assert again.json()["cached"] is True
    assert len(llm.calls) == 1


def test_cache_is_not_used_after_the_data_changes(
    make_client: MakeClient, db: psycopg.Connection
) -> None:
    llm = FakeLlm(sql_reply(TOP_SCORER), "73.", sql_reply(TOP_SCORER), "Still 73.")
    client = make_client(llm)
    ask(client, "Top scorer?")
    db.execute("UPDATE nba.meta SET data_version = data_version + 1")

    response = ask(client, "Top scorer?").json()

    assert (response["text"], response["cached"]) == ("Still 73.", False)


def test_failed_query_is_explained_plainly_and_not_saved(make_client: MakeClient) -> None:
    bad = sql_reply("SELECT no_such_column FROM players")
    llm = FakeLlm(bad, bad, sql_reply(TOP_SCORER), "73.")
    client = make_client(llm)

    failed = ask(client, "Top scorer?")
    again = ask(client, "Top scorer?")

    assert failed.status_code == 200
    assert failed.json()["status"] == "failed"
    assert failed.json()["text"] == FAILED_TEXT["query"]  # not the database's error
    assert failed.json()["sql"] == "SELECT no_such_column FROM players"
    assert again.json()["status"] == "answered"


def test_ai_unavailable_is_503_with_retry_after(make_client: MakeClient) -> None:
    llm = FakeLlm(LlmUnavailableError("HTTP 503: overloaded"))

    response = ask(make_client(llm), "Top scorer?")

    assert response.status_code == 503
    assert response.json()["text"] == FAILED_TEXT["ai_unavailable"]
    assert response.headers["Retry-After"] == str(AI_RETRY_SECONDS)


def test_a_blocked_ai_reply_is_200_without_retry_after(make_client: MakeClient) -> None:
    # Trying again in a minute wouldn't help, so it's not "the AI is busy".
    llm = FakeLlm(LlmError("fake-model stopped early (SAFETY)"))

    response = ask(make_client(llm), "Top scorer?")

    assert response.status_code == 200
    assert response.json()["text"] == FAILED_TEXT["ai_reply"]
    assert "Retry-After" not in response.headers


@pytest.mark.parametrize("question", ["", "   ", "x" * 501])
def test_empty_or_long_question_is_422_and_uses_no_daily_allowance(
    make_client: MakeClient, question: str
) -> None:
    llm = FakeLlm(sql_reply(TOP_SCORER), "73.")
    client = make_client(llm, per_day=1)

    response = ask(client, question)

    assert response.status_code == 422
    assert response.json()["status"] == "failed"
    assert llm.calls == []
    assert ask(client, "Top scorer?").json()["status"] == "answered"


@pytest.mark.parametrize("body", [{}, {"question": 5}, {"q": "Top scorer?"}])
def test_body_in_the_wrong_shape_is_422(make_client: MakeClient, body: dict) -> None:
    response = make_client(FakeLlm()).post("/api/ask", json=body)

    assert response.status_code == 422
    assert response.json() == {"status": "failed", "text": BAD_REQUEST_TEXT}


def test_visitor_limit(make_client: MakeClient) -> None:
    llm = FakeLlm(sql_reply(TOP_SCORER), "73.")
    client = make_client(llm, per_hour=2)

    responses = [ask(client, "Top scorer?") for _ in range(3)]

    assert [r.status_code for r in responses] == [200, 200, 429]  # cached answers count too
    limited = responses[-1]
    assert limited.json()["status"] == "limited"
    assert 0 < int(limited.headers["Retry-After"]) <= 3600
    assert limited.json()["retry_after"] == int(limited.headers["Retry-After"])


def viewer(ip_and_port: str) -> dict[str, str]:
    return {"CloudFront-Viewer-Address": ip_and_port}


def test_behind_cloudfront_each_viewer_address_is_a_visitor(make_client: MakeClient) -> None:
    client = make_client(FakeLlm(sql_reply(TOP_SCORER), "73."), per_hour=1, behind_cloudfront=True)
    q = {"question": "Top scorer?"}

    first = client.post("/api/ask", json=q, headers=viewer("203.0.113.7:51000"))
    other = client.post("/api/ask", json=q, headers=viewer("198.51.100.2:443"))
    again = client.post("/api/ask", json=q, headers=viewer("203.0.113.7:62000"))  # new port

    assert [r.status_code for r in (first, other, again)] == [200, 200, 429]


def test_viewer_address_is_ignored_unless_behind_cloudfront(make_client: MakeClient) -> None:
    # Locally anyone could send the header, so it mustn't get round the limit.
    client = make_client(FakeLlm(sql_reply(TOP_SCORER), "73."), per_hour=1)
    q = {"question": "Top scorer?"}

    first = client.post("/api/ask", json=q, headers=viewer("203.0.113.7:51000"))
    forged = client.post("/api/ask", json=q, headers=viewer("198.51.100.2:443"))

    assert [first.status_code, forged.status_code] == [200, 429]


def test_behind_cloudfront_without_the_header_uses_the_connecting_address(
    make_client: MakeClient, caplog: pytest.LogCaptureFixture
) -> None:
    client = make_client(FakeLlm(sql_reply(TOP_SCORER), "73."), per_hour=1, behind_cloudfront=True)

    responses = [ask(client, "Top scorer?"), ask(client, "Top scorer?")]

    assert [r.status_code for r in responses] == [200, 429]
    assert "no usable cloudfront-viewer-address header" in caplog.text


def function_url_event(method: str, path: str, body: str = "", headers=None) -> dict:
    """A request as Lambda passes it on from a function URL (payload format 2.0)."""
    return {
        "version": "2.0",
        "routeKey": "$default",
        "rawPath": path,
        "rawQueryString": "",
        "headers": {"content-type": "application/json", "host": "example.lambda-url.aws"}
        | (headers or {}),
        "requestContext": {
            "http": {
                "method": method,
                "path": path,
                "protocol": "HTTP/1.1",
                "sourceIp": "130.176.0.1",  # CloudFront's address, not the visitor's
                "userAgent": "Amazon CloudFront",
            },
            "routeKey": "$default",
            "stage": "$default",
        },
        "body": body,
        "isBase64Encoded": False,
    }


def test_lambda_function_url_request_is_answered(logins: dict[str, str]) -> None:
    config = make_config(logins, FakeLlm(sql_reply(TOP_SCORER), "Luka Doncic scored 73 points."))
    handler = Mangum(create_app(lambda: config), lifespan="off")

    reply = handler(
        function_url_event(
            "POST",
            "/api/ask",
            json.dumps({"question": "Who scored the most points in a game?"}),
            viewer("203.0.113.7:51000"),
        ),
        None,
    )

    assert reply["statusCode"] == 200
    assert json.loads(reply["body"])["text"] == "Luka Doncic scored 73 points."
    assert handler(function_url_event("GET", "/nowhere"), None)["statusCode"] == 404


def test_daily_limit_stops_new_questions_but_not_saved_ones(make_client: MakeClient) -> None:
    llm = FakeLlm(sql_reply(TOP_SCORER), "73.")
    client = make_client(llm, per_day=1)
    ask(client, "Top scorer?")

    new = ask(client, "Who had the most assists?")
    saved = ask(client, "Top scorer?")

    assert new.status_code == 503
    assert new.json()["status"] == "limited"
    assert "Retry-After" in new.headers
    assert saved.status_code == 200
    assert saved.json()["cached"] is True


def test_connection_dropped_between_requests_is_reopened(
    make_client: MakeClient, db: psycopg.Connection, logins: dict[str, str]
) -> None:
    llm = FakeLlm(sql_reply(TOP_SCORER), "73.", sql_reply(TOP_SCORER), "73 again.")
    client = make_client(llm)
    ask(client, "Top scorer?")
    # What happens when Neon goes to sleep: the server closes every connection.
    db.execute(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        "WHERE usename LIKE 'test_nba_%%' AND pid <> pg_backend_pid()"
    )

    response = ask(client, "Who scored the most?")

    assert response.status_code == 200
    assert response.json()["text"] == "73 again."


def test_unexpected_error_is_500(logins: dict[str, str]) -> None:
    def broken_config() -> ApiConfig:
        raise RuntimeError("API_DATABASE_URL not set")

    with TestClient(create_app(broken_config)) as client:
        response = ask(client, "Top scorer?")

    assert response.status_code == 500
    assert response.json() == {"status": "failed", "text": ERROR_TEXT}


def test_unknown_address_is_404_in_the_same_shape(make_client: MakeClient) -> None:
    response = make_client(FakeLlm()).get("/")

    assert response.status_code == 404
    assert response.json() == {"status": "failed", "text": NOT_FOUND_TEXT}


def test_wrong_method_is_405_in_the_same_shape(make_client: MakeClient) -> None:
    response = make_client(FakeLlm()).get("/api/ask")

    assert response.status_code == 405
    assert response.json() == {"status": "failed", "text": WRONG_METHOD_TEXT}
    assert response.headers["Allow"] == "POST"


def test_info(make_client: MakeClient) -> None:
    response = make_client(FakeLlm()).get("/api/info")

    assert response.json() == {
        "latest_game_date": "2026-01-26",
        "today": "2026-11-23",
        "season": "2026-27",
    }


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("27"), 27),
        (Decimal("27.15"), 27.15),
        (date(2026, 1, 26), "2026-01-26"),
        ("18 years 11 mons 25 days", "18 years 11 mons 25 days"),
        (None, None),
        (True, True),
        (float("nan"), None),
        (float("-inf"), None),
        (Decimal("NaN"), None),
        (Decimal("Infinity"), None),
    ],
)
def test_json_value(value: object, expected: object) -> None:
    assert _json_value(value) == expected


def test_local_server_serves_the_webpage_next_to_the_api(make_client: MakeClient) -> None:
    client = make_client(FakeLlm(sql_reply(TOP_SCORER), "73."), webpage=True)

    page = client.get("/")
    script = client.get("/app.js")

    assert page.status_code == 200
    assert 'id="ask-form"' in page.text
    assert script.status_code == 200
    assert client.get("/api/info").json()["season"] == "2026-27"
    assert ask(client, "Top scorer?").json()["status"] == "answered"
    assert client.get("/nothing-here").status_code == 404


def test_webpage_inserts_text_never_html() -> None:
    """Questions, answers and rows go into the page as text, so none of it can run as
    code (cross-site scripting)."""
    script = (WEB_DIR / "app.js").read_text()

    for risky in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert risky not in script


def test_a_nan_in_the_rows_is_sent_and_saved_as_null(make_client: MakeClient) -> None:
    llm = FakeLlm(sql_reply("SELECT 'NaN'::float8 AS x"), "There's no number for that.")
    client = make_client(llm)

    response = ask(client, "Not a number?")
    again = ask(client, "Not a number?")

    assert response.status_code == 200
    assert response.json()["rows"] == [[None]]
    assert again.json()["cached"] is True


@pytest.mark.parametrize("login", ["api_url", "reader_url"])
def test_a_changed_password_is_picked_up_by_reading_the_settings_again(
    logins: dict[str, str], login: str
) -> None:
    # db.app_logins changed the password: the settings first read still have the old one.
    llm = FakeLlm(sql_reply(TOP_SCORER), "73.")
    current = make_config(logins, llm)
    stale = replace(current, **{login: make_conninfo(getattr(current, login), password="old")})
    configs = [stale, current]

    with TestClient(create_app(lambda: configs.pop(0))) as client:
        response = ask(client, "Top scorer?")

    assert response.status_code == 200
    assert response.json()["status"] == "answered"
    assert configs == []  # read twice


def test_still_unable_to_connect_after_reading_the_settings_again_is_500(
    logins: dict[str, str],
) -> None:
    config = make_config(logins, FakeLlm())
    stale = replace(config, api_url=make_conninfo(config.api_url, password="old"))

    with TestClient(create_app(lambda: stale)) as client:
        response = ask(client, "Top scorer?")

    assert response.status_code == 500
