"""Run the webpage and the web API locally, at http://127.0.0.1:8000:

    uv run --env-file .env python -m nba_query_app.api

Needs READER_DATABASE_URL, API_DATABASE_URL, VISITOR_HASH_KEY and GEMINI_API_KEY
(see README). Each question that isn't already saved uses the free AI allowance,
like the CLI. Logs, including one usage line per question, go to the terminal.
"""

import logging

import uvicorn

from nba_query_app.api.app import add_webpage, app

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    uvicorn.run(add_webpage(app), host="127.0.0.1", port=8000)
