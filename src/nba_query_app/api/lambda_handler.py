"""The web API on AWS Lambda: `handler` is the function Lambda calls for each request.

Mangum turns each request Lambda receives (from the function's own web address, its
"function URL", which CloudFront forwards /api/... to) into a normal web request
for the FastAPI app in app.py, and the app's reply back into what Lambda returns.
The webpage isn't served here: on AWS it comes from S3 through CloudFront.

Settings: the plain ones (BEHIND_CLOUDFRONT, the limits) are the function's
environment variables, set in the SAM template. The secret ones (the two database
URLs, VISITOR_HASH_KEY, GEMINI_API_KEY) are encrypted parameters in SSM Parameter
Store under SSM_PARAMETER_PREFIX (e.g. /nba-query-app/READER_DATABASE_URL), read
once, on the first request a new Lambda instance gets, and kept for the instance's
life. So no secret is ever in the template, the code or the function's settings.
"""

import os
from typing import Any

from mangum import Mangum

from nba_query_app.api.app import ApiConfig, create_app


def load_parameters(prefix: str, client: Any = None) -> None:
    """Put every SSM parameter directly under `prefix` into os.environ, named by what
    follows the prefix, decrypted. A variable that's already set is kept."""
    if client is None:
        import boto3  # part of Lambda's Python runtime, so not a project dependency

        client = boto3.client("ssm")
    path = prefix.rstrip("/")  # "/nba-query-app", with or without the final slash
    request: dict[str, Any] = {"Path": path, "WithDecryption": True}
    while True:
        page = client.get_parameters_by_path(**request)
        for parameter in page["Parameters"]:
            name = parameter["Name"].removeprefix(path + "/")
            os.environ.setdefault(name, parameter["Value"])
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


app = create_app(config_from_aws)
# The app has no startup work, and Lambda gives no reliable moment to clean up.
handler = Mangum(app, lifespan="off")
