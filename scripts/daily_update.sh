#!/usr/bin/env bash
# The daily NBA data update, as Windows Task Scheduler runs it (see
# scripts/schedule_update.sh): runs nba_query_app.ingest.update and appends
# everything it prints to logs/daily-update.log (git-ignored; the last 5,000 lines
# are kept).
#
# If the only problems are temporary (NBA.com or Neon not answering: exit status
# 75), it waits an hour (DAILY_UPDATE_RETRY_SECONDS) and tries once more; the update
# notifies only if that fails too. Otherwise the update shows a Windows notification
# itself when something needs a person (exit status 1). If it couldn't run at all
# (any other status, e.g. uv or .env missing), this script sends one instead, with
# the system's python3, since the project's own environment may be what's broken.
set -uo pipefail
cd "$(dirname "$0")/.."
export PATH="$HOME/.local/bin:$PATH"  # uv's usual home; Task Scheduler's PATH is short
mkdir -p logs
log=logs/daily-update.log
retry_seconds=${DAILY_UPDATE_RETRY_SECONDS:-3600}

update() {
  echo "===== $(date '+%Y-%m-%d %H:%M %Z') ====="
  uv run --env-file .env python -m nba_query_app.ingest.update "$@"
}

update --retry-later >>"$log" 2>&1
status=$?
if [ "$status" -eq 75 ]; then
  echo "Trying again in $((retry_seconds / 60)) minutes." >>"$log"
  sleep "$retry_seconds"
  update >>"$log" 2>&1
  status=$?
fi

if [ "$status" -ne 0 ] && [ "$status" -ne 1 ]; then
  echo "The update couldn't run (exit status $status)." >>"$log"
  PYTHONPATH=src python3 -m nba_query_app.notify "NBA data update couldn't run" \
    "Exit status $status. Details: $log in the project folder." >>"$log" 2>&1
fi

tail -n 5000 "$log" >"$log.tmp" && mv "$log.tmp" "$log"
exit "$status"
