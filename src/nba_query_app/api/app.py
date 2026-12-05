"""The web API (docs/PLAN.md step 15), built with FastAPI.

    POST /api/ask   {"question": "..."}  ->  the answer, the rows and the SQL
    GET  /api/info                       ->  the newest game in the data, today, the season

A question goes through, in order:
1. the visitor's limit (questions per hour, limits.py), else 429;
2. the saved answers (cache.py): a hit is returned at once, with no AI calls;
3. the daily limit on questions that go to the AI (limits.py), else 503;
4. the Answerer (query/ask.py), whose answer or refusal is then saved.

Every reply is JSON with a "status" ("answered", "refused", "failed" or "limited")
and a "text" fit to show the visitor. Answers and refusals are 200; a question
that's empty or too long, or a body that isn't {"question": "..."}, is 422; the AI
being unavailable is 503 (with Retry-After), as is the daily limit; an address
that doesn't exist is 404 (405 for the wrong method, e.g. GET /api/ask); an
unexpected error is 500. A failure's technical detail goes to the log, not to the visitor.

Two database logins: the read-only one (READER_DATABASE_URL) that AI-written SQL runs
as, and the API's own (API_DATABASE_URL, role nba_api) for limits and saved answers,
so the AI's queries never run as a user that can write anything. Both connections
are kept between requests (on AWS Lambda, between invocations of a warm instance)
and reopened if the database dropped them (Neon closes them when it goes to sleep).
If one can't be opened, the settings are read again (on AWS, from SSM) and it's
tried once more, so a password changed by db.app_logins is picked up.
Requests are handled one at a time per process, since a connection can't be shared
by two at once; on Lambda each instance takes one request at a time anyway.

The visitor (for their hourly limit) is the connecting IP address, or on AWS, where
every request comes through CloudFront (BEHIND_CLOUDFRONT), the address CloudFront
reports in its CloudFront-Viewer-Address header (limits.viewer_address).
lambda_handler.py runs this app on AWS Lambda.
"""

import json
import logging
import math
import os
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.exceptions import HTTPException

from nba_query_app.api.cache import data_version, question_key, save_response, saved_response
from nba_query_app.api.limits import (
    VIEWER_ADDRESS_HEADER,
    count_ai_question,
    count_visitor,
    viewer_address,
    visitor_id,
)
from nba_query_app.llm.client import LlmClient
from nba_query_app.llm.gemini import gemini_from_env
from nba_query_app.query.ask import (
    MAX_QUESTION_LENGTH,
    UNGROUNDED_ANSWER,
    Answer,
    Answerer,
    TwoStepAnswerer,
)
from nba_query_app.seasons import nba_today, season_for_date

api_log = logging.getLogger("nba_query_app.api")

# Defaults for the limits, which can be changed by setting these variables. Gemini's
# free Flash-Lite allowance is about 500 calls a day per model (spikes/FINDINGS.md),
# and a question takes about 2, so 150 a day leaves room for retries and the CLI.
QUESTIONS_PER_VISITOR_PER_HOUR = 10
AI_QUESTIONS_PER_DAY = 150
# How long to tell the visitor to wait when the AI is unavailable.
AI_RETRY_SECONDS = 60
CONNECT_TIMEOUT_SECONDS = 10
# The webpage (index.html, style.css, app.js, favicon.svg), at the top of the repository.
WEB_DIR = Path(__file__).resolve().parents[3] / "web"

FAILED_TEXT = {
    "ai_unavailable": (
        "The AI is busy or has used up its free allowance for now. Please try again in a minute."
    ),
    "ai_reply": "Sorry, something went wrong answering that. Please try again or rephrase it.",
    "query": "Sorry, that question couldn't be answered. Try rephrasing it.",
}
ERROR_TEXT = "Something went wrong on our side. Please try again in a minute."
BAD_REQUEST_TEXT = 'Send JSON like {"question": "Who scored the most points in 2025-26?"}.'
NOT_FOUND_TEXT = "There's nothing here. Questions are POST /api/ask; data dates are GET /api/info."
WRONG_METHOD_TEXT = "That address doesn't take this kind of request. Questions are POST /api/ask."


@dataclass(frozen=True)
class ApiConfig:
    reader_url: str  # read-only login (role nba_reader) that AI-written SQL runs as
    api_url: str  # the API's own login (role nba_api): limits and saved answers
    llm: LlmClient
    visitor_hash_key: str  # secret key for hashing visitors' IP addresses (limits.py)
    questions_per_visitor_per_hour: int = QUESTIONS_PER_VISITOR_PER_HOUR
    ai_questions_per_day: int = AI_QUESTIONS_PER_DAY
    # True on AWS: the visitor's IP comes from CloudFront's CloudFront-Viewer-Address
    # header. Off locally, where anyone could send that header.
    behind_cloudfront: bool = False
    today: Callable[[], date] = nba_today

    @classmethod
    def from_env(cls) -> "ApiConfig":
        required = ("READER_DATABASE_URL", "API_DATABASE_URL", "VISITOR_HASH_KEY")
        missing = [v for v in required if not os.environ.get(v)]
        if missing:
            raise RuntimeError(f"{', '.join(missing)} not set (run with --env-file .env)")
        return cls(
            reader_url=os.environ["READER_DATABASE_URL"],
            api_url=os.environ["API_DATABASE_URL"],
            llm=gemini_from_env(),
            visitor_hash_key=os.environ["VISITOR_HASH_KEY"],
            questions_per_visitor_per_hour=int(
                os.environ.get("QUESTIONS_PER_VISITOR_PER_HOUR", QUESTIONS_PER_VISITOR_PER_HOUR)
            ),
            ai_questions_per_day=int(os.environ.get("AI_QUESTIONS_PER_DAY", AI_QUESTIONS_PER_DAY)),
            behind_cloudfront=os.environ.get("BEHIND_CLOUDFRONT", "").lower() in ("1", "true"),
        )


