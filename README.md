# NBA Query App

Ask questions about NBA player stats in plain English. An LLM turns the question
into SQL, the SQL is safety-checked and run against a Postgres database of real
NBA data, and the answer comes from the query results.

**Try it: https://d26a3381d7eiyo.cloudfront.net** (each visitor can ask 10 questions
an hour).

The data covers every official game since 1946-47 (regular season, play-in, playoffs
and the NBA Cup final), about 1.5 million player box-score rows, with player
details such as position, height, college and draft. The site runs on AWS (Lambda
and CloudFront, in Sydney) with the database on Neon, at no monthly cost, and every
merge to `main` is tested and deployed automatically. New games are added every
afternoon, Perth time, by a scheduled update.

## How it works

A question takes two AI calls: one writes the SQL, the other words the answer from
the rows that came back. Everything in between is ordinary code, so the answer can
only use what the database returned.

```mermaid
flowchart TD
    Q["A question from the webpage"] --> L{"Asked earlier today?"}
    L -- "yes: the saved answer, no AI calls" --> A
    L -- "new question" --> W["Gemini writes SQL, or says it can't be answered"]
    W --> C["The safety checker reads the SQL"]
    C --> R["Run as a read-only user:<br/>read-only transaction, 5 s, 100 rows"]
    R -- "an error, or a name that matches nobody" --> F["Gemini fixes the query, once"]
    F --> C
    R --> P["Gemini words the answer from the rows only"]
    P --> G["Every figure in it is checked against the rows"]
    G --> A["The answer, the results table and the SQL"]
    D[("Postgres: 1.5M box-score rows, 1946-47 to today")] --- R
    N["stats.nba.com"] -- "daily update, from a home PC" --> D
```

Where it runs, all in Sydney:

```mermaid
flowchart LR
    B["Browser"] --> CF["CloudFront"]
    CF -- "the webpage" --> S3["S3 bucket (private)"]
    CF -- "/api/..., signed by CloudFront" --> F["Lambda: the FastAPI app"]
    F --> DB[("Neon Postgres")]
    F --> AI["Gemini API"]
    F --> SSM["SSM Parameter Store: passwords and keys"]
```

The AI is given each table and column as described in the database itself, today's
date and the newest game, since it knows neither. It searches for players by part of
a name ("contains"), so the database, not the model's memory, decides who exists.
Some stats weren't recorded in early seasons (no blocks before 1973-74), so missing
values are stored as empty, never 0. The app works out from the data when each stat
started being recorded: it refuses questions about earlier years, and adds a note
when a total leaves out games without the stat. The full path of a question is in
`docs/ARCHITECTURE.md`; the build plan, with the decisions and trade-offs behind it,
in `docs/PLAN.md`.

## Safety

The app runs SQL written by an AI, so that SQL is treated as untrusted. Four layers
each stop it on their own:

1. **A checker** (`src/nba_query_app/query/safety.py`) parses the SQL into a tree
   and refuses anything not on its allowlists: exactly one SELECT, only the stats
   tables, only listed functions (no `pg_sleep`, no system tables), and no write
   hidden inside it.
2. **A read-only database user.** The query runs as a login that can only read the
   stats. The code refuses to run it at all if its login could write anything, so
   a setup mistake fails loudly.
3. **A read-only transaction with a 5-second limit,** so Postgres itself refuses
   any write the checker missed and stops a query that runs too long.
4. **A row cap.** Only the first 100 rows ever leave the database.

Tests send harmful SQL straight to layers 2 to 4, skipping the checker, to show
they hold on their own. The API's own records (visitor limits, saved answers) are
written by a separate login that can't touch the stats.

The answer is checked too. The AI sees only the result rows when it words the
answer, and code checks that every figure in it matches one in the rows; a
made-up number gets one retry, then the visitor sees the rows with a plain message
instead. Everything shown on the page is inserted as text, never as HTML, so
nothing in a question or answer can run as code. Each visitor gets 10 questions an
hour, and the site sends at most 150 new questions a day to the AI.

## Accuracy

An accuracy test (`src/nba_query_app/accuracy_cases.py`) asks the live app 40
questions: 33 with a hand-checked SQL query, and 7 it should refuse, such as a
salary, a prediction, blocks from before they were recorded, and a request to delete
data. Both queries run against the real database each time, so the expected answers
never go out of date. A question passes when the app's rows hold the right values
and its plain-English answer states them.

