"""Cost estimates for the usage log."""

import pytest

from nba_query_app.llm.client import Usage
from nba_query_app.llm.prices import cost_usd


def test_cost_counts_thinking_as_output() -> None:
    # 5,500 in at $0.25/M + (200 out + 100 thinking) at $1.50/M
    assert cost_usd("gemini-3.1-flash-lite", Usage(5500, 200, 100)) == pytest.approx(0.001825)


def test_unknown_model_gives_no_estimate() -> None:
    assert cost_usd("some-new-model", Usage(1, 1, 0)) is None
