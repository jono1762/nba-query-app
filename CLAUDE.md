# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A portfolio project, focused on the backend. Users ask NBA player-stat questions in plain English. An LLM (Gemini free tier) writes SQL, the SQL is safety-checked and run against Postgres, and the answer comes only from query results. The hosting target is AWS at about $0/month (Lambda + API Gateway + S3/CloudFront, SAM for infrastructure, Neon for Postgres).

Built so far:
- project skeleton and CI
- `nba` schema and database roles
- stats.nba.com downloader, normalizer, loader and backfill CLI. The local DB holds 1946-47 to now: regular season, NBA Cup final, play-in and playoffs, about 1.49M player rows, 147K team rows and 333 MB (the same on Neon). NBA Cup games are tagged with their round.
- team box scores (final score and team totals) from the team-level log
- playoff rounds and series (`games.playoff_round*` columns, `nba.playoff_series` view)
- player details (`nba.player_details`: position, height, weight, birth date, college, country, draft)
- season-totals view, and stat-coverage views ("tracked since")
- data-quality checks
- SQL safety checker, and a runner that runs checked SQL as the read-only user
- Gemini client, AI instructions, and the two-call flow that answers a question, with a command-line version
- retries and a backup model, repairing failed queries and name searches that match nobody, checking the answer's figures, and a usage log
- accuracy test: questions with hand-checked SQL, scored against the real app
- web API (FastAPI): `POST /api/ask` and `GET /api/info`, with per-visitor and daily limits and saved answers
- webpage (`web/`, plain HTML/CSS/JS), served next to the API when run locally
- data snapshots (`db/snapshot.py`): export every nba row to one zip, restore it into a new database (downloading the latest GitHub release by default)
- AWS deploy (`template.yaml`, `scripts/deploy.sh`): webpage in S3 and the API on Lambda behind CloudFront, data on Neon, all in Sydney
- automatic deploys: every merge to `main` deploys from GitHub Actions after the checks pass (`deploy/github-deploy-roles.yaml`)

Not built yet:
- the scheduled daily update (step 19)

The phased plan, with decisions, trade-offs and a progress table, is in `docs/PLAN.md`. Update its progress table and any changed decisions in the same branch as the work.

## Commands

Use uv for everything; there's no plain pip workflow. Database tests and the migration runner read `DATABASE_URL` (the admin login); anything that runs AI-written SQL reads `READER_DATABASE_URL` (a read-only login); the web API also reads `API_DATABASE_URL` (its own login, for limits and saved answers) and `VISITOR_HASH_KEY` (the secret key for hashing visitors' IPs). `NEON_DATABASE_URL` is Neon's owner login (direct, not the pooler): the data commands (migrate, snapshot, backfill, player_details, quality) use it instead of `DATABASE_URL` with `--neon` (`db/target.py`). `--env-file .env` provides them all (copy it from `.env.example`).

```bash
uv sync                                                # create .venv, install deps
docker compose up -d                                   # local Postgres 16 on :5432
uv run --env-file .env python -m nba_query_app.db.migrate   # apply migrations
docker compose exec db psql -U nba -c "CREATE ROLE nba_app_reader LOGIN PASSWORD 'reader_local_dev' IN ROLE nba_reader"   # once: read-only login (READER_DATABASE_URL)
docker compose exec db psql -U nba -c "CREATE ROLE nba_app_api LOGIN PASSWORD 'api_local_dev' IN ROLE nba_api"   # once: the web API's login (API_DATABASE_URL)

uv run ruff check . && uv run ruff format --check .    # lint + format check (CI runs both)
uv run --env-file .env pytest                          # all tests
uv run --env-file .env pytest tests/test_load.py::test_corrected_stat_is_updated   # one test

uv run --env-file .env python -m nba_query_app.ingest.backfill [--from 2026-27] [--season-type regular|cup-final|play-in|playoffs|all]
uv run --env-file .env python -m nba_query_app.ingest.player_details   # player details only (first run ~2 h for birth dates)
uv run --env-file .env python -m nba_query_app.quality      # data-quality report (read-only; the backfill also runs it)
uv run --env-file .env python -m nba_query_app.db.snapshot restore [FILE]   # load a snapshot into a migrated, empty DB (no FILE: download the latest release)
uv run --env-file .env python -m nba_query_app.db.snapshot export [FILE]    # write nba-snapshot.zip (git-ignored)
uv run --env-file .env python -m nba_query_app.db.app_logins   # Neon: (re)create the app's two logins, save their URLs to SSM (needs `aws login`)
uv run --env-file .env python -m nba_query_app.ask "question"   # ask the real AI (usually 2 calls from the free allowance)
uv run --env-file .env python -m nba_query_app.api          # webpage + web API on http://127.0.0.1:8000 (real AI)
uv run --env-file .env python -m nba_query_app.accuracy [--kind K] [--only ID]   # accuracy test: real AI, about 75 calls for all 40 questions
```

Add `--neon` to `migrate`, `snapshot`, `backfill`, `player_details` or `quality` to work on Neon (the hosted database) instead of the local one.

```bash
scripts/deploy.sh [--preview]   # build the Lambda package, sam deploy, upload web/, clear CloudFront's copy (needs `aws login`)
aws logs tail /aws/lambda/nba-query-app-api --since 1h   # the live API's logs
```

The backfill makes real requests to stats.nba.com (about 340 for the full history, two per season and season type, roughly 10 minutes). Run it only when data is actually needed.

Without `DATABASE_URL`, database tests are **skipped**. With `REQUIRE_DATABASE=1` (set in CI) they **fail** instead.

Spike scripts declare their own dependencies inline and run in isolation: `uv run spikes/stats_nba_gamelog.py [season]`, `uv run --env-file .env spikes/gemini_free_tier.py probe|format basic|hard <model>...`.

