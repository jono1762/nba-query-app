"""Terminal output for the command-line tools.

Python sends printed lines out one at a time only when it writes straight to a
terminal. Through a pipe or into a file (`backfill | tee backfill.log`), it saves
them up and writes them in 8 KB chunks, so a log can look frozen for many minutes
while the work goes on. Every command-line tool calls `line_buffered_stdout()`
first, so its progress lines appear as soon as they're printed, wherever they go.
"""

import sys


def line_buffered_stdout() -> None:
    """Send each printed line out straight away, even through a pipe or into a file."""
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:  # absent if something swapped stdout for a plain stream
        reconfigure(line_buffering=True)
