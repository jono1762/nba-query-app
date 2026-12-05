"""Windows notifications, sent from WSL (Linux inside Windows) through powershell.exe.

The daily update uses one to say something needs a person: it failed, or the
data-quality report found something new. The notification also stays in Windows'
notification centre until dismissed. Nothing is installed: PowerShell's built-in
access to Windows' notification system is used, and the notification appears as
coming from "Windows PowerShell".

    uv run python -m nba_query_app.notify                    # send a test notification
    PYTHONPATH=src python3 -m nba_query_app.notify TITLE MESSAGE

It uses only Python's standard library, so scripts/daily_update.sh can send one with
the system's python3 even when the project's own environment is what's broken.
"""

import base64
import shutil
import subprocess
import sys
from collections.abc import Callable
from typing import Any

from nba_query_app.terminal import line_buffered_stdout

# On the PATH in a normal WSL shell; its standard place otherwise (a short PATH).
POWERSHELL = "powershell.exe"
POWERSHELL_PATH = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
# Windows only shows notifications from a registered app; PowerShell is one.
APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
MAX_MESSAGE = 400  # characters; a notification shows only a few lines anyway

# PowerShell treats the curly quotes as quote marks too, so all are doubled to escape.
_QUOTES = "'‘’‚‛"


def _quoted(text: str) -> str:
    """A PowerShell single-quoted string: nothing inside it is run or expanded."""
    for quote in _QUOTES:
        text = text.replace(quote, quote * 2)
    return f"'{text}'"


def notification_script(title: str, message: str) -> str:
    """The PowerShell commands that show one notification."""
    if len(message) > MAX_MESSAGE:
        message = message[: MAX_MESSAGE - 1] + "…"
    return f"""
$ErrorActionPreference = 'Stop'
$manager = 'Windows.UI.Notifications.ToastNotificationManager'
[type]"$manager, Windows.UI.Notifications, ContentType = WindowsRuntime" | Out-Null
$template = [Windows.UI.Notifications.ToastTemplateType]::ToastText02
$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent($template)
$texts = $xml.GetElementsByTagName('text')
$texts.Item(0).AppendChild($xml.CreateTextNode({_quoted(title)})) | Out-Null
$texts.Item(1).AppendChild($xml.CreateTextNode({_quoted(message)})) | Out-Null
$notification = [Windows.UI.Notifications.ToastNotification]::new($xml)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier({_quoted(APP_ID)}).Show($notification)
"""


def windows_notification(
    title: str, message: str, *, run: Callable[..., Any] = subprocess.run
) -> bool:
    """Show a Windows notification; returns False (and changes nothing) if it can't,
    e.g. not on WSL. The script goes in encoded (-EncodedCommand), so no text in it
    passes through a shell."""
    encoded = base64.b64encode(notification_script(title, message).encode("utf-16-le"))
    try:
        run(
            [
                shutil.which(POWERSHELL) or POWERSHELL_PATH,
                "-NoProfile",
                "-NonInteractive",
                "-EncodedCommand",
                encoded.decode(),
            ],
            check=True,
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def main(argv: list[str] | None = None) -> None:
    line_buffered_stdout()
    args = sys.argv[1:] if argv is None else argv
    title, message = args if len(args) == 2 else (
        "NBA Query App: test", "Notifications from the daily update will look like this."
    )  # fmt: skip
    sent = windows_notification(title, message)
    print("Sent a notification." if sent else "Couldn't send a notification.")
    raise SystemExit(0 if sent else 1)


if __name__ == "__main__":
    main()