**Score: 40/40** (December 2026). The first run scored 33/39 (a 40th question was added later). Its
failures were wrong queries: empty values sorted first, the playoffs counted in a
regular-season question, a 0 instead of a refusal. Each was fixed with a rule in
the AI's instructions, or for one, by moving the decision into code. Those fixes
were made after seeing the questions, so a new question will do somewhat worse than
40/40, and the score is one run of a model that varies a little. The details are in
`spikes/FINDINGS.md`.

## Cost

| | Per new question | Per month |
|---|---|---|
| Gemini (`gemini-3.1-flash-lite`, free tier) | $0 (about $0.002 at paid rates) | $0 |
| AWS (Lambda, CloudFront, S3, SSM, CloudWatch) | $0 | $0: within the free allowances |
| Neon Postgres (free plan: 333 MB of its 1 GB) | $0 | $0 |

A new question takes two AI calls (about 6,000 input tokens), three if the query
needed fixing. A question asked again the same day is answered from the saved copy
with no AI calls (until new games are loaded). The daily limit of 150 new questions
keeps the site inside Gemini's free allowance, and an AWS budget sends an alert at
the first cent spent.
Each question logs its tokens and what it would have cost with billing on, so the
paid-rate figure comes from real usage: the 40-question accuracy test came to $0.08.

---

The rest of this file is for running it yourself.

## Getting started

