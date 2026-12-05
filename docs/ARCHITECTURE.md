# Architecture

How the app works, as built. It's written for a reader new to the project:
`docs/PLAN.md` has the build plan and the reasons behind each decision,
`docs/SCHEMA.md` the tables, and `spikes/FINDINGS.md` what the experiments found.

## The pieces

```
Visitor's browser: the webpage (web/: HTML, CSS, JavaScript)
   │  POST /api/ask {"question": "..."}
   ▼
Web API (FastAPI, src/nba_query_app/api/)
   ├─ limits.py   questions per visitor per hour, and per day sent to the AI
   ├─ cache.py    saved answers, reused until the data or the day changes
   └─ Answerer (query/ask.py)
        ├─ prompt.py     instructions for the AI, built from the database itself
        ├─ llm/          Gemini over its REST API, with retries and a backup model
        ├─ safety.py     checks the AI's SQL before it runs
        ├─ run.py        runs it as a read-only database user
        ├─ recorded.py   notes stats that weren't recorded in every game
        └─ grounding.py  checks every figure in the answer comes from the rows
   │
   ▼
Postgres
   ├─ nba schema   the stats (games, box scores, players, views)
   └─ app schema   the API's rate-limit counters and saved answers

On a home PC, daily: stats.nba.com ──► ingest/ (download, clean up, load) ──► nba schema
                     (Windows scheduled task; a Windows notification if it needs a look)
```

It runs locally (Postgres in Docker, with the API serving the webpage too) and on
AWS, all in Sydney (`template.yaml`): CloudFront serves the webpage from a private
S3 bucket and sends `/api/...` to AWS Lambda (`api/lambda_handler.py`) at the
function's own web address (its function URL), signing each request so that AWS
refuses anyone else; the data is on Neon. The Lambda reads its secrets from SSM
Parameter Store and logs to CloudWatch. Every merge to `main` is tested and then
deployed by GitHub Actions, which signs in to AWS with a short-lived token (OIDC)
as a role that can only update this app (`deploy/github-deploy-roles.yaml`).

## A question, start to finish

1. **Limits** (`api/limits.py`). Each visitor (their IP address, or its /64 block for
   IPv6, stored only as a keyed hash; on AWS, the address CloudFront reports, since
   every request arrives from CloudFront) gets 10 questions an hour, saved answers
   included. Over that: HTTP 429 and how many seconds to wait.
2. **Saved answer** (`api/cache.py`). The same question, ignoring case, accents and
   end punctuation, asked earlier the same day with the same data, is answered from
   the saved copy at once, with no AI calls. "The same data" means the same
   `nba.meta.data_version`, which goes up only when a load changes something.
3. **Daily limit.** At most 150 questions a day go to the AI, for everyone together,
   so the free Gemini allowance is never used up. The day is Pacific time, when
   Gemini's allowance resets. Over it: HTTP 503, but saved answers still work.
4. **Instructions** (`query/prompt.py`). The AI gets rules, basketball definitions and
   five worked examples, then every table and column with its description, read from
   the database's own column comments (so they can't drift from the real tables),
   and when each stat was first fully recorded. With the question come today's date
   (US Eastern), the current season and the newest game in the data, since the
   model doesn't know the date.
5. **AI call 1** returns `{answerable, reason, sql}` in a fixed JSON shape. Not
   answerable (salaries, blocks in 1965) means a polite refusal.
6. **Safety check and run** (see below). If the query fails, or a player name it
   searched for matches nobody (a misspelling, "Alan Iversen"), the query and the
   reason go back to the AI once to fix.
7. **Recording note** (`query/recorded.py`). If the rows count a stat that wasn't
   recorded in every game they cover (Magic Johnson's steals before 1983-84), the
   code adds a sentence saying so. Decided in code, because the AI added it where it
   didn't apply.
8. **AI call 2** phrases a short answer from the result rows only. The code checks
   every number in it against what the AI was shown (`query/grounding.py`); if one
   isn't there, one retry naming it, then the visitor gets the rows with a plain
   message instead of a made-up figure.
9. **Reply.** The webpage shows the answer, the results table and the SQL (behind a
   "Show SQL" toggle), inserted as plain text so nothing in them can run as code. It's
   JSON with `status` (`answered`, `refused`, `failed`, `limited`),
   `text` (fit to show a visitor), the SQL, columns and rows. Answers and refusals
   are saved for the next asker. A failure's technical detail goes to the log, not
   the page. Each question also logs one line with its AI calls, tokens, time and
   what it would cost with billing on (about $0.002; $0 on the free tier).

So a new question takes two AI calls (three if the query is repaired, one more if
the answer is retried), and a repeated one takes none. All of a question's AI
calls share a 25-second budget, counted from when the request arrives, under the
30 seconds CloudFront waits for the API.

## Safety: why the AI's SQL can't do harm

The AI writes SQL that the app runs, so it's treated as untrusted. Several
independent layers each stop it on their own:

1. **The checker** (`query/safety.py`) parses the SQL (with sqlglot) and refuses
   anything not on its allowlists: exactly one SELECT, only the `nba` tables and
   views, only listed functions, no system tables, no writes hidden inside a WITH.
2. **A read-only user.** The query runs as a login in the `nba_reader` role, which
   can only SELECT from `nba` and can't see `app`. The runner refuses to start if
   its user could write to any table, so a setup mistake fails loudly.
3. **A read-only transaction** with a 5-second time limit, so even a missed write
   is refused by Postgres and a runaway query is stopped.
4. **A cursor** (Postgres hands over rows a batch at a time): it only accepts a
   single SELECT, and only the first 100 rows are fetched.

Tests run SQL straight through layers 2-4, skipping the checker, to prove they hold
by themselves. The API's own records are written by a separate login (role
`nba_api`) that can't touch the stats, so the AI's SQL never runs as a user that
can write anything.

