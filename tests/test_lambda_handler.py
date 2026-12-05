"""The Lambda entry point's settings: secrets from SSM Parameter Store (a fake here)."""

import os

import pytest

from nba_query_app.api import lambda_handler
from nba_query_app.api.lambda_handler import config_from_aws, load_parameters

SETTINGS = (
    "READER_DATABASE_URL",
    "API_DATABASE_URL",
    "VISITOR_HASH_KEY",
    "GEMINI_API_KEY",
    "BEHIND_CLOUDFRONT",
)


class FakeSsm:
    """get_parameters_by_path, a page at a time, recording each request."""

    def __init__(self, *pages: dict[str, str]) -> None:
        self.pages = pages
        self.requests: list[dict] = []

    def get_parameters_by_path(self, **request) -> dict:
        self.requests.append(request)
        i = int(request.get("NextToken", 0))
        page = {"Parameters": [{"Name": n, "Value": v} for n, v in self.pages[i].items()]}
        if i + 1 < len(self.pages):
            page["NextToken"] = str(i + 1)
        return page


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in SETTINGS:
        # setenv first, so whatever a test sets is undone afterwards (delenv alone
        # records nothing for a variable that wasn't set)
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setattr(lambda_handler, "_from_ssm", set())


def test_parameters_become_settings_named_after_the_prefix(monkeypatch) -> None:
    ssm = FakeSsm(
        {"/nba-query-app/READER_DATABASE_URL": "postgresql://reader"},
        {"/nba-query-app/VISITOR_HASH_KEY": "secret"},
    )

    load_parameters("/nba-query-app/", ssm)

    assert os.environ["READER_DATABASE_URL"] == "postgresql://reader"
    assert os.environ["VISITOR_HASH_KEY"] == "secret"  # from the second page
    assert ssm.requests[0] == {"Path": "/nba-query-app", "WithDecryption": True}
    assert ssm.requests[1]["NextToken"] == "1"


def test_a_setting_already_in_the_environment_is_kept(monkeypatch) -> None:
    monkeypatch.setenv("VISITOR_HASH_KEY", "from-the-environment")

    load_parameters("/nba-query-app", FakeSsm({"/nba-query-app/VISITOR_HASH_KEY": "from-ssm"}))

    assert os.environ["VISITOR_HASH_KEY"] == "from-the-environment"


def test_loading_again_picks_up_a_changed_parameter(monkeypatch) -> None:
    # e.g. db.app_logins gave the login a new password
    load_parameters("/nba-query-app", FakeSsm({"/nba-query-app/API_DATABASE_URL": "old"}))
    load_parameters("/nba-query-app", FakeSsm({"/nba-query-app/API_DATABASE_URL": "new"}))

    assert os.environ["API_DATABASE_URL"] == "new"


def test_config_reads_ssm_then_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("SSM_PARAMETER_PREFIX", "/nba-query-app")
    monkeypatch.setenv("BEHIND_CLOUDFRONT", "true")
    ssm = FakeSsm(
        {
            "/nba-query-app/READER_DATABASE_URL": "postgresql://reader",
            "/nba-query-app/API_DATABASE_URL": "postgresql://api",
            "/nba-query-app/VISITOR_HASH_KEY": "secret",
            "/nba-query-app/GEMINI_API_KEY": "key",
        }
    )
    real_load = lambda_handler.load_parameters
    monkeypatch.setattr(lambda_handler, "load_parameters", lambda prefix: real_load(prefix, ssm))

    config = config_from_aws()

    assert (config.reader_url, config.api_url) == ("postgresql://reader", "postgresql://api")
    assert config.visitor_hash_key == "secret"
    assert config.behind_cloudfront is True


def test_handler_is_ready_to_import_without_settings() -> None:
    # Lambda imports the module before any request; settings are read on the first.
    assert callable(lambda_handler.handler)


def test_the_apps_info_lines_reach_the_lambda_log() -> None:
    import logging

    assert logging.getLogger("nba_query_app.usage").isEnabledFor(logging.INFO)
    assert logging.getLogger("nba_query_app.api").isEnabledFor(logging.INFO)