## Architecture

The big picture (a question's path, the safety layers, the data, the key decisions and why) is in `docs/ARCHITECTURE.md`. This section is the code-level detail: names, contracts and gotchas.

**Data flow.** `ingest/backfill.py` runs, for each season and season type: fetch the player-level and team-level logs (two requests) → normalize both together → load. Each one commits on its own, so a crash keeps earlier seasons.
- `ingest/fetch.py` calls stats.nba.com `LeagueGameLog`, which returns a whole season in one request: `level="player"` gives one row per player per game, `level="team"` one row per team per game. It also fetches player details: `fetch_player_index` (every player in history, one request) and `fetch_player_info` (one player, with birth date; `None` when the source has no record, which it signals with an empty body). All requests retry with increasing waits and raise `FetchError` after the last attempt. Each attempt also has a hard total time limit (`deadline`, 120 s, run on a daemon thread that's abandoned past it), because requests' `timeout` only limits each wait for data, so a trickling connection could otherwise hang an unattended run.
- `ingest/normalize.py` is pure, with no network or database access. It turns the response into a `Batch` of frozen dataclasses: `Team`, `Player`, `Game`, `PlayerGameStats` and `TeamGameStats`. It takes the player-level and team-level responses together (`normalize_team_game_log` handles the team one).
- `ingest/load.py` upserts a `Batch` in one transaction.
- `ingest/player_details.py` loads `nba.player_details` (position, height, weight, college, country, draft) from the player index in one request, then looks up birth dates one player at a time for players not yet checked (`birth_date_checked`), saving each as it arrives. So the first run takes about 2 hours, later ones only fetch new players, and an interrupted run resumes. Birth dates are kept out of the `PlayerDetails` dataclass and set by a separate UPDATE, like `nba_cup_round`, so reloading the index can't wipe them. NBA.com's placeholder for an unknown birth date (a day in early April 1905) is stored as NULL and counted. The backfill runs it at the end; it also has its own CLI. Since a birth date is otherwise looked up only once, `recheck_birth_dates` (run by the daily update) looks up again the players of the season whose `player_id % RECHECK_DAYS` matches the day, so each current player is re-checked about monthly; a lookup that now finds nothing or the placeholder never removes a stored date. `save_birth_date` bumps `data_version` only when the stored date actually changes.
- `ingest/cup.py` (pure) handles the NBA Cup request, which returns *every* Cup game: `final_only` keeps the final's rows for loading, and `cup_rounds` works out each game's round. A team's first 4 Cup games are group games, its 5th the quarterfinal, its 6th the semifinal, its 7th the final. `load.load_cup_rounds` then tags the stored games; it refuses if a Cup game isn't loaded yet, which is why the regular season comes first in `SEASON_TYPES`.
- `ingest/playoffs.py` (pure) infers each playoff game's round and game number within its series from who played whom, since the source's round labels are unreliable before 2001-02. Completed playoffs count back from the Finals (the one series whose winner plays no later series), which handles old byes and uneven brackets. Playoffs in progress count forward with the current 4-round format. Anything that isn't a knockout bracket (a team in two series at once, a loser playing on) returns None, left without rounds and counted. The one exception, the 1953-54 round robin before its division finals, is split off by date (`ROUND_ROBIN_LAST_DAY`): round 1, `Round Robin`, which the `playoff_series` view leaves out. `normalize.py` adds the result to the playoff `Game` rows, because one playoffs request holds the whole season's playoffs.
- Network, sleep and logging are injected as parameters (`request=`, `fetch=`, `sleep=`, `log=`), so tests never hit stats.nba.com or actually wait.

**Command-line output is never held back.** Through a pipe or into a file (`backfill | tee backfill.log`), Python saves printed lines up and writes them in 8 KB chunks, so a log can look frozen for many minutes while work goes on. So every `main()` starts with `terminal.line_buffered_stdout()`, which sends each line out as it's printed; `test_every_command_line_tool_calls_it_first` checks a new one does. Logging (the web API) goes to stderr, which Python already sends line by line. Before deciding a long job is stuck, check its real progress (e.g. row counts in the database), not only its log.

**The dataclasses are the column contract.** `load.py` builds its `INSERT … ON CONFLICT` SQL from `dataclasses.fields()`, so each field name must equal a column name. Adding a column means updating both the migration and the dataclass.
- The deliberate exceptions are `games.nba_cup_round` and `player_details.birth_date` (plus `birth_date_checked`). They're set by separate UPDATEs and kept out of the dataclasses, so reloading a regular season or the player index can't wipe them. Upserts only touch the columns they list.

**Upserts change only what changed.**
- `DO UPDATE … WHERE (cols) IS DISTINCT FROM (EXCLUDED cols)` skips unchanged rows.
- `cur.rowcount` after `executemany` counts rows actually inserted or changed.
- `nba.meta.data_version` is bumped only when something changed. It is the web API's cache key (saved answers are reused only for the same version), so reloading identical data must not bump it.
- Team and player names are updated only when `name_as_of` is the same date or newer, so loading an old season can't overwrite a current name.

**Data quirks handled in `normalize.py`** (details in `spikes/FINDINGS.md`):
- **Official, competitive games only** (a deliberate product decision, see `docs/PLAN.md`): exhibitions such as the All-Star game and preseason are excluded.
- `SEASON_ID` such as `'22026'`: the first digit is the season type (2 = regular season, 4 = playoffs, 5 = play-in, 6 = NBA Cup final; anything else, including 1 = preseason and 3 = All-Star, is rejected), then the start year. It becomes `'2026-27'`.
  - The API calls play-in `PlayIn` (from 2019-20); we store it as `Play-In`.
  - The NBA Cup final (from 2023-24) is requested as `IST`, which returns every Cup game. Only the prefix-6 final is loaded as box scores, because the group, quarterfinal and semifinal games count as regular-season games we already have. All Cup games get `nba_cup_round` (see `ingest/cup.py`).
- **The team log decides each game's home/away and W/L.** It has one row per team, and its winner always has the higher score, while a few old player rows carry wrong labels (e.g. 1974-11-19, where the player rows say CLE won with 85 to HOU's 94). Player rows follow it, and overruled labels are counted. The rules below for home/away and W/L are the fallback for games missing from the team log.
- Home/away comes from `MATCHUP`: `'X vs. Y'` means X is home, `'X @ Y'` means X is away.
- Both teams listed as `@` means a **neutral-site game**. Then `home_team_id` and `away_team_id` are NULL, `neutral_site` is true, and `is_home` is NULL for those player rows. A CHECK constraint enforces this.
- **Player names are stored without accents** (`names.py`, `strip_accents`): "Luka Doncic", not "Luka Dončić". Nobody types accents in a question, and the source isn't consistent anyway ("Goran Dragic"). Migration 019 converted the names already stored, and a CHECK on `players.full_name` allows plain ASCII only, so a letter `strip_accents` doesn't handle stops the load rather than slipping through.
- **Unrecorded stats are NULL, never 0.** Early seasons lack many stats (no blocks or steals before 1973-74, no 3-pointers before 1979-80, minutes missing in the earliest years). Only `pts`, `fgm` and `ftm` are required.
  - Early seasons report `MIN = 0` for players whose minutes weren't recorded (everyone in the earliest years, some players into the early 1980s). So a 0 becomes NULL when its team's minutes fall 15+ short of the game length (240, plus 25 per overtime, judged from the team with more minutes). A 0 on a team whose minutes add up is real (under 30 seconds).
  - Attempts lower than makes (an impossible value in old box scores) become NULL attempts.
- A W/L missing on one player row is filled in from teammates, or else from the opponent. Every game must end with exactly one winner and one loser (no ties).
- Home/away per team is a majority vote of its rows. A few old rows are mislabelled.
- **A player listed on both teams in one game** (`_resolve_duplicate_player_rows`):
  - Ghost copies are dropped. A copy is "real" if it has points, makes or minutes. Copies with identical scoring collapse to the most complete one.
  - Real copies with different scoring are all kept. That's the 1978-11-08 protested 76ers–Nets game, finished after a trade, so the table key is `(game_id, player_id, team_id)`.
- `MIN` is a whole number. Shooting percentages from the source are ignored, since they can be derived.
- Bad input raises `NormalizeError` rather than loading partial data.
- Every time a cleanup rule above fires, it's counted in `Batch.cleanups` (rule names in `normalize.CLEANUP_RULES`). The backfill logs the counts per season and the totals at the end. A new cleanup rule needs a counter too.
- When data trips a new rule, dry-run fetch + normalize over all seasons (no DB) to find every case at once, then look at the actual rows before writing a rule. Several "obvious" rules here turned out to drop real stats.

**Team box scores** (`nba.team_game_stats`, one row per team per game) come straight from the team-level log, not from adding up player rows, so scores and team totals stay right in games where the source lost a player. A CHECK enforces `won = (pts > opponent_pts)`.

**Season totals** are the view `nba.player_season_stats` (one row per player, season and season type, all teams combined), calculated from the game rows so the two always agree. A total is NULL unless the stat was recorded in every one of the player's games that season, so partial coverage never undercounts. It's a plain view, not a stored copy: a full-history scan takes about 0.5 s locally. The flip side: a career sum over the view drops the seasons left NULL, so for a stat only partly recorded then (e.g. Kareem's blocks: 1,027 from the view, 3,037 from the game rows) the AI is told to total `player_game_stats` instead, and the code adds a note saying what was counted (`query/recorded.py`).

**Stat coverage.** `nba.stat_coverage` (share of player rows with each stat, per season) and `nba.stat_tracked_since` (per stat: first season with any value, and the first season from which every season is at least 98% recorded) are computed from the data, never typed in. They drive the AI's refusals and the recording note (`query/recorded.py`) for early seasons. The threshold is 98%, not 99%, because 1984-85 sits at about 98.5% for most stats (a few players have partial box scores all season).

**Data-quality checks** (`quality.py`) are SQL queries that each return `(key, detail)` rows, one per violation: impossible values, points or rebounds that don't add up, values above all-time records, player points that don't add up to the team's score in the team log, team minutes that aren't a valid game length or (for player rows) fall well short of the game length (usually a player row missing from the source), uneven games per team, playoff games without an inferred round or whose round differs from the game ID (from 2001-02), players without details or a birth date, implausible ages (under 18 or over 45), draft years more than a year after a player's first season, and spot-checks against well-known official totals and champions (`KNOWN_TOTALS`, e.g. Kareem's 38,387 career points; `KNOWN_CHAMPIONS`). They only report; they never block a load or change data. Violations that were investigated and accepted go in `KNOWN_EXCEPTIONS` (a regex on the key, plus the reason), so new problems stand out. Queries get a `%(current_season)s` parameter, so a literal `%` must be written `%%`. The exit code is 1 if anything unexplained is found.

**SQL safety checker** (`query/safety.py`, pure): `check_sql` parses AI-written SQL with sqlglot and raises `UnsafeSqlError` (with a reason fit to send back to the AI) unless it passes allowlists. Anything not listed is refused.
- Exactly one statement, and it must be SELECT (with WITH/UNION/INTERSECT/EXCEPT). Writes hidden inside it (`WITH d AS (DELETE … RETURNING *)`), `SELECT … INTO`, `FOR UPDATE`, `WITH RECURSIVE` and anything sqlglot only half-parses (`exp.Command`) are refused.
- Tables: only `ALLOWED_TABLES` in the `nba` schema, bare or `nba.`-qualified. WITH names may not start with `pg_`, because Postgres searches `pg_catalog` first, so a `pg_` name outside the WITH's scope would reach a system table. **A new table or view must be added to `ALLOWED_TABLES`**; a test compares it with the database.
- Functions: sqlglot gives known functions their own node class (`ALLOWED_FUNCTION_TYPES`; note that AND, OR, CASE branches, `~` and `~*` are function nodes too) and the rest `exp.Anonymous` (`ALLOWED_FUNCTION_NAMES`). Schema-qualified calls and `reg*` casts are refused. sqlglot renames some functions (`to_char` is `TimeToStr`, `string_agg` is `GroupConcat`), so check the node class with `sqlglot.parse_one(sql, read="postgres")` before adding one.
- Brackets nested more than about 45 deep hit Python's recursion limit inside sqlglot; that's refused as "nested too deeply".

**Running AI-written SQL** (`query/run.py`): `run_query(conn, sql)` checks the SQL, then `run_read_only` runs it with Postgres's own guards, which hold even if the checker misses something. Tests call `run_read_only` directly to prove that.
- It refuses to start (`WriteAccessError`) if the user can write to any `nba` table, so connecting as the admin by mistake fails loudly. Locally that's `nba_app_reader` (`READER_DATABASE_URL`, created once with the command above).
- One transaction: `SET TRANSACTION READ ONLY`, then `statement_timeout` (5 s by default) and `search_path = nba` as `SET LOCAL`, which end with the transaction, so the connection can be reused. The connection must not already be in a transaction.
- The SQL as written is run (not sqlglot's regenerated version, which renames functions), through a server-side cursor: `DECLARE … CURSOR FOR` accepts only one SELECT/VALUES with no data-modifying WITH, and only `max_rows + 1` rows (100 by default) leave the server. `QueryResult.truncated` says whether there were more.
- Intervals (e.g. `age(game_date, birth_date)`) come back as Postgres's text, `'18 years 11 mons 25 days'`, not a Python timedelta, which counts only days.
- A timeout raises `QueryTimeoutError`; other database errors (e.g. a misspelt column) come through as psycopg errors.

**Answering a question** (`query/ask.py`). `Answerer.ask(question) -> Answer` is the interface the rest of the app uses; `Answer` holds the status (`answered`, `refused` or `failed`), the text (the answer, the refusal reason, or what went wrong), for a failure its kind (`failure`: the question, the AI unavailable, the AI's reply in the wrong shape, or the query), the SQL, columns, rows, `truncated`, the model, the number of AI calls, summed `Usage` and seconds. `TwoStepAnswerer(llm, conn)` is the base strategy:
1. build the instructions (`prompt.py`) with today's date (US Eastern), the season and the newest game;
2. AI call 1 returns `{answerable, reason, sql}`; not answerable means status `refused`;
3. `run_query` safety-checks and runs the SQL read-only. If it fails (refused, a database error, a timeout), or a name it searched for (`full_name ILIKE '%…%'`, found with `NAME_SEARCH`) matches no player at all, the SQL and the reason go back to the AI once (`repair_request`; `MAX_REPAIRS`, only with `MIN_REPAIR_SECONDS` left) and the corrected query runs instead. That's how misspellings ("Alan Iversen") get fixed: only after the name as typed has been shown to match nobody. A name that exists but found no rows (a retired player "this season") isn't repaired; that empty answer is right;
4. if the rows count a stat that wasn't recorded in every game they cover, `recorded.recording_note` adds a note saying so (see below);
5. AI call 2 phrases the answer from the rows only (plus call 1's note, e.g. which player it assumed, and the recording note).
- Failures (AI unreachable, a reply in the wrong shape, unsafe SQL, a database error or timeout) come back as status `failed`, not exceptions, so the calls and tokens used are still known. The rows are kept if only the second call failed. All of a question's AI calls share `QUESTION_SECONDS` (25 s), passed to each call as its `timeout`; `Answer.llm_attempts` counts tries, `llm_calls` replies.
- The answer's figures are checked in code (`query/grounding.py`, `unsupported_figures`): every number must match one in what the answer step was shown (question, SQL, note, rows), allowing for rounding and fractions written as percentages; whole numbers up to 10 always pass. If one doesn't, the answer step gets one retry naming the figures, then the text becomes `UNGROUNDED_ANSWER` with the rows.
- Every question logs one JSON line on the `nba_query_app.usage` logger (`log_usage`): question (first 200 characters), status, models, calls, tries, tokens, `cost_usd` and seconds, so usage can be totalled per day (on AWS it lands in CloudWatch, Amazon's log store). `cost_usd` is what it would cost with billing on (`llm/prices.py`: US dollars per million tokens per model, thinking billed as output; an unlisted model gives `None` rather than a wrong figure). On the free tier the real cost is $0.
- `conn` must be a read-only user's connection with no open transaction; the CLI connects with autocommit. The instructions are read from the database once per `TwoStepAnswerer`.
- Questions are whitespace-collapsed and stripped of accents ("Dončić" becomes "Doncic", matching the stored names); empty ones or ones over 500 characters fail without an AI call.
- `nba_query_app/ask.py` is the command-line version (`format_answer` prints the result); `api/` is the web version (below).
- **The recording note** (`query/recorded.py`) is decided in code (the AI added it where it didn't apply). `stats_used` finds the partly recorded stats (from `nba.stat_tracked_since`: first recorded before fully recorded) named in the SQL; the players are the text values in the rows; and a query checks whether any of their games before the stat was fully recorded lacks it, within the seasons and season types the SQL compares to literal values (`filtered_values`). If so, one sentence per stat, worded from the data ("Steals were recorded from 1970-71, and not in every game until 1983-84, so games without them aren't counted."). Team-only queries get no note.

**Web API** (`api/`, FastAPI). `api/app.py`: `POST /api/ask {"question"}` and `GET /api/info` (newest game, today, season, for the webpage's "data up to"). `python -m nba_query_app.api` serves it locally with uvicorn (a dev dependency); on AWS, `api/lambda_handler.py` runs it (below).
- A question goes: visitor's hourly limit (`limits.count_visitor`, 429) → saved answer (`cache.saved_response`, no AI calls) → daily limit on questions sent to the AI (`limits.count_ai_question`, 503) → `TwoStepAnswerer` → answers and refusals saved (not failures, not `UNGROUNDED_ANSWER`). Empty or over-long questions get 422 before they count against the daily limit.
- Every reply is JSON with `status` (`answered`, `refused`, `failed`, `limited`) and `text`. HTTP status by `Answer.failure`: `question` 422, `ai_unavailable` 503 with `Retry-After`; other failures are 200 with a plain `FAILED_TEXT` message, and the technical detail goes to the log line (`nba_query_app.api` logger, one JSON line per request, next to the usage line). Unknown addresses (404) and wrong methods (405) get the same `status`/`text` shape (`http_error`). Unexpected errors are 500 and drop both connections. Rows go out as JSON via `_json_value` (numerics as numbers, dates as ISO text).
- Two logins: `READER_DATABASE_URL` for AI-written SQL, `API_DATABASE_URL` (role `nba_api`) for `app.rate_limits` and `app.answer_cache`, so AI SQL never runs as a user that can write. Both connections are kept between requests and reopened if a `SELECT 1` finds them dropped (Neon closes them when it sleeps); a reopened reader gets a new `TwoStepAnswerer`. One request at a time per process (a lock), since a connection can't be shared.
- Limits are fixed windows (this hour UTC; this day Pacific, when Gemini's allowance resets), counted with one upsert each, refused requests included. A visitor is `limits.visitor_id`: an HMAC (keyed hash) of their IP, keyed with `VISITOR_HASH_KEY` (a setting, deliberately not in the database, so stored hashes can't be reversed by trying every IPv4 address), with IPv6 counted by /64 block (a home connection gets a whole block). The IP is `request.client.host`, or with `BEHIND_CLOUDFRONT` (on AWS, where every request comes from CloudFront) the address in CloudFront's `CloudFront-Viewer-Address` header (`limits.viewer_address`: IP, colon, port), falling back to the connecting address with a logged warning if it's missing. Locally the header is ignored, since anyone could send it. Settings: `QUESTIONS_PER_VISITOR_PER_HOUR` (10), `AI_QUESTIONS_PER_DAY` (150).
- The cache key is `question_key` (lower case, no accents, single spaces, no end punctuation) plus `nba.meta.data_version` and the US Eastern date; saving deletes entries for older versions or days. So the daily update needs to clear nothing.
- `create_app(config)` takes a function returning `ApiConfig`, called on the first request, so importing `app` needs no settings and tests pass a fake AI.
- **On AWS Lambda** (`api/lambda_handler.py`): `handler = Mangum(app, lifespan="off")`. Mangum turns the Lambda event (from the function URL, payload format 2.0, the same shape as API Gateway's HTTP API) into an ordinary request for the FastAPI app. CloudFront reaches the function URL with origin access control: it signs each request and AWS refuses unsigned ones, so only CloudFront can call it, which is why `CloudFront-Viewer-Address` can be trusted there. A signed POST needs the body's SHA-256 in `x-amz-content-sha256`, which the webpage sends. No API Gateway (its free allowance ends after 12 months), so a request's time limit is CloudFront's 30 s wait for the API, above `QUESTION_SECONDS`.
- Lambda settings: plain ones (`BEHIND_CLOUDFRONT`, the limits) are environment variables in the SAM template; secrets (`READER_DATABASE_URL`, `API_DATABASE_URL`, `VISITOR_HASH_KEY`, `GEMINI_API_KEY`) are SecureString parameters in SSM Parameter Store under `SSM_PARAMETER_PREFIX`, which `config_from_aws` loads into the environment (variables already set win) on a new instance's first request, then `ApiConfig.from_env` as locally. `boto3` comes with Lambda's Python runtime, so it isn't a project dependency; tests pass a fake SSM client. Mangum's "no current event loop" DeprecationWarning is filtered in pytest (harmless: it makes a loop when there isn't one).

**AWS** (`template.yaml`, SAM; `samconfig.toml`: stack `nba-query-app`, `ap-southeast-2`). CloudFront sends `/api/*` to the Lambda's function URL (`AuthType: AWS_IAM`, with an origin access control of type `lambda`, plus two `AWS::Lambda::Permission`s for `cloudfront.amazonaws.com`, `InvokeFunctionUrl` and `InvokeFunction`, scoped to the distribution) and everything else to a private S3 bucket (origin access control of type `s3`, bucket policy scoped to the distribution). `/api/*` is uncached (managed CachingDisabled) with a custom origin request policy passing only `Content-Type` and `CloudFront-Viewer-Address`: never `Host` (the function URL needs its own), and `x-amz-content-sha256` can't be listed (CloudFront reserves it; the first deploy failed on that) but is used for signing anyway. `PriceClass_All`, since only it has Australian edges. The Lambda: Python 3.12 on arm64, 1024 MB, 30 s timeout, `SSM_PARAMETER_PREFIX` and `BEHIND_CLOUDFRONT` set, `ssm:GetParametersByPath` on the prefix only (the AWS-managed SSM key needs no KMS permission), logs in `/aws/lambda/nba-query-app-api` kept 30 days.
- `scripts/build_lambda.sh` makes `build/lambda/` (git-ignored): `uv export --prune nba-api` (the web API never imports it, and it brings pandas and numpy), then `uv pip install --target` with `--python-platform aarch64-manylinux_2_28` (Amazon Linux 2023's glibc 2.34; psycopg-binary has no manylinux2014 aarch64 wheel), plus `src/nba_query_app`. About 33 MB. There's no `sam build`: `sam deploy` zips `CodeUri` itself.
- `scripts/deploy.sh`: build, `sam deploy` (`--preview` stops at the change set), `aws s3 sync web/ --delete`, then a CloudFront invalidation of `/*`. A stack whose first creation fails ends in `ROLLBACK_COMPLETE` and must be deleted (`aws cloudformation delete-stack`) before deploying again; `aws cloudformation wait stack-rollback-complete` doesn't notice that state.
- `lambda_handler.py` sets the `nba_query_app` loggers to INFO, since Lambda's root logger passes only warnings by default and the request and usage lines would otherwise be lost.
- **Deploys from GitHub** (`ci.yml`'s `deploy` job): `environment: production` (only `main` may deploy to it), `id-token: write`, `aws-actions/configure-aws-credentials` with `vars.AWS_DEPLOY_ROLE_ARN`, then `scripts/deploy.sh` with `CLOUDFORMATION_ROLE_ARN`, which it passes to `sam deploy --role-arn`; one deploy at a time (`concurrency: deploy`). The roles are in `deploy/github-deploy-roles.yaml` (stack `nba-query-app-github`, set up once by hand, changed by hand): an OIDC provider for `token.actions.githubusercontent.com`; `nba-query-app-github-deploy`, trusted only for `repo:jono1762@153069960/nba-query-app@1462717544:environment:production` (GitHub's token subject includes the owner's and repository's permanent ID numbers, so a repository later created under the same name can't deploy; the first automatic deploy failed until the role trusted this form), which may update the `nba-query-app` stack, pass `nba-query-app-cloudformation` to CloudFormation, upload to the SAM and web buckets and invalidate CloudFront, and nothing else; and `nba-query-app-cloudformation`, which CloudFormation acts as, allowed only the services `template.yaml` uses (scoped by the `nba-query-app-` name prefix where AWS allows). That role also needs `cloudformation:CreateChangeSet` on the `Serverless-2016-10-31` transform, since the transform runs as it. Once a stack has been updated with a role, CloudFormation keeps using it, so local deploys go through it too. Adding a new kind of AWS resource to `template.yaml` means adding it to that role first.
- The organisation the account belongs to (it has "Projects" in the console) denies requests outside its approved regions and passwords for IAM users (sign in through `AccountFullAccessRole`). The IAM policy simulator sends no region unless given `aws:RequestedRegion`, so without it everything shows as explicitly denied.
- Checked on the first deploy (2026-12-05): a direct call to the function URL gets 403; a POST without the hash is refused; three requests with different forged `CloudFront-Viewer-Address` values were all counted as one visitor (CloudFront overwrites it); cold start about 2.2 s of Lambda init, 5.8 s for the first request (SSM, Neon, instructions); warm `/api/info` about 0.2 s; a new question about 9 s.

**Webpage** (`web/`: `index.html`, `style.css`, `app.js`, `favicon.svg`; no framework, no build step). It calls `/api/info` for "Games up to <date>" and `POST /api/ask` (relative URLs, so it works wherever the API is on the same address, as CloudFront will arrange). In the footer, a note that questions go to Gemini and Google may use them to improve its products (so no personal information). Example questions are buttons in `index.html`, ten chosen to show different things (live season, playoffs, the NBA Cup final, a team, player details, ages, a single game, a nickname, a comparison, an honest refusal); each was tried on the real app, and all but the college one are accuracy-test questions (the Warriors one asks for the record rather than the wins). They're in a two-column grid (one column on phones), so keep the count even. `?q=` in the URL asks that question on load and is then removed from the address, so a refresh doesn't ask again; asking doesn't put the question in the address.
- Tab history: answers and refusals (not failures or limits) go into `sessionStorage` (`HISTORY_KEY`, latest `HISTORY_MAX` = 20, one per question ignoring case), listed as "Asked in this tab". Each new answer, and each click on the list, does `history.pushState({id})` with the same address, and `popstate` shows that entry from storage, so Back and Forward step through answers with no request; the first page has no state, so going back to it clears the answer. Refresh starts with no answer shown but keeps the list. A new tab has its own (empty) history. Clear empties the list, the answer and the question box; Back and Forward then find no saved answers and show a blank page.
- Everything from the API is inserted with `textContent`, never as HTML; `test_webpage_inserts_text_never_html` fails on `innerHTML` and friends.
- Table cells: numbers get thousands separators except columns ending in `id` or `year`; `YYYY-MM-DD` strings show as "Mar 10, 2026" (parsed as a calendar date, no time-zone shift); NULL shows as "—" (not recorded). A `limited` reply's `retry_after` becomes "You can ask again in about N minutes.". A request gives up after 40 s (the API's budget is 25 s). Tables scroll inside their box (at most 30rem tall, header sticky), with a "scroll sideways" note added after layout when one is too wide; no rows means no table, just the note. Visitor and AI text wraps long words (`overflow-wrap: anywhere`), so nothing pushes the page sideways. Examples are ignored while a question is being answered.
- Locally, `api.app.add_webpage` mounts `web/` at `/` (after the API routes). The Lambda app doesn't: on AWS the page comes from S3 through CloudFront.
- Each question's POST carries `x-amz-content-sha256` (`sha256Hex`, via `crypto.subtle`, which browsers allow only over HTTPS or on localhost/127.0.0.1); the local API ignores it.
- Nothing tests the page in a browser; `node --check web/app.js` checks its syntax.

**Accuracy test** (`accuracy.py`, questions in `accuracy_cases.py`). Each `Case` has a question, a kind (for seeing which kinds fail) and a hand-checked correct query (`None` means the app should refuse). Both run against the real database each time, so answers never go stale and "this season" works; no frozen copy. `grade` checks two things: the rows (the app's rows hold the correct query's values in the same order; extra columns and later rows are fine; numbers within rounding; `any_of` for a team's abbreviation or name) and the answer (states the first row's values, isn't `UNGROUNDED_ANSWER`, has `answer_includes` and none of `answer_excludes`). Correct queries return only the deciding values, are regular season unless asked otherwise (as the AI is told), and mustn't repeat a worked example from `prompt.py`. A test runs every correct query through the safety checker on the empty schema. Results go to `accuracy_results/` (git-ignored).

**The AI's instructions** (`query/prompt.py`).
- Writing SQL: `sql_instructions(describe_schema(conn))` is the system prompt: rules, basketball definitions and five worked examples (written in `prompt.py`), then every `ALLOWED_TABLES` table and column with its COMMENT, read from the database, then `nba.stat_tracked_since` (when each stat was recorded, so early-season questions are refused without a query). `sql_request(question, QuestionContext)` adds today's date, the current season and `meta.latest_game_date`. The reply follows `SQL_REPLY_SCHEMA`: `{answerable, reason, sql}`.
- Phrasing the answer: `ANSWER_INSTRUCTIONS` plus `answer_request(question, sql, result, note)`, which gives the model the rows (at most `ANSWER_MAX_ROWS`), the first call's `reason` as a note (so "Assuming LeBron James" reaches the answer) and nothing else, and tells it to use only the rows.
- Player names: the AI matches them itself with "contains" (`full_name ILIKE '%Stirtz%'`), using the words the question gives, even if they look misspelt, and rewriting them only for a well-known nickname ("the Joker"), never adding a first name it isn't sure of. It writes the query before seeing any data, so misspellings are left to a retry after a search finds nothing (step 13). Names are stored without accents. The SQL returns every matching player, one row each (`GROUP BY player_id`), ordered by the figure asked for, at most 10, never `LIMIT 1`, so namesakes are never added together and the database decides who exists. For part of a name ("James") the `reason` says "Assuming <name>" (active in the season asked about, else best known) and the answer leads with him and names the next few; never refused as ambiguous, since each question is one request. Never a `player_id` number, so it can't invent one. One worked example shows this.
- `describe_schema` rolls back after reading, so the connection has no open transaction when `run_read_only` needs it.

**AI model client** (`llm/`). `client.py` defines what callers need from a model: `LlmClient.generate(system=, prompt=, json_schema=)` returns an `LlmReply` (text, model, `Usage` in input/output/thinking tokens, seconds). Callers take an `LlmClient`, so tests pass a fake and never call the real model. `gemini.py` is the Gemini version over the REST API (no SDK, to keep the Lambda package small).
- The model is a setting: `GEMINI_MODEL`, default `gemini-3.1-flash-lite`, the cheapest model that did the job in testing (see `spikes/FINDINGS.md`). The key comes from `GEMINI_API_KEY`, is sent in a header, never in the URL, and never appears in error messages.
- With `json_schema`, Gemini's structured output forces the reply into that JSON shape. Temperature is 0.
- Errors: `LlmQuotaError` (429, free allowance used up), `LlmUnavailableError` (overloaded, timed out or unreachable; worth retrying), otherwise `LlmError` (including a blocked reply or one cut off before `STOP`). A call's `timeout` caps its seconds (the client's own default is 20 s).
- Retries and a backup model: `resilient.FallbackLlm(clients)` tries each model in turn, twice round with a 1 s pause: on `LlmUnavailableError` the next one, on `LlmQuotaError` that model is skipped from then on (each has its own allowance), anything else is raised. Each try gets at most 8 s, and none starts with under 2 s of the caller's `timeout` left. `gemini.gemini_from_env()` builds it: `GEMINI_MODEL`, then `GEMINI_FALLBACK_MODEL` (default `gemini-3.5-flash-lite`; `none` for no backup). The CLI uses it. Overloads are usually per model, so the backup often replies when the main one doesn't.

**Snapshots** (`db/snapshot.py`). A zip of every row of the nba tables (`TABLES`: all but `meta`, parents first), one CSV per table with a header, plus `manifest.json` (format, the latest migration applied, `data_version`, `latest_game_date`, each table's columns and row count). Rows only, never table definitions, so the migrations stay the one source of the schema; plain Python with psycopg's COPY, so no `pg_dump`/`pg_restore` is needed. `export_snapshot` reads in one REPEATABLE READ, READ ONLY transaction. `restore_snapshot` refuses a database without the snapshot's migration or with any NBA rows, loads every table in one transaction (`HEADER MATCH` checks the columns), checks each row count, then sets `nba.meta` from the manifest (migration 001 creates its row, so it isn't a CSV). The CLI's `restore` with no file downloads `LATEST_URL` (the `nba-snapshot.zip` attached to the newest GitHub release, so every data release names its file that) and ends by printing the backfill command to top up from the snapshot's season. A new nba table must be added to `TABLES`; a test compares it with the database.

**Migrations.** Numbered plain-SQL files in `migrations/`, applied by `db/migrate.py`. Each file runs in its own transaction and is recorded in `public.schema_migrations`. Never edit an applied migration; add a new numbered file. Column `COMMENT`s are deliberate: they're meant to be fed to the LLM as schema documentation, so keep them accurate and plain.

**Roles** (`002_create_roles.sql`) are NOLOGIN groups. Each environment creates its own login users, so no passwords live in migrations.
- `nba_reader`: SELECT only on `nba`. All LLM-generated SQL must run as a member of this role.
- `nba_ingest`: read and write rows, but no DDL or TRUNCATE.
- `nba_api` (`020_app_schema.sql`): read and write rows in the `app` schema (the web API's rate-limit counters and answer cache) and read `nba.meta`, nothing else in `nba`. `nba_reader` has no access to `app`.

On Neon, the login users are `nba_app_reader` and `nba_app_api` (the local names too), made by `db/app_logins.py`: each run gives both a new random password (`secrets.token_urlsafe`) and saves their connection strings as SecureString parameters `/nba-query-app/READER_DATABASE_URL` and `/nba-query-app/API_DATABASE_URL`, plus `/nba-query-app/VISITOR_HASH_KEY` if missing. Values reach the `aws` command through a temporary file in a private folder (the CLI won't read `--cli-input-json` from stdin), never a command line, and nothing prints them. `GEMINI_API_KEY` is added by hand. Tests pass their own login names, since logins are server-wide and would otherwise reset the local ones' passwords.

Consequences of this setup:
- `TEMPORARY` is revoked from PUBLIC. No role except the admin can create temp tables, which rules out COPY-into-temp-table loading for `nba_ingest`.
- `ALTER ROLE … SET` (e.g. `statement_timeout`) isn't inherited through group membership. Set it on the login user or per transaction.
- `nba_reader` can still read `pg_catalog`, which every role can by default. The SQL safety checker blocks system catalogs.

**Tests.**
- The `test_db_url` and `db` fixtures in `tests/conftest.py` create a fresh, uniquely named database per test and drop it afterwards.
- `connect_as("nba_reader" | "nba_ingest")` creates a temporary login user in that role, to test real permissions.
- Normalizer and loader tests use `tests/fixtures/leaguegamelog_2026-27_two_games.json` (two real games).
- The season date logic is `seasons.season_for_date`. The season flips in October, and July-September counts as the season just ended. Dates follow the NBA's calendar, US Eastern time: game dates are as NBA.com lists them (the day played in the US), and `seasons.nba_today()` is today in New York whatever the machine's clock says (Perth at home, UTC on AWS). Use it, not `date.today()`. The `tzdata` package supplies the time-zone data, since AWS may not have it.

## Constraints to keep in mind

- **stats.nba.com blocks cloud IPs**, so ingestion runs from a home machine. cdn.nba.com returned 403 even from home and was dropped. The daily update will be a local scheduled job that re-fetches the current season (two requests: player and team logs), relying on idempotent upserts.
- **Two databases with the same data:** the local Docker one (`DATABASE_URL`) and Neon in Sydney (`NEON_DATABASE_URL`, `--neon`), which the live site uses. Neon was set up from the snapshot on 2026-12-05 (Postgres 18; about 333 MB of the free plan's storage). Its compute sleeps after 5 minutes idle.
- **The Gemini free tier has tight per-minute and daily limits.** Tests must never call the real LLM, so use stubs. The accuracy test runs only when triggered by hand.
- **The LLM doesn't know today's date.** Always pass the current date (US Eastern, `nba_today()`), the current season and `nba.meta.latest_game_date` into the prompt.
- **GitHub Actions:** `astral-sh/setup-uv` no longer publishes moving major tags, so pin an exact version (e.g. `@v10.3.3`); the other actions are pinned exactly too. CI runs only on pushes to `main` and on pull requests; its `deploy` job runs only on pushes to `main`, after `checks`. So merging is deploying: on "merge", also confirm the deploy job passes (it ends by calling the live `/api/info`).

## Working agreement with the user

- The user reviews every change **commit by commit** in VS Code's Source Control Graph. Work on one branch per feature or plan step, with small focused commits, each passing lint and tests on its own.
- **Keep branches local until the user says "merge".** Don't push or open a PR before that.
  - Before asking for review, run what CI runs, locally: `ruff check`, `ruff format --check`, and the full test suite against Postgres, for each commit on its own.
  - On "merge": push the branch, open a PR (`gh pr create`), wait for CI to pass, then `gh pr merge --merge --delete-branch`, pull `main`, and confirm CI passes on `main`.
  - If CI fails at that point, stop and show the user the fix before merging.
- **Never read or edit `.env`.** It holds the user's private settings and Gemini key. When a setting is added or changed, update `.env.example` (and the README), then tell the user the exact line to add to their `.env` and where it goes.
- Explain things in plain language and define infrastructure, AWS and database jargon. The user isn't familiar with many of these terms.
- **Keep docs and comments in sync with the code, in the same commit as the change that affects them.** That covers:
  - `README.md` (commands, layout)
  - `docs/PLAN.md` (progress table, changed decisions)
  - this file (commands, architecture, constraints)
  - `spikes/FINDINGS.md`
  - module and function docstrings
  - inline comments
  - SQL column `COMMENT`s, which are fed to the LLM

  A stale comment is a bug, so fix it when you see one. Before asking for review, check that nothing in the diff contradicts these files.
- **Check whole sections, not just lines that name what changed.** A change in behaviour can leave a description elsewhere wrong without mentioning any changed name, so reread the sections that describe the affected behaviour. In particular:
  - a change to how a question is answered: `docs/PLAN.md` "What happens when someone asks a question", the Architecture section here, and the README;
  - a new command, setting or setup step: the README's "Getting started", which must stay a working start-to-finish path on a new machine, plus `.env.example` and the Commands section here;
  - a changed count or figure (questions, retries, calls per question, row counts): search the docs for the old number.