class AskRequest(BaseModel):
    question: str


class _Connection:
    """One autocommit connection, kept between requests and reopened when it's gone."""

    def __init__(self, url: str) -> None:
        self._url = url
        self._conn: psycopg.Connection | None = None

    def get(self) -> tuple[psycopg.Connection, bool]:
        """(the connection, whether it was just opened)."""
        if self._conn is not None and not self._conn.closed:
            try:
                self._conn.execute("SELECT 1")
                return self._conn, False
            except psycopg.OperationalError:  # dropped, e.g. the database went to sleep
                self._conn.close()
        self._conn = psycopg.connect(
            self._url, autocommit=True, connect_timeout=CONNECT_TIMEOUT_SECONDS
        )
        return self._conn, True

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


class _State:
    """The settings, connections and answerer, created on the first request (so
    importing the app needs no settings) and reused after."""

    def __init__(self, config: Callable[[], ApiConfig]) -> None:
        self.lock = threading.Lock()
        self._make_config = config
        self._config: ApiConfig | None = None
        self._api: _Connection | None = None
        self._reader: _Connection | None = None
        self._answerer: Answerer | None = None

    def config(self) -> ApiConfig:
        if self._config is None:
            self._config = self._make_config()
            self._api = _Connection(self._config.api_url)
            self._reader = _Connection(self._config.reader_url)
        return self._config

    def api(self) -> psycopg.Connection:
        return self._connect(lambda: self._api)[0]

    def answerer(self) -> Answerer:
        conn, reopened = self._connect(lambda: self._reader)
        if reopened or self._answerer is None:
            # The answerer keeps its instructions, read from the database, between
            # questions; a new connection gets a new answerer.
            config = self.config()
            self._answerer = TwoStepAnswerer(config.llm, conn, today=config.today)
        return self._answerer

    def _connect(
        self, which: Callable[[], "_Connection | None"]
    ) -> tuple[psycopg.Connection, bool]:
        """`which()`'s connection. If it can't be opened, the settings are read again
        and it's tried once more: the login's password may have been changed
        (db.app_logins saves the new one to SSM, which config_from_aws reads)."""
        self.config()
        try:
            return which().get()
        except psycopg.OperationalError:
            api_log.warning("couldn't connect to the database; reading the settings again")
            self.reset()
            self._config = None
            self.config()
            return which().get()

    def reset(self) -> None:
        """Drop both connections, after an unexpected error, so the next request starts clean."""
        for conn in (self._api, self._reader):
            if conn is not None:
                conn.close()
        self._answerer = None


