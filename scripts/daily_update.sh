#!/usr/bin/env bash
# The daily NBA data update, as Windows Task Scheduler runs it (see
# scripts/schedule_update.sh): runs nba_query_app.ingest.update and appends
# everything it prints to logs/daily-update.log (git-ignored; the last 5,000 lines
# are kept).
#
# It first asks the update whether one is due (`--is-due`): after one that worked,
# nothing new can arrive before the next 4 pm Perth time, so the other runs that day
# (at sign-in) stop at once, without touching NBA.com, the databases or Docker.
#
# The local database's container (docker compose's `db`) is started first if Docker
# is running but the container isn't, and stopped again afterwards, so nothing is
# left running that wasn't before. If Docker Desktop itself isn't running, the update
# skips the local database (Neon, the live site's, is updated either way).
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

uv run --env-file .env python -m nba_query_app.ingest.update --is-due >>"$log" 2>&1
if [ "$?" -eq 10 ]; then
  exit 0  # up to date (the line is in the log)
fi
# Due (0), or anything else: let the update itself run and report what's wrong.

# Start the local database's container if Docker is up and it isn't (and remember to
# stop it again).
started_db=""
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1 &&
  [ -z "$(docker compose ps --quiet --status running db 2>/dev/null)" ]; then
  echo "Starting the local database's container." >>"$log"
  if docker compose up --detach --wait --wait-timeout 120 db >>"$log" 2>&1; then
    started_db=1
  fi
fi

update --retry-later >>"$log" 2>&1
status=$?
if [ "$status" -eq 75 ]; then
  echo "Trying again in $((retry_seconds / 60)) minutes." >>"$log"
  sleep "$retry_seconds"
  update >>"$log" 2>&1
  status=$?
fi

if [ -n "$started_db" ]; then
  echo "Stopping the local database's container again." >>"$log"
  docker compose stop db >>"$log" 2>&1
fi

if [ "$status" -ne 0 ] && [ "$status" -ne 1 ]; then
  echo "The update couldn't run (exit status $status)." >>"$log"
  PYTHONPATH=src python3 -m nba_query_app.notify "NBA data update couldn't run" \
    "Exit status $status. Details: $log in the project folder." >>"$log" 2>&1
fi

tail -n 5000 "$log" >"$log.tmp" && mv "$log.tmp" "$log"
exit "$status"
