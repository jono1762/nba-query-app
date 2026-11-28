"""Retries and the backup model (llm/resilient.py), with fake models and a fake clock."""

import pytest

from nba_query_app.llm.client import (
    LlmError,
    LlmQuotaError,
    LlmReply,
    LlmUnavailableError,
    Usage,
)
from nba_query_app.llm.resilient import (
    MIN_ATTEMPT_SECONDS,
    PAUSE_SECONDS,
    FallbackLlm,
)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeModel:
    """Each call takes `seconds` on the fake clock, then gives the next outcome."""

    def __init__(self, name: str, clock: Clock, *outcomes: str | Exception, seconds=1.0):
        self.name, self.clock, self.outcomes, self.seconds = name, clock, list(outcomes), seconds
        self.timeouts: list[float | None] = []

    def generate(self, *, system, prompt, json_schema=None, timeout=None) -> LlmReply:
        self.timeouts.append(timeout)
        self.clock.now += self.seconds
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return LlmReply(outcome, self.name, Usage(10, 1, 0), self.seconds)


def ask(llm: FallbackLlm, timeout: float | None = None) -> LlmReply:
    return llm.generate(system="s", prompt="p", timeout=timeout)


def busy() -> LlmUnavailableError:
    return LlmUnavailableError("503 high demand")


def test_first_model_replies() -> None:
    clock = Clock()
    main = FakeModel("main", clock, "hi")

    reply = ask(FallbackLlm([main], clock=clock, sleep=clock.sleep))

    assert (reply.text, reply.model, reply.attempts) == ("hi", "main", 1)


def test_overloaded_main_model_falls_back_to_the_backup() -> None:
    clock = Clock()
    main, backup = FakeModel("main", clock, busy()), FakeModel("backup", clock, "hi")

    reply = ask(FallbackLlm([main, backup], clock=clock, sleep=clock.sleep))

    assert (reply.model, reply.attempts) == ("backup", 2)


def test_second_round_after_a_pause() -> None:
    clock = Clock()
    main = FakeModel("main", clock, busy(), "hi")
    backup = FakeModel("backup", clock, busy())

    reply = ask(FallbackLlm([main, backup], clock=clock, sleep=clock.sleep))

    assert (reply.model, reply.attempts) == ("main", 3)
    assert clock.now == 3 * 1.0 + PAUSE_SECONDS


def test_a_model_out_of_quota_is_skipped() -> None:
    clock = Clock()
    main = FakeModel("main", clock, LlmQuotaError("429"))
    backup = FakeModel("backup", clock, busy(), "hi")

    reply = ask(FallbackLlm([main, backup], clock=clock, sleep=clock.sleep))

    assert (reply.model, reply.attempts) == ("backup", 3)
    assert len(main.timeouts) == 1  # not tried again


def test_every_model_out_of_quota() -> None:
    clock = Clock()
    models = [FakeModel(n, clock, LlmQuotaError("429")) for n in ("main", "backup")]

    with pytest.raises(LlmQuotaError, match="allowance"):
        ask(FallbackLlm(models, clock=clock, sleep=clock.sleep))


def test_nobody_replies() -> None:
    clock = Clock()
    models = [FakeModel(n, clock, busy(), busy()) for n in ("main", "backup")]

    with pytest.raises(LlmUnavailableError, match="after 4 tries"):
        ask(FallbackLlm(models, clock=clock, sleep=clock.sleep))


def test_other_errors_are_not_retried() -> None:
    clock = Clock()
    main, backup = FakeModel("main", clock, LlmError("blocked")), FakeModel("backup", clock, "hi")

    with pytest.raises(LlmError, match="blocked"):
        ask(FallbackLlm([main, backup], clock=clock, sleep=clock.sleep))
    assert backup.timeouts == []


def test_tries_stay_within_the_time_budget() -> None:
    clock = Clock()
    main = FakeModel("main", clock, busy(), busy(), seconds=5.0)
    backup = FakeModel("backup", clock, busy(), busy(), seconds=5.0)
    llm = FallbackLlm([main, backup], attempt_seconds=8.0, clock=clock, sleep=clock.sleep)

    with pytest.raises(LlmUnavailableError):
        ask(llm, timeout=12.0)

    # main gets 8 s (capped), backup the 7 s left; after 10 s, 2 s isn't enough for
    # a pause plus a try, so there's no second round.
    assert (main.timeouts, backup.timeouts) == ([8.0], [7.0])
    assert clock.now <= 12.0


def test_no_try_starts_with_too_little_time() -> None:
    clock = Clock()
    main = FakeModel("main", clock, "hi")

    with pytest.raises(LlmUnavailableError, match="after 0 tries"):
        ask(FallbackLlm([main], clock=clock, sleep=clock.sleep), timeout=MIN_ATTEMPT_SECONDS / 2)