It runs on macOS, Linux and Windows. You need [uv](https://docs.astral.sh/uv/)
(Python tooling), Docker (Docker Desktop on macOS or Windows, Docker Engine or
Docker Desktop on Linux) and a Google account for the free Gemini key. The commands
are for a macOS or Linux terminal; on Windows, run them in WSL (Linux inside
Windows). From the project folder:

**1. Install, and start the database.**

```bash
uv sync                      # create .venv and install dependencies
cp .env.example .env         # local settings (git-ignored)
docker compose up -d         # start local Postgres on localhost:5432
uv run --env-file .env python -m nba_query_app.db.migrate   # create the tables

# once: the read-only login AI-written SQL runs as (READER_DATABASE_URL in .env)
docker compose exec db psql -U nba -c \
  "CREATE ROLE nba_app_reader LOGIN PASSWORD 'reader_local_dev' IN ROLE nba_reader"
# once: the web API's login for its rate limits and saved answers (API_DATABASE_URL)
docker compose exec db psql -U nba -c \
  "CREATE ROLE nba_app_api LOGIN PASSWORD 'api_local_dev' IN ROLE nba_api"
```

The database lives in Docker and runs only while its container is up: after a
restart, start Docker Desktop and run `docker compose up -d` again. The data is kept.

**2. Load the NBA data.** First the published snapshot: every game from 1946-47 to
the day it was made, with player details, downloaded from this repository's latest
GitHub release (about 26 MB) and loaded in about a minute:

```bash
uv run --env-file .env python -m nba_query_app.db.snapshot restore
```

It ends by printing the command that adds the games played since, from
stats.nba.com, such as:

```bash
uv run --env-file .env python -m nba_query_app.ingest.backfill --from 2026-27
```

That takes a minute or two and needs a home internet connection (stats.nba.com
blocks cloud servers). If it fails, everything up to the snapshot's date is still
there; run it again later. To build all the data from stats.nba.com yourself
instead, see "Rebuilding the data from scratch" below.

**3. Get a Gemini API key.** Sign in at [Google AI Studio](https://aistudio.google.com),
choose **Get API key**, then **Create API key**, and paste it into `.env` after
`GEMINI_API_KEY=`. Don't set up billing on the Google project: without it the key
can only use the free tier, so it can't cost anything. Keep the key private: `.env`
is git-ignored, so it never goes to GitHub.

**4. Ask a question.**

```bash
uv run --env-file .env python -m nba_query_app.ask "Who scored the most points in 2025-26?"
```

Or in the browser: run `uv run --env-file .env python -m nba_query_app.api` and open
http://127.0.0.1:8000.

## Development

```bash
uv run ruff check .                  # lint
uv run ruff format .                 # auto-format
uv run --env-file .env pytest        # all tests (database tests need Postgres running)
```

Tests never call the real AI, and each database test gets its own empty database,
so they don't touch your data.

## Keeping the data up to date

A whole season is two requests (player and team logs). Reruns are safe: unchanged
rows are skipped.

**The daily update** brings the current season up to date on Neon (the live site's
database) and, if its container is running, the local database, from one download:

```bash
uv run --env-file .env python -m nba_query_app.ingest.update   # about a minute
```

It also adds new players' details, re-checks a thirtieth of the season's birth dates
each day (NBA.com sometimes corrects one), and runs the data-quality report. After a
run with no problems that changed the local database, it publishes a new data
snapshot (see "Publishing a snapshot" below); `--no-publish` skips that. It's quiet
on a normal day. If something needs a person (a download or load failed, Neon
couldn't be reached, the report found something not already explained, or
publishing failed), it shows a Windows notification and exits with status 1. Nothing is loaded unless
every download worked. When run by the schedule, a problem that may clear up by
itself (NBA.com or Neon not answering) gets one more try an hour later, and only
notifies if that fails too.

To run it every day (Windows with WSL; stats.nba.com blocks cloud servers, so it
runs on a home PC):

```bash
scripts/schedule_update.sh            # a Windows scheduled task: daily, and at sign-in
scripts/schedule_update.sh --at 17:30 # the same, at a local time you choose
scripts/schedule_update.sh --remove   # delete it
uv run python -m nba_query_app.notify # check notifications reach you
```

The task runs `scripts/daily_update.sh` hidden, as you, while you're signed in to
Windows: daily at 4 pm Perth time, a couple of hours after the last US games end
all year (3 or 4 am in New York; the script converts it to your PC's time zone),
and 5 minutes after each sign-in, so the data catches up whenever the PC is on. If
the PC is off or asleep at the daily time, it runs as soon as it's back, and a day
missed is caught up by the next run (each run fetches the whole season).

It updates once a day, from 4 pm Perth, and never earlier in the day, even after a
missed day: the night's games may still be in progress, and half a night would be
out of date within hours. So a sign-in before 4 pm, or after that day's update has
worked, stops at once, with no requests to NBA.com. A missed day is caught up by the
next update. The time of the last update that loaded the live site's data is kept in
`logs/last-update.txt`. Run by hand, the update always runs. Perth has no daylight saving; on a PC whose time zone has it, the
run moves by an hour when the clocks change (run the script again to re-sync).

If Docker Desktop is running, the script starts the local database's container
when it isn't already up, and stops it again afterwards. If Docker Desktop isn't
running, only the local database is skipped. Its output goes to
`logs/daily-update.log` (the last 5,000 lines); Windows' Task Scheduler app shows
when it last ran and its result.

The same commands work on Neon, the hosted database the live site uses: set
`NEON_DATABASE_URL` in `.env` (see `.env.example`) and add `--neon`, e.g.
`backfill --from 2026-27 --neon`. A new Neon database is set up with `migrate --neon`
then `snapshot restore --neon`. Then `python -m nba_query_app.db.app_logins` creates
the web app's two logins on it (read-only for the AI's SQL, and the API's own), with
random passwords it saves straight to AWS SSM Parameter Store, where the live site
reads them; nothing prints them. It also saves a random `VISITOR_HASH_KEY` there.
Running it again changes both passwords; the live site picks up the new ones by
itself (it reads Parameter Store again when it can't connect).
The Gemini key goes into Parameter Store by hand, as `/nba-query-app/GEMINI_API_KEY`
(type SecureString).

```bash
uv run --env-file .env python -m nba_query_app.ingest.backfill --from 2026-27  # just the current season
uv run --env-file .env python -m nba_query_app.ingest.backfill --help          # all options
uv run --env-file .env python -m nba_query_app.ingest.player_details           # player details only
uv run --env-file .env python -m nba_query_app.quality                         # data-quality report
```

The backfill ends by refreshing player details (after the first time, only new
players are looked up), then prints the data-quality report. The report flags
impossible or suspicious data (e.g. a team whose player minutes don't add up) for a
person to look at; it never blocks a load.

## Rebuilding the data from scratch

To build the whole history from stats.nba.com instead of the snapshot, run the
backfill on a migrated, empty database, from a home internet connection:

```bash
uv run --env-file .env python -m nba_query_app.ingest.backfill
```

The games from 1946-47 to today take about 10 minutes. Then it fetches player
details, which take about 2 hours the first time (birth dates need one request per
player). Questions work as soon as the games are in; only age questions need the
birth dates. If you stop it during player details, carry on later with
`python -m nba_query_app.ingest.player_details` (with the same `uv run --env-file .env`
in front), which picks up where it stopped.

**Publishing a snapshot** (for maintainers). The daily update does this by itself
after a clean run, whenever the local database's data changed since the last one
published (kept in `logs/last-published.txt`): it exports the local database, not
Neon's (an export reads about 300 MB, and Neon's free plan allows 5 GB of data
transfer a month, past which it pauses the database), and
creates a GitHub release named after the newest game, such as `data-2026-12-04`
("NBA data up to 2026-12-04"), which becomes the "latest" that `restore` downloads.
Then it deletes the older data release, so there's always exactly one. It needs the
[GitHub CLI](https://cli.github.com/) signed in (`gh auth login`) as someone who can
create releases in the repository. To publish by hand, or only write the zip
(`nba-snapshot.zip`, git-ignored) without publishing:

```bash
uv run --env-file .env python -m nba_query_app.db.publish
uv run --env-file .env python -m nba_query_app.db.snapshot export
```

The snapshot holds rows only, never table definitions (those come from the
migrations), plus `manifest.json` saying which migration it was taken at. `restore`
refuses a database without that migration, or one that already has NBA data.

## Looking at the database yourself

Log in as the read-only user, so nothing you do can change the data:

| Setting | Value |
|---|---|
| Host, port | `localhost`, `5432` |
| Database | `nba` |
| User, password | `nba_app_reader`, `reader_local_dev` |

These are local-only passwords: the database accepts connections from this computer
only. The admin login is `nba` / `nba_local_dev`.

- **In VS Code:** install the **PostgreSQL** extension by Microsoft, click its
  elephant icon, choose **Add Connection** and enter the settings above (password
  authentication). Expand **Databases → nba → Schemas → nba** to browse the tables
  and views; right-click the database for **New Query** to run your own SQL.
- **In the terminal:** `docker compose exec db psql -U nba` opens a SQL prompt
  (`\dt nba.*` lists the tables, `\d nba.games` shows a table's columns, `\q`
  quits).

`docs/SCHEMA.md` explains every table and column in plain language.

## Asking questions

From the command line, against the real AI and the local database. Needs
`GEMINI_API_KEY` and `READER_DATABASE_URL` in `.env`. Each question usually takes
two AI calls from the Gemini free allowance (about 500 a day, so roughly 200
questions), one more when a query is repaired or an answer retried, plus retries
when Gemini is overloaded (trying a backup model, `GEMINI_FALLBACK_MODEL`, as well).

```bash
uv run --env-file .env python -m nba_query_app.ask "Who scored the most points in 2025-26?"
```

It prints the answer, then the SQL the AI wrote, the result rows, and the AI calls,
tokens and time used, with what it would cost if billing were on.

### In the browser

```bash
uv run --env-file .env python -m nba_query_app.api     # serves http://127.0.0.1:8000
```

Then open http://127.0.0.1:8000 (on Windows, in your normal browser: WSL passes it
through). Also needs `API_DATABASE_URL` and `VISITOR_HASH_KEY` (the secret key for
hashing visitors' IP addresses; any long random text) in `.env`.

The page (`web/`: plain HTML, CSS and JavaScript, no framework) has the question
box, example questions, the answer with the results table under it, and the SQL
behind a "Show SQL" toggle. Refusals, limits and errors get a plain message. A note
in the footer tells visitors that questions go to Google's Gemini, and Google may
use them. Questions asked in a browser tab are listed under the answer ("Asked in
this tab", kept in the browser only, until the tab closes): clicking one, or using
Back and Forward, shows its answer again without asking again. Clear wipes the list and the page. A link like
`http://127.0.0.1:8000/?q=Who+won+the+1998+NBA+championship` asks that question
when opened; refreshing the page then starts clean.

### Web API

What the page uses, served by the same command:

```bash
curl -X POST localhost:8000/api/ask -H 'content-type: application/json' \
  -d '{"question": "Who scored the most points in 2025-26?"}'
curl localhost:8000/api/info     # newest game in the data, today, the season
```

`/api/ask` replies with JSON: `status` (`answered`, `refused`, `failed` or `limited`),
`text` (the answer, or a message fit to show a visitor), `sql`, `columns`, `rows`,
`truncated` and `cached`. Limits, both settings in `.env`:
- `QUESTIONS_PER_VISITOR_PER_HOUR` (default 10) per visitor (IP address, or its /64
  block for IPv6; only a keyed hash is stored; on AWS, the address CloudFront
  reports, since every request comes from CloudFront), cached answers included.
  Over it: HTTP 429 with `Retry-After` (seconds to wait).
- `AI_QUESTIONS_PER_DAY` (default 150) for everyone together, counting only
  questions that go to the AI; the day is Pacific time, when Gemini's allowance
  resets. Over it: HTTP 503, while already-saved answers still work.

A question asked again (ignoring case, accents and end punctuation) is answered
from the saved copy, with no AI calls, until new data is loaded or the day changes.

### Accuracy test

40 questions: 33 with known right answers and 7 the app should refuse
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
- `app` schema: the web API's own records, `rate_limits` (questions per visitor per
  hour, and AI-answered questions per day) and `answer_cache` (saved answers, reused
  until the data or the date changes). Not part of what the AI can query.
- Roles (permission groups, no passwords):
  - `nba_reader`: read-only. All LLM-written SQL runs as a member of this role.
  - `nba_ingest`: can load data, but not change table structure.
  - `nba_api`: reads and writes the `app` schema and reads `nba.meta`; nothing else.

  Each environment creates its own login users and grants them one of these.

## Deploying to AWS

The live site runs in AWS's Sydney region: the webpage in a private S3 bucket and
the web API on Lambda, both behind one CloudFront address, with the data on Neon.
`template.yaml` describes every AWS piece (SAM, "infrastructure as code").

One-time setup, besides the AWS and Neon accounts:
1. Sign the `aws` and `sam` commands in to your AWS account, e.g.
   `aws login --region ap-southeast-2` (temporary credentials, no stored keys).
2. Neon: set `NEON_DATABASE_URL` in `.env`, then run `migrate --neon`,
   `snapshot restore --neon` and `db.app_logins` (see "Keeping the data up to
   date"), and add the Gemini key to Parameter Store as `/nba-query-app/GEMINI_API_KEY`.

Then deploy by hand the first time:

```bash
scripts/deploy.sh --preview   # show what would change, change nothing
scripts/deploy.sh             # build the Lambda package, deploy, upload the webpage
```

It prints the site's address and checks the live API answers. A first deploy takes
about 10 minutes (mostly CloudFront); later ones under a minute.

**After that, every merge to `main` deploys itself:** GitHub Actions runs the checks,
then, if they pass, the same `scripts/deploy.sh`. It signs in to AWS with a
short-lived token from GitHub (OIDC), so no AWS password or key is stored in
GitHub. Setting that up, once:

```bash
aws cloudformation deploy --stack-name nba-query-app-github --capabilities CAPABILITY_NAMED_IAM \
  --template-file deploy/github-deploy-roles.yaml
```

then set the two role addresses it outputs as the repository variables
`AWS_DEPLOY_ROLE_ARN` and `CLOUDFORMATION_ROLE_ARN` (`gh variable set ...`), and
create a GitHub environment called `production` that only `main` may deploy to.
The deploy role can only update this app's stack, upload the code and the
webpage, and clear CloudFront's cache; CloudFormation makes the changes with its
own role, which may manage only the kinds of things in `template.yaml`.

The Lambda's logs (one line per request, and one per question with its tokens and
cost) are in CloudWatch:

```bash
aws logs tail /aws/lambda/nba-query-app-api --since 1h --follow
```

Costs: Lambda, CloudFront, CloudWatch Logs, SSM Parameter Store and the key that
encrypts the secrets all stay within AWS's always-free allowances at this site's
traffic; S3 holds a few megabytes (fractions of a cent a month). There's no API
Gateway (it's free for 12 months only): CloudFront calls the Lambda's own address,
signing each request, and AWS refuses any request it didn't sign.

## Project layout

```
src/nba_query_app/   application code (db/: migrations runner, data snapshots and publishing them,
                     ingest/: NBA data loading,
                     quality.py: data-quality checks,
                     names.py: player names stored without accents,
                     terminal.py: command-line output that never lags behind,
                     notify.py: Windows notifications for the daily update,
                     query/: SQL safety checker, read-only query runner, the AI's
                     instructions, the question-answering flow and its checks,
                     llm/: AI model interface, Gemini client, retries and backup model,
                     cost estimates,
                     api/: the web API (FastAPI), its per-visitor and daily limits
                     and saved answers, and its AWS Lambda entry point,
                     ask.py: ask a question from the command line,
                     accuracy.py, accuracy_cases.py: the accuracy test)
web/                 the webpage (HTML, CSS, JavaScript; no framework)
template.yaml        every AWS piece (SAM); samconfig.toml: deploy settings
deploy/              the roles GitHub Actions deploys with (set up once)
scripts/             build_lambda.sh (the Lambda package), deploy.sh, the daily
                     update's daily_update.sh and schedule_update.sh
migrations/          database schema changes (numbered SQL files)
tests/               automated tests
docs/ARCHITECTURE.md how it works: a question's path, the safety layers, the data
docs/PLAN.md         the build plan, decisions and progress
docs/SCHEMA.md       every table, view and column in plain language
spikes/              throwaway experiments and their findings (see spikes/FINDINGS.md)
```
