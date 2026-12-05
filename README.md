# NBA Query App

Ask questions about NBA player stats in plain English. An LLM turns the question
into SQL, the SQL is safety-checked and run against a Postgres database of real
NBA data, and the answer comes from the query results.

Status: early development.

## Local development

Requirements: [uv](https://docs.astral.sh/uv/) and Docker.

```bash
uv sync                      # create .venv and install dependencies
cp .env.example .env         # local settings (git-ignored)
docker compose up -d         # start local Postgres on localhost:5432
uv run --env-file .env python -m nba_query_app.db.migrate   # create/update tables

# once: the read-only login AI-written SQL runs as (READER_DATABASE_URL in .env)
docker compose exec db psql -U nba -c \
  "CREATE ROLE nba_app_reader LOGIN PASSWORD 'reader_local_dev' IN ROLE nba_reader"

uv run ruff check .                  # lint
uv run ruff format .                 # auto-format
uv run --env-file .env pytest        # all tests (database tests need Postgres running)
```

## Loading NBA data

Data comes from stats.nba.com, which blocks cloud servers, so run this from a home
connection. A whole season is two requests (player and team logs). Reruns are safe:
unchanged rows are skipped.

```bash
uv run --env-file .env python -m nba_query_app.ingest.backfill                 # 1946-47 to now (~10 min)
uv run --env-file .env python -m nba_query_app.ingest.backfill --from 2026-27  # just the current season
uv run --env-file .env python -m nba_query_app.ingest.backfill --help          # all options
uv run --env-file .env python -m nba_query_app.ingest.player_details           # player details only
uv run --env-file .env python -m nba_query_app.quality                         # data-quality report
```

The backfill ends by refreshing player details, then prints the data-quality report. The
first time, player details take about 2 hours: birth dates need one request per player.
After that only new players are looked up, and an interrupted run picks up where it stopped.

The data-quality report flags impossible or suspicious data
(e.g. a team whose player minutes don't add up) for a person to look at; it never
blocks a load.

## Asking questions

From the command line, against the real AI and the local database. Needs
`GEMINI_API_KEY` and `READER_DATABASE_URL` in `.env`. Each question uses up to two
AI calls from the Gemini free allowance, plus retries when Gemini is overloaded
(trying a backup model, `GEMINI_FALLBACK_MODEL`, as well).

```bash
uv run --env-file .env python -m nba_query_app.ask "Who scored the most points in 2025-26?"
```

It prints the answer, then the SQL the AI wrote, the result rows, and the AI calls,
tokens and time used, with what it would cost if billing were on.

### Accuracy test

39 questions: 32 with known right answers and 7 the app should refuse
(`src/nba_query_app/accuracy_cases.py`). Each answerable one has a hand-checked SQL query;
both it and the app run against the real database, and the app's rows and its
plain-English answer are compared with the correct query's result. About 75 AI
calls from the free allowance for a full run, so it runs only by hand:

```bash
uv run --env-file .env python -m nba_query_app.accuracy            # all questions, ~12 min
uv run --env-file .env python -m nba_query_app.accuracy --kind names   # one kind
uv run --env-file .env python -m nba_query_app.accuracy --only magic-career-steals
```

It prints PASS or FAIL per question and the score by kind of question, and saves
the details (SQL, rows, answers) to `accuracy_results/` (git-ignored).

## Database

- `migrations/` holds numbered SQL files, applied in order, once each.
- `nba` schema: `teams`, `players`, `games`, `player_game_stats` (one row per
  player per team per game, from 1946-47), and `meta` (data version and newest game date).
  Stats that weren't recorded in early seasons are NULL ("not recorded"), not 0.
- `nba.player_details`: one row per player with position, height, weight, birth date,
  college, country and draft (single values for the whole career, as NBA.com lists them).
- `nba.team_game_stats`: one row per team per game (final score and team totals), from
  the source's team-level log.
- Playoff games have their round and game number in the series (`nba.games.playoff_round`,
  `playoff_round_name`, `playoff_series_game`), inferred from who played whom. The
  `nba.playoff_series` view has one row per series: winner, loser and score.
- `nba.player_season_stats` view: season totals per player, calculated from the game
  rows. A total is NULL unless the stat was recorded in every one of the player's games.
- `nba.stat_coverage` and `nba.stat_tracked_since` views: how completely each stat was
  recorded per season, and the season each became fully recorded (at least 98% of rows).
  They drive the AI's refusals and the app's "not recorded in every game" note for early seasons.
- Roles (permission groups, no passwords):
  - `nba_reader`: read-only. All LLM-written SQL runs as a member of this role.
  - `nba_ingest`: can load data, but not change table structure.

  Each environment creates its own login users and grants them one of these.

## Project layout

```
src/nba_query_app/   application code (db/: migrations runner, ingest/: NBA data loading,
                     quality.py: data-quality checks,
                     names.py: player names stored without accents,
                     query/: SQL safety checker, read-only query runner, the AI's
                     instructions, the question-answering flow and its checks,
                     llm/: AI model interface, Gemini client, retries and backup model,
                     cost estimates,
                     ask.py: ask a question from the command line,
                     accuracy.py, accuracy_cases.py: the accuracy test)
migrations/          database schema changes (numbered SQL files)
tests/               automated tests
docs/PLAN.md         the build plan, decisions and progress
docs/SCHEMA.md       every table, view and column in plain language
spikes/              throwaway experiments and their findings (see spikes/FINDINGS.md)
```
