"""Check that an answer's figures come from the query results.

The answer step is told to use only the result rows, but the model sometimes fills
in a figure from its own memory (asked for Magic Johnson's career steals, the rows
said 1,945 and the answer said 1,724, his official total). That breaks the app's
promise that answers come only from the data, so the code checks it: every number
in the answer must match a number in the rows, the question, the SQL or the first
call's note, allowing for rounding (33.48 written as 33.5) and percentages (0.397
written as 39.7%). Whole numbers up to 10 are always allowed ("the next two or
three players", "1 overtime game"), since they're rarely a figure from memory.
"""

import re
from collections.abc import Iterable

NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")
ROUNDING = 0.051  # 33.48 -> 33.5, 39.706 -> 39.7
ALWAYS_ALLOWED = 10


def numbers(text: str) -> list[float]:
    return [float(n.replace(",", "")) for n in NUMBER.findall(text) if n.strip(",")]


def unsupported_figures(answer: str, sources: Iterable[str]) -> list[str]:
    """The numbers in `answer` that match no number in `sources`, as written."""
    known = [n for source in sources for n in numbers(source)]
    missing = []
    for written in NUMBER.findall(answer):
        value = float(written.replace(",", ""))
        if value <= ALWAYS_ALLOWED and value.is_integer():
            continue
        if not any(
            abs(value - k) < ROUNDING or (0 < k < 1 and abs(value - k * 100) < ROUNDING)
            for k in known
        ):
            missing.append(written.rstrip(","))
    return missing
