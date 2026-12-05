"""The web API on AWS Lambda: `handler` is the function Lambda calls for each request.

Mangum turns each request Lambda receives (from the function's own web address, its
"function URL", which CloudFront forwards /api/... to) into a normal web request
for the FastAPI app in app.py, and the app's reply back into what Lambda returns.
The webpage isn't served here: on AWS it comes from S3 through CloudFront.

Settings: the plain ones (BEHIND_CLOUDFRONT, the limits) are the function's
environment variables, set in the SAM template. The secret ones (the two database
URLs, VISITOR_HASH_KEY, GEMINI_API_KEY) are encrypted parameters in SSM Parameter
Store under SSM_PARAMETER_PREFIX (e.g. /nba-query-app/READER_DATABASE_URL), read
on the first request a new Lambda instance gets, and kept for the instance's life,
except that they're read again if a database connection can't be opened (a password
changed by db.app_logins; see app.py). So no secret is ever in the template, the
code or the function's settings.

Logs: the app's log lines (the "nba_query_app.api" and "nba_query_app.usage"
loggers) go to CloudWatch, in the log group the SAM template sets up.
"""

import logging
import os
from typing import Any

from mangum import Mangum

from nba_query_app.api.app import ApiConfig, create_app

# The settings load_parameters put in the environment. A later load (after the app
# couldn't connect, e.g. because db.app_logins changed a password) replaces these,
# but never a variable set some other way (the function's own settings).
_from_ssm: set[str] = set()


def load_parameters(prefix: str, client: Any = None) -> None:
    """Put every SSM parameter directly under `prefix` into os.environ, named by what
    follows the prefix, decrypted. A variable that was already set, other than by an
    earlier load, is kept."""
    if client is None:
        import boto3  # part of Lambda's Python runtime, so not a project dependency

        client = boto3.client("ssm")
    path = prefix.rstrip("/")  # "/nba-query-app", with or without the final slash
    request: dict[str, Any] = {"Path": path, "WithDecryption": True}
    while True:
        page = client.get_parameters_by_path(**request)
        for parameter in page["Parameters"]:
            name = parameter["Name"].removeprefix(path + "/")
            if name in os.environ and name not in _from_ssm:
                continue
            os.environ[name] = parameter["Value"]
            _from_ssm.add(name)
        if not page.get("NextToken"):
            return
        request["NextToken"] = page["NextToken"]


def config_from_aws() -> ApiConfig:
    """The settings: the secret ones from SSM (if SSM_PARAMETER_PREFIX is set), then
    everything from the environment, as when running locally."""
    prefix = os.environ.get("SSM_PARAMETER_PREFIX")
    if prefix:
        load_parameters(prefix)
    return ApiConfig.from_env()


# Lambda sends whatever reaches Python's root logger to CloudWatch, but Python lets
# only warnings and errors through by default: let the app's own lines through too
# (one JSON line per request, and one per question with its tokens and cost).
logging.getLogger("nba_query_app").setLevel(logging.INFO)

app = create_app(config_from_aws)
# The app has no startup work, and Lambda gives no reliable moment to clean up.
handler = Mangum(app, lifespan="off")
