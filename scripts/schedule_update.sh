#!/usr/bin/env bash
# Create (or replace) the Windows scheduled task that runs scripts/daily_update.sh:
# - every day at 4 pm Perth time, converted to this PC's local time with Windows' own
#   time-zone data. Perth has no daylight saving, so that's always 08:00 UTC: 3 am in
#   New York in the US winter, 4 am in the summer, a couple of hours after the latest
#   games (West Coast) end, around 1 am there. If the PC is off or asleep then, it runs
#   as soon as it's back. Task Scheduler keeps a fixed local time, so on a PC whose
#   zone has daylight saving the run moves by an hour when the clocks change; running
#   this script again re-syncs it. `--at HH:MM` sets a local time yourself instead;
# - and 5 minutes after you sign in to Windows (time for the network and Docker to
#   start), so the data catches up whenever the PC is on. Extra runs are harmless:
#   unchanged rows are skipped. A run already going stops another from starting.
# It runs as you, only while you're signed in (so its notifications can show), and
# in the background with no console window (conhost --headless). The time limit
# (3 hours) leaves room for the update's retry an hour after a temporary failure.
#
# Run it from WSL (Linux inside Windows), in the project folder:
#   scripts/schedule_update.sh              # create or replace the task
#   scripts/schedule_update.sh --at 17:30   # the same, at a local time you choose
#   scripts/schedule_update.sh --remove     # delete it
# Check it in Windows' Task Scheduler app, under "Task Scheduler Library".
set -euo pipefail
cd "$(dirname "$0")/.."

task="NBA Query App daily update"
# A couple of hours after the last US games end, all year. Keep in step with
# DAILY_TIME in ingest/update.py, which skips runs until this time comes round again.
perth_time="16:00"
at=""
case "${1:-}" in
  --at)
    at="${2:-}"
    [[ "$at" =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]] || { echo "--at needs a time like 17:30" >&2; exit 2; }
    ;;
  --remove | "") ;;
  *) echo "Usage: scripts/schedule_update.sh [--at HH:MM | --remove]" >&2; exit 2 ;;
esac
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
if ('$at') {
  \$time = [DateTime]::Today.Add([TimeSpan]::Parse('$at'))
} else {
  # Today's $perth_time in Perth, as this PC's local time.
  \$perth = [TimeZoneInfo]::FindSystemTimeZoneById('W. Australia Standard Time')
  \$nowPerth = [TimeZoneInfo]::ConvertTimeFromUtc([DateTime]::UtcNow, \$perth)
  \$perthTime = \$nowPerth.Date.Add([TimeSpan]::Parse('$perth_time'))
  \$time = [TimeZoneInfo]::ConvertTime(\$perthTime, \$perth, [TimeZoneInfo]::Local)
}
\$daily = New-ScheduledTaskTrigger -Daily -At \$time
\$signIn = New-ScheduledTaskTrigger -AtLogOn -User "\$env:USERDOMAIN\\\$env:USERNAME"
\$signIn.Delay = 'PT5M'
\$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries \`
  -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 3) \`
  -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName '$task' -Action \$action -Trigger \$daily, \$signIn \`
  -Settings \$settings -Force \`
  -Description 'Downloads the current NBA season and updates the NBA Query App databases (scripts/daily_update.sh in WSL).' | Out-Null
if (-not (Get-ScheduledTask -TaskName '$task' -ErrorAction SilentlyContinue)) { exit 1 }
\$time.ToString('HH:mm')
PS
)
local_time=$(powershell.exe -NoProfile -NonInteractive -EncodedCommand \
  "$(printf '%s' "$commands" | iconv -t UTF-16LE | base64 -w0)" | tr -d '\r')
if [ -n "$at" ]; then
  when="$local_time (your choice)"
else
  when="$local_time here ($perth_time in Perth)"
fi
echo "Scheduled \"$task\": daily at $when, or as soon as possible after a missed time,"
echo "and 5 minutes after you sign in to Windows."
