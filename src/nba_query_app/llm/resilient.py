"""Retries and a backup model, within a time budget.

Gemini's free tier often answers "high demand" (503) or doesn't reply in time, on
any model, and an overload is usually per model (see spikes/FINDINGS.md). So
`FallbackLlm` tries the main model, then the backup, then (after a short pause)
each again, until one replies or the time budget runs out:
- overloaded, timed out or unreachable (LlmUnavailableError): try the next one;
- free allowance used up (LlmQuotaError): skip that model from then on (each model
  has its own allowance);
- anything else (e.g. a blocked reply) is raised straight away.
Each try gets at most ATTEMPT_SECONDS, and none starts with less than
MIN_ATTEMPT_SECONDS of the caller's `timeout` left, so the web version can still
answer before API Gateway cuts the request off at 29 s.
"""

import math
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any

from nba_query_app.llm.client import (
    LlmClient,
    LlmError,
    LlmQuotaError,
    LlmReply,
    LlmUnavailableError,
)

ATTEMPT_SECONDS = 8.0  # the Lite models usually reply in 2-5 s
MIN_ATTEMPT_SECONDS = 2.0
PAUSE_SECONDS = 1.0  # before going round the models a second time
ROUNDS = 2


class FallbackLlm:
    def __init__(
        self,
        clients: Sequence[LlmClient],
        *,
        rounds: int = ROUNDS,
        attempt_seconds: float = ATTEMPT_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not clients:
            raise ValueError("At least one model is needed")
        self._clients = list(clients)
        self._rounds = rounds
        self._attempt_seconds = attempt_seconds
        self._sleep = sleep
        self._clock = clock

    def generate(
        self,
        *,
        system: str,
        prompt: str,
        json_schema: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> LlmReply:
        started = self._clock()
        budget = math.inf if timeout is None else timeout
        out_of_quota: set[int] = set()
        errors: list[LlmError] = []
        attempts = 0

        def time_left() -> float:
            return budget - (self._clock() - started)

        for round_number in range(self._rounds):
            if round_number and len(out_of_quota) < len(self._clients):
                if time_left() < PAUSE_SECONDS + MIN_ATTEMPT_SECONDS:
                    break
                self._sleep(PAUSE_SECONDS)
            for index, client in enumerate(self._clients):
                if index in out_of_quota:
                    continue
                if time_left() < MIN_ATTEMPT_SECONDS:
                    break
                attempts += 1
                try:
                    reply = client.generate(
                        system=system,
                        prompt=prompt,
                        json_schema=json_schema,
                        timeout=min(self._attempt_seconds, time_left()),
                    )
                except LlmQuotaError as error:
                    out_of_quota.add(index)
                    errors.append(error)
                except LlmUnavailableError as error:
                    errors.append(error)
                else:
                    return replace(reply, attempts=attempts)

        last = f": {errors[-1]}" if errors else ""
        if len(out_of_quota) == len(self._clients):
            raise LlmQuotaError(f"Every model's free allowance is used up{last}")
        raise LlmUnavailableError(f"No model replied after {attempts} tries{last}")