What the AI says is checked too: it sees only the result rows when phrasing the
answer, every figure must come from them, and the "not recorded" note is the
code's, not the AI's.

## The data

- **Source:** stats.nba.com only, whose `LeagueGameLog` returns a whole season in one
  request (player rows and team rows). The full history, 1946-47 to today, takes
  about 340 requests. It blocks cloud servers, so downloads run from a home machine.
- **Scope:** official, competitive games only: regular season, NBA Cup final,
  play-in and playoffs. Exhibitions (All-Star, preseason) are excluded.
- **Clean-up** (`ingest/normalize.py`, pure code with no network or database): the
  team log decides home/away and who won; unrecorded stats are NULL, never 0; ghost
  duplicate rows are dropped; names are stored without accents. Each rule counts
  how often it fired, and bad input stops the load rather than loading part of it.
- **Derived from the games, never typed in:** playoff rounds and series (from who
  played whom), NBA Cup rounds, season totals (a view), and when each stat started
  being recorded (`nba.stat_tracked_since`), which drives the AI's refusals and the
  recording note.
- **Loading** (`ingest/load.py`) is an upsert (insert, or update if it exists) that
  changes only rows that differ, so reloading a season is safe and
  `nba.meta.data_version` goes up only when something really changed.
- **Data-quality checks** (`quality.py`) report impossible values, totals that
  don't add up, and mismatches with well-known official figures (Kareem's 38,387
  points), with known exceptions listed and explained.
- **Snapshots** (`db/snapshot.py`): every row in one 26 MB zip, published as a
  GitHub release, which the daily update replaces whenever the data changed
  (`db/publish.py`). A new database (local or Neon) restores it in about a minute, then
  the backfill adds the games since, so setting up never depends on downloading 80
  seasons from stats.nba.com. A full rebuild from stats.nba.com reproduced the
  database row for row.
- **Daily update** (`ingest/update.py`): every day (4 pm Perth time) and at each sign-in, a
  Windows scheduled task on a home PC downloads the current season once and loads it into Neon (and the local
  database), adds new players, re-checks a thirtieth of the season's birth dates,
  runs the quality checks and, after a clean run, publishes a fresh snapshot: once a day from 4 pm Perth, never earlier (other runs
  stop at once), so a night is never half loaded. Nothing is loaded unless every download worked. It's
  silent on a normal day and shows a Windows notification when something needs a
  person (after one retry an hour later, if NBA.com or Neon wasn't answering). New data raises the data version, so saved answers renew themselves.

## Key decisions

| Decision | Why |
|---|---|
| The AI writes SQL; the answer comes from the rows | Answers come from real data, not the model's memory, and can be checked. |
| Two AI calls (write SQL, then phrase) rather than an agent loop | Fewer calls on a tight free tier; the accuracy test (40/40) didn't need more. The `Answerer` interface lets an agent replace it later. |
| Safety in layers, including the database's own permissions | A gap in the parser can't become a write or a runaway query. |
| The AI matches player names itself, with "contains", returning every match | The database, not the model's memory, decides who exists; namesakes are never added together. Misspellings are fixed by one retry once a search finds nobody. |
| Unrecorded stats are NULL, and coverage is computed from the data | Early seasons never look like zeros, and refusals follow the real data. |
| Instructions built from the database's column comments | The AI's picture of the tables can't drift from the real ones. |
| Limits and saved answers in Postgres, in their own schema and login | No extra service; the stats stay read-only to everything the API does. |
| Saved answers keyed on the data version and the date | Nothing to clear by hand; "this season" can't go stale. |
| Accuracy tested on the live data against hand-checked SQL | Answers never go stale, and "this season" questions work. |
| Gemini free tier, `gemini-3.1-flash-lite` with a backup model | The cheapest model that did the job in testing; overloads are usually per model. |
| Dates on the NBA's calendar (US Eastern) | Game dates are as NBA.com lists them, whatever the server's time zone. |
| Lambda behind CloudFront through its function URL, not API Gateway | Free for good (API Gateway's allowance ends after 12 months), and AWS refuses any request CloudFront didn't sign. |
| Everything in Sydney: AWS and Neon | Visitors are mostly in Australia, and a question makes several database round trips, so the API sits next to the data. |
| Secrets in SSM Parameter Store, deploys signed in with OIDC | No password or key in the code, the template or GitHub. |
