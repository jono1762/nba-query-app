"""What a call would cost on Gemini's paid tier, for the usage log.

On the free tier the real cost is $0; this shows what the same usage would cost
with billing on, which is the number to watch before deciding to pay. Figures are
US dollars per million tokens, from third-party listings checked on 2026-11-28
(Google's own page, ai.google.dev/pricing, is the one to trust); output includes
thinking tokens. A model not listed gives no estimate rather than a wrong one.
"""

from nba_query_app.llm.client import Usage

# model: (input, output) in US dollars per million tokens
PRICES_PER_MILLION = {
    "gemini-3.1-flash-lite": (0.25, 1.50),
    "gemini-3.5-flash-lite": (0.30, 2.50),
}


def cost_usd(model: str, usage: Usage) -> float | None:
    prices = PRICES_PER_MILLION.get(model)
    if prices is None:
        return None
    per_input, per_output = prices
    output = usage.output_tokens + usage.thinking_tokens
    return (usage.input_tokens * per_input + output * per_output) / 1_000_000
