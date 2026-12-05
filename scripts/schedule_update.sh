#!/usr/bin/env bash
# Create (or replace) the Windows scheduled task that runs scripts/daily_update.sh:
# - every day at 4 pm Windows time, after the last US games have finished (in Perth;
#   elsewhere, pick a time a few hours after the last game ends in New York); if the
#   PC is off or asleep then, it runs as soon as it's back;
# - and 5 minutes after you sign in to Windows (time for the network and Docker to
#   start), so the data catches up whenever the PC is on. Extra runs are harmless:
#   unchanged rows are skipped. A run already going stops another from starting.
# It runs as you, only while you're signed in (so its notifications can show), and
# in the background with no console window (conhost --headless). The time limit
# (3 hours) leaves room for the update's retry an hour after a temporary failure.
#
# Run it from WSL (Linux inside Windows), in the project folder:
#   scripts/schedule_update.sh            # create or replace the task
#   scripts/schedule_update.sh --remove   # delete it
# Check it in Windows' Task Scheduler app, under "Task Scheduler Library".
set -euo pipefail
cd "$(dirname "$0")/.."

task="NBA Query App daily update"
if [ "${1:-}" = "--remove" ]; then
  powershell.exe -NoProfile -NonInteractive -Command \
    "Unregister-ScheduledTask -TaskName '$task' -Confirm:\$false"
  echo "Removed the task \"$task\"."
  exit 0
fi

script="$(pwd)/scripts/daily_update.sh"
distro="${WSL_DISTRO_NAME:?run this inside WSL}"
case "$script$distro" in
  *[\'\"]*) echo "The project path can't contain quote marks." >&2; exit 1 ;;
esac

# The PowerShell commands go in encoded (UTF-16, base64), as -EncodedCommand expects:
# read from standard input instead, PowerShell silently skips multi-line commands.
commands=$(cat <<PS
\$ErrorActionPreference = 'Stop'
\$ProgressPreference = 'SilentlyContinue'  # else it prints progress bars as XML
\$action = New-ScheduledTaskAction -Execute 'conhost.exe' \`
  -Argument '--headless wsl.exe -d "$distro" -- bash -l "$script"'
\$daily = New-ScheduledTaskTrigger -Daily -At '16:00'
\$signIn = New-ScheduledTaskTrigger -AtLogOn -User "\$env:USERDOMAIN\\\$env:USERNAME"
\$signIn.Delay = 'PT5M'
\$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries \`
  -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 3) \`
  -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName '$task' -Action \$action -Trigger \$daily, \$signIn \`
  -Settings \$settings -Force \`
  -Description 'Downloads the current NBA season and updates the NBA Query App databases (scripts/daily_update.sh in WSL).' | Out-Null
if (-not (Get-ScheduledTask -TaskName '$task' -ErrorAction SilentlyContinue)) { exit 1 }
PS
)
powershell.exe -NoProfile -NonInteractive -EncodedCommand \
  "$(printf '%s' "$commands" | iconv -t UTF-16LE | base64 -w0)"
echo "Scheduled \"$task\": daily at 16:00 (or as soon as possible after a missed time), and 5 minutes after you sign in to Windows."
