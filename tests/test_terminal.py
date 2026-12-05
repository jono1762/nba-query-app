import ast
import io
import sys
from pathlib import Path

from nba_query_app.terminal import line_buffered_stdout

SRC = Path(__file__).resolve().parent.parent / "src" / "nba_query_app"


def test_printed_lines_go_out_straight_away_through_a_pipe(monkeypatch):
    # A TextIOWrapper over a non-terminal is block-buffered, like stdout piped to tee.
    written = io.BytesIO()
    piped = io.TextIOWrapper(written, encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", piped)
    print("before")
    assert written.getvalue() == b""  # still held back

    line_buffered_stdout()
    print("after")
    assert written.getvalue() == b"before\nafter\n"


def test_a_stdout_without_reconfigure_is_left_alone(monkeypatch):
    monkeypatch.setattr(sys, "stdout", object())
    line_buffered_stdout()  # no error


def test_every_command_line_tool_calls_it_first():
    """Each module with a main() makes its output line-buffered before doing anything."""
    missing = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text())
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name == "main":
                first = node.body[0]
                calls_it = (
                    isinstance(first, ast.Expr)
                    and isinstance(first.value, ast.Call)
                    and getattr(first.value.func, "id", None) == "line_buffered_stdout"
                )
                if not calls_it:
                    missing.append(str(path.relative_to(SRC)))
    assert missing == []