def create_app(config: Callable[[], ApiConfig] = ApiConfig.from_env) -> FastAPI:
    """`config` is called on the first request; tests pass one with a fake AI."""
    state = _State(config)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        yield
        state.reset()  # close the connections when the server stops

    app = FastAPI(title="NBA Query App", docs_url=None, redoc_url=None, lifespan=lifespan)

    @app.post("/api/ask")
    def ask(body: AskRequest, request: Request) -> JSONResponse:
        started = time.perf_counter()

        def reply(status_code: int, content: dict[str, Any], **log: Any) -> JSONResponse:
            """The response, logged as one JSON line on the "nba_query_app.api" logger."""
            api_log.info(
                json.dumps(
                    {
                        "question": body.question[:200],
                        "status": content["status"],
                        "http_status": status_code,
                        "cached": content.get("cached", False),
                        **log,
                        "seconds": round(time.perf_counter() - started, 2),
                    }
                )
            )
            headers = {}
            if "retry_after" in content:
                headers["Retry-After"] = str(content["retry_after"])
            return JSONResponse(content, status_code=status_code, headers=headers)

        with state.lock:
            try:
                api = state.api()  # first: opening it may read the settings again
                config = state.config()
                visitor = count_visitor(
                    api,
                    visitor_id(_visitor_ip(request, config), config.visitor_hash_key),
                    config.questions_per_visitor_per_hour,
                )
                if not visitor.allowed:
                    return reply(
                        429,
                        _limited(
                            f"That's {config.questions_per_visitor_per_hour} questions this "
                            "hour, the most allowed. Please try again later.",
                            visitor.retry_after,
                        ),
                    )

                problem = _question_problem(body.question)
                if problem:
                    return reply(422, {"status": "failed", "text": problem})

                key = question_key(body.question)
                version = data_version(api)
                today = config.today()
                saved = saved_response(api, key, version, today)
                if saved is not None:
                    return reply(200, {**saved, "cached": True})

                daily = count_ai_question(api, config.ai_questions_per_day)
                if not daily.allowed:
                    return reply(
                        503,
                        _limited(
                            "The site has answered as many new questions today as its free AI "
                            "allowance allows. Please try again tomorrow.",
                            daily.retry_after,
                        ),
                    )

                answer = state.answerer().ask(body.question, budget_from=started)
                response = answer_response(answer)
                if answer.status != "failed" and answer.text != UNGROUNDED_ANSWER:
                    # state.api() again: opening the reader may have read the
                    # settings again, which reopens both connections.
                    save_response(state.api(), key, version, today, response)
            except Exception:
                api_log.exception("unexpected error answering %r", body.question[:200])
                state.reset()
                return reply(500, {"status": "failed", "text": ERROR_TEXT})

        if answer.failure == "ai_unavailable":
            response["retry_after"] = AI_RETRY_SECONDS
        status_code = {"question": 422, "ai_unavailable": 503}.get(answer.failure, 200)
        detail = {"failure": answer.failure, "detail": answer.text} if answer.failure else {}
        return reply(status_code, {**response, "cached": False}, **detail)

    @app.get("/api/info")
    def info() -> JSONResponse:
        with state.lock:
            try:
                today = state.config().today()
                latest = state.api().execute("SELECT latest_game_date FROM nba.meta").fetchone()[0]
            except Exception:
                api_log.exception("unexpected error in /api/info")
                state.reset()
                return JSONResponse({"status": "failed", "text": ERROR_TEXT}, status_code=500)
        return JSONResponse(
            {
                "latest_game_date": latest.isoformat() if latest else None,
                "today": today.isoformat(),
                "season": season_for_date(today),
            }
        )

    @app.exception_handler(RequestValidationError)
    def bad_request(request: Request, error: RequestValidationError) -> JSONResponse:
        return JSONResponse({"status": "failed", "text": BAD_REQUEST_TEXT}, status_code=422)

    @app.exception_handler(HTTPException)
    def http_error(request: Request, error: HTTPException) -> JSONResponse:
        # FastAPI's own replies (unknown address, wrong method) in the same shape as ours.
        text = {404: NOT_FOUND_TEXT, 405: WRONG_METHOD_TEXT}.get(error.status_code, ERROR_TEXT)
        return JSONResponse(
            {"status": "failed", "text": text},
            status_code=error.status_code,
            headers=getattr(error, "headers", None),
        )

    return app


def add_webpage(app: FastAPI, directory: Path = WEB_DIR) -> FastAPI:
    """Serve the webpage from `directory` at /, next to the API, for running locally.
    On AWS the page comes from S3 through CloudFront instead, so the Lambda app
    doesn't include it."""
    app.mount("/", StaticFiles(directory=directory, html=True), name="webpage")
    return app


def answer_response(answer: Answer) -> dict[str, Any]:
    """What the visitor gets for an Answer (and what's saved for the next asker)."""
    return {
        "status": answer.status,
        "text": FAILED_TEXT.get(answer.failure, answer.text) if answer.failure else answer.text,
        "sql": answer.sql,
        "columns": answer.columns,
        "rows": [[_json_value(v) for v in row] for row in answer.rows],
        "truncated": answer.truncated,
    }


def _visitor_ip(request: Request, config: ApiConfig) -> str:
    """The visitor's IP: CloudFront's report of it on AWS, else the connecting address.
    Behind CloudFront without a usable header (a misconfiguration), every visitor
    would look like CloudFront and share one limit, so that's logged."""
    if config.behind_cloudfront:
        ip = viewer_address(request.headers.get(VIEWER_ADDRESS_HEADER))
        if ip is not None:
            return ip
        api_log.warning("no usable %s header; using the connecting address", VIEWER_ADDRESS_HEADER)
    return request.client.host if request.client else "unknown"


def _question_problem(question: str) -> str | None:
    """Why the question can't be asked at all (checked before it counts against the
    daily limit), or None. The Answerer checks the same again."""
    question = " ".join(question.split())
    if not question:
        return "Please ask a question."
    if len(question) > MAX_QUESTION_LENGTH:
        return f"Please keep questions under {MAX_QUESTION_LENGTH} characters."
    return None


def _limited(text: str, retry_after: int) -> dict[str, Any]:
    return {"status": "limited", "text": text, "retry_after": retry_after}


def _json_value(value: Any) -> Any:
    """A database value as JSON: numerics as numbers, dates as 'YYYY-MM-DD'. NaN and
    infinity (possible in AI-written SQL, e.g. 'NaN'::float) become null, since JSON
    has no way to write them (and the reply, or saving it, would fail)."""
    if isinstance(value, float | Decimal) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, date | datetime):
        return value.isoformat()
    return str(value)


app = create_app()
