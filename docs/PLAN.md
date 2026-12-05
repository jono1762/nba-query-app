# NBA Query App: Plan

A living document: update it whenever a decision changes. It's written in plain
language on purpose.

## What it is
A website where someone types a question like *"Who scored the most points in March 2025?"*. Behind the scenes:
1. An AI model (Google's Gemini) turns the question into a database query (SQL).
2. The code checks that the query is safe, then runs it against a database of NBA stats.
3. The AI turns the result rows into a plain-English answer, and the website shows it with the table underneath. The answer comes from the actual data, not from the AI's memory.

Decisions:
- **Data:** every player's stats for every **official, competitive game**, plus season totals, for the **full history from 1946-47** to today. That means regular season, NBA Cup final (from 2023-24), play-in (from 2019-20) and playoffs. Exhibitions (All-Star, Rising Stars, preseason) are excluded by design. Source: stats.nba.com only. Stats that weren't recorded in early seasons are stored as "not recorded" (NULL), and the AI must refuse or caveat questions about them.
- **AWS setup tool:** AWS SAM.
- **Where it runs:** Sydney, both AWS (`ap-southeast-2`) and Neon (decided 2026-12-05), since the owner and most visitors are in Australia. The Lambda and the database must share a region, because a question makes several database round trips.
- **Frontend:** a plain webpage with no framework.
- **Access:** anyone can use it, with a limit on how often each visitor can ask.

---

## Progress

| Step | What | Status |
|---|---|---|
| 1 | Data-source tests (stats.nba.com, cdn.nba.com) | Done, see `spikes/FINDINGS.md` |
| 2 | Project skeleton, lint, tests, Docker Postgres, CI | Done |
| 3 | Tables and database roles | Done |
| 4 | Convert NBA data into table rows; safe reloads | Done |
| 5 | Full history download (1946-47 on, plus play-in and NBA Cup finals), into the **local database first** | Done: 1.49M rows |
| 6 | NBA Cup round on each game (group / quarterfinal / semifinal / final) | Done |
| 7 | Season totals and data-quality checks | Done, see `spikes/FINDINGS.md` |
| 8 | Team scores and box scores, checked against player rows | Done, see `spikes/FINDINGS.md` |
| 9 | Playoff rounds and series (who won each round, champions) | Done, see `spikes/FINDINGS.md` |
| 10 | Player details (position, height, birth date, draft), then `docs/SCHEMA.md` | Done, see `docs/SCHEMA.md` and `spikes/FINDINGS.md` |
| 11 | SQL safety checker | Done |
| 12 | Connect Gemini (command-line first) | Done: `python -m nba_query_app.ask`, see `spikes/FINDINGS.md` |
| 13 | Retries, refusals, cost logging | Done: retries and backup model, query repair, answer figures checked, usage log |
| 14 | Accuracy test | Done: 40 questions with hand-checked SQL; 40/40 (33/39 on the first run), see `spikes/FINDINGS.md` |
| 15 | Web API, plus `docs/ARCHITECTURE.md` | Done: `POST /api/ask`, `GET /api/info`, limits, saved answers, see `docs/ARCHITECTURE.md` |
| 16 | Webpage | Done: `web/`, served locally with the API |
| 17 | Neon setup and first AWS deploy | Done: live on AWS (Sydney), data on Neon, snapshots published |
| 18 | Automatic deploys | Done: every merge to `main` deploys from GitHub Actions (OIDC, no stored keys) |
| 19 | Daily update | Done: a Windows scheduled task at 4 pm Perth time (converted to the PC's zone) and at sign-in; Windows notification only when something needs a person |
| 20 | Polish | README front page: diagrams, safety, accuracy and cost; a code review's fixes |

---

## Glossary
| Term | What it means here |
|---|---|
| **Lambda** | AWS runs the app's Python code only when a request comes in. It costs nothing when idle, and the free allowance covers a hobby project. |
| **Function URL** | A Lambda function's own web address, at no extra cost. CloudFront sends `/api/...` requests to it. **Origin access control** makes CloudFront sign each request, and AWS refuses any request it didn't sign, so only CloudFront can call the Lambda. |
| **S3** | AWS file storage. It holds the webpage files (HTML/JS). |
| **CloudFront** | AWS's content delivery network. It serves the webpage quickly and sends `/api/...` requests to the backend, so everything sits under one web address. It also tells the backend each visitor's IP address (the `CloudFront-Viewer-Address` header), for the per-visitor limit. |
| **SSM Parameter Store** | A free, secure place in AWS for secrets like the Gemini API key and the database password. They never go into the code or the browser. |
| **SAM** | A config file (YAML) that describes all the AWS pieces, so one command builds them all and the setup is repeatable. This is "infrastructure as code". |
| **Neon** | A free hosted Postgres database. It goes to sleep when unused and wakes in under a second on the next request. |
| **Postgres role** | A database user account with its own permissions. One can only *read*, and AI-written queries run only as that user. |
| **Schema** | A folder inside the database that groups tables. `nba` holds the stats and `app` the app's own bookkeeping. |
| **View** | A saved query that acts like a table. Season totals are calculated from game rows, so the two always agree. |
| **sqlglot** | A Python library that reads a SQL query and breaks it into parts, so it can be checked properly instead of trusted. |
| **FastAPI** | The Python web framework for the backend. **Mangum** is a small adapter that lets the same FastAPI code run on Lambda. |
| **Docker / docker-compose** | Runs Postgres on a local machine in a container, so local setup is a single command. |
| **GitHub Actions** | Runs the checks and tests on every push to `main` and every pull request, and deploys to AWS after every merge to `main`. **OIDC** lets GitHub sign in to AWS without storing an AWS password in GitHub. |
| **Migrations** | Numbered SQL files that create or change the tables, run in order, so every database (local, CI, Neon) ends up identical. |
| **Upsert** | "Insert, or update if it already exists." Loading the same data twice therefore never creates duplicates. |
| **Eval / test set** | Questions whose right answer is already known (40 in the accuracy test). The app is run on them to get a score. |
| **Spike** | A quick throwaway experiment to answer "does this even work?" before building on it. |
| **NAT gateway / WAF / Secrets Manager / API Gateway** | AWS products that would cost money (API Gateway once its 12-month free allowance ends). The plan avoids all four. |

---

## How the pieces connect

```
Visitor's browser
   │
   ▼
CloudFront ──► S3 (the webpage files)
   │
   └─ /api/... ──► function URL (only CloudFront may call it) ──► Lambda (the Python backend)
                                                                    ├─► reads secrets from SSM
                                                                    ├─► asks Gemini to write SQL
                                                                    ├─► runs SQL on Neon Postgres
                                                                    └─► asks Gemini to phrase the answer from the rows

On a home machine:
  one time:   history download ──► stats.nba.com (1946-47 to today) ──► database
  every day:  scheduled update ──► stats.nba.com (current season)    ──► database
```

**Why the downloads run on a home machine:** stats.nba.com blocks cloud servers but allows home internet (tested 2026-12-05: a request from AWS Lambda in Sydney got no reply in 20 s, twice; from home, 0.6 s; see `spikes/FINDINGS.md`). cdn.nba.com was tested as a cloud-friendly alternative, but it refused even home requests (403), so it was dropped. Each daily run re-fetches the whole current season in two requests (player and team logs) and adds only what's new, so missed days catch up automatically.

---

## What happens when someone asks a question
1. **Rate limit check.** Each visitor gets a fixed number of questions per hour (10). Over it, the visitor is told how long to wait.
2. **Cache check.** If the same question (ignoring case, accents and end punctuation) was already asked the same day since the last data update, the saved answer is returned with no AI calls.
   Otherwise there's an overall daily cap on questions sent to the AI (150), so the free Gemini allowance is never used up; saved answers still work past it.
3. **Build the AI instructions.** These include:
   - the table layout, with column descriptions
   - basketball terms ("triple-double")
   - a few example questions with their correct SQL
   - how to match player names: "contains" on the words the question gives, returning every matching player (e.g. "Eddie Johnson" matches two), so the database, not the AI's memory, decides who exists
   - **today's date, the current season ("2026-27"), and the date of the latest game in the database**
4. **Gemini replies in a fixed format:** "can this be answered?", a reason, and the SQL. If the answer is no, the app politely refuses.
5. **Safety check on the SQL.**
   - It must be a single read-only query (SELECT).
   - It may only touch the NBA stats tables, not Postgres's built-in system tables.
   - No dangerous functions.
   - At most 100 rows are returned.
6. **Run it** as the read-only database user, with a 5-second time limit. Even if the safety check missed something, the database itself refuses any writes.
7. **If the query errors,** or a player name it searched for matches nobody (a misspelling), send the reason back to Gemini to fix, once, then give up cleanly.
   If the rows count a stat that wasn't recorded in every game (early seasons), the code adds a note saying so.
8. **Phrase the answer.** A second Gemini call gets the question and the result rows (not the database) and writes a short plain-English answer, using only those rows. If the rows don't answer the question, it says so instead of filling the gap from its own memory. The code checks that every figure in the answer comes from the rows; if one doesn't, the AI gets one retry, then the user gets the rows with a plain message.
9. **Show** the plain-English answer, the results table, and the SQL (behind a "Show SQL" toggle).
10. **Log** each request: question, SQL, success or failure, retries, AI calls and tokens used, estimated cost, and time taken.

So each question takes two AI calls: write the SQL, then phrase the answer (plus one more if the query is repaired, and one if the answer is retried).

---

## Build order (each step is roughly one branch)

**1. Data-source tests.** Done: stats.nba.com returns a whole season in one request and works from home. cdn.nba.com is blocked (403).

**2. Project skeleton.** Code-style checker, test runner, Docker Postgres, GitHub Actions. Done.

**3. Tables and database roles,** with tests proving the read-only user can't change data. Done.

**4. Convert NBA data into rows.** Loading twice changes nothing. Handles neutral-site games and team renames. Done.

**5. Full history download.** Every season from 1946-47 (regular season, NBA Cup final, play-in and playoffs), into the **local database first** (Neon got a copy in step 17). If it's interrupted, just rerun it. Done: 81 seasons in about 5 minutes, with old-data errors cleaned up (see `spikes/FINDINGS.md`). Copying to Neon happens in step 17.

**6. NBA Cup rounds.** Each Cup game is tagged as group, quarterfinal, semifinal or final. Done.

**7. Season totals and data quality.** Done.
- Season-totals view, and spot-checks against well-known real numbers.
- **"Tracked since" table**, calculated from the data rather than typed-in dates (the first season from which every season has the stat in ≥ 98% of rows; 99% was too strict, see `spikes/FINDINGS.md`). It drives the AI's refusals and the "not recorded in every game" note. Coverage ramps up gradually and unevenly, so these are *not* hard database rules.
- **Data-quality checks** (a script that runs after loading, plus tests). They report violations for a person to look at; they don't block the load. They flag:
  - *Impossible values:* 3-pointers before 1979-80 (no 3-point line yet), play-in before 2019-20.
  - *Stats that disappear* after being fully recorded.
  - *Implausible numbers:* a player's points ≠ 2 × (FGM − FG3M) + 3 × FG3M + FTM where all are recorded (FGM includes 3-pointers, so 2-pointers are FGM − FG3M), extreme single-game values.
  - *Team totals that don't add up* within a game: a winner whose player rows add up to fewer points, team minutes well short of the game length (a player row missing, or wrong minutes), and any game without exactly one winner and one loser (also enforced when loading).
  - *Games per team per season*, the closest thing to proof that no games are missing:
    - Count each team's regular-season games and compare with that season's schedule length (82 in modern seasons; it changed over history). In NBA Cup seasons every team should still have exactly 82, with the two finalists also having one "NBA Cup Final" game.
    - Report seasons where teams' counts differ. Some are real: early seasons with uneven schedules, the 2012-13 Celtics–Pacers game cancelled after the Boston Marathon bombing, and the COVID-shortened 2019-20. A small list of known exceptions keeps the report quiet for those, so anything else stands out.
- **Count every time a cleanup rule fires** during loading (attempts made "not recorded", W/L filled in, home/away majority votes, ghost rows dropped), so the totals in `spikes/FINDINGS.md` are exact rather than only the cases that first caused errors.
- If a check finds something, look at the actual rows and decide, as with the old box-score errors in step 5.
- **Decided after the first run** (details in `spikes/FINDINGS.md`):
  - A 0 in minutes means "not recorded" when the team's minutes fall well short of the game length (common before 1985).
  - Players the source lost (e.g. Loy Vaught, Clippers 1990-96: the box score has his line but no player ID) and wrong minutes in some 2005-07 games are documented as known gaps. Repairing them from per-game box scores is possible later.

**8. Team scores and box scores.** Done. Load the source's team-level game log too: one more request per season and season type, giving each team's final score and team box score for every game, back to 1946-47.
- A table with one row per team per game, so the AI can answer questions about final scores, margins and team records, and team totals stay right even in games where the source lost a player row.
- A quality check that each team's player points add up to its score in every game, replacing the weaker "winner scored fewer points" check. Disagreements are reported, not corrected.
- Decided while building it: the team log decides each game's home/away and result, because it's self-consistent and a few old player rows aren't (7 games).

**9. Playoff rounds and series.** Done. Tag each playoff game with its round and series, so the AI can answer "who won the 2016 Finals?" or "teams that came back from 3-1 down".
- Decided: **infer them from who played whom**, counting back from the Finals. Game IDs (and the `CommonPlayoffSeries` endpoint, which is the same data) encode the round reliably only from 2001-02; older IDs are sequential or inconsistent (e.g. the 1975 Finals split across two series IDs). Game IDs and known champions serve as cross-checks.

**10. Player details, then `docs/SCHEMA.md`.** Done. Position, height, birth date and draft year, for questions like "youngest player to score 50" or "best rookie season by a center".
- Decided: the player index gives everything except birth date in one request; birth dates need one request per player, so they are fetched once (about 2 hours) and after that only for new players.
- Out of scope, and the AI should refuse: awards, coaches, arenas, attendance, salaries, injuries, trades, play-by-play. Conferences and standings are possible later (about one request per season).
- Once the tables are final, write **`docs/SCHEMA.md`**: every table and view, what one row means, how they join, the columns in plain language, which stats are missing in early seasons, and the known data gaps. It's the human-readable version of what the AI will be told about the database. A test checks that it mentions every table, view and column, so it can't silently go stale.

**11. SQL safety checker (no AI yet).** Done. Many "try to break it" tests: writes, sneaking in two queries, system tables, slow-down tricks, and so on.
- Decided: the checker uses **allowlists**, not blocklists. Only listed tables (the `nba` ones) and listed functions (everyday sums, averages, rankings, text and date functions) are accepted, so anything unexpected is refused by default. A refusal comes with a reason that can be sent back to the AI.
- Decided: the database guards the query too, so a gap in the checker still can't change data or run long. The query runs as the read-only user, in a read-only transaction, with a 5-second limit, through a "cursor" (Postgres hands over rows a batch at a time, and only accepts a single SELECT there), and only the first 100 rows are fetched. The code refuses to run AI-written SQL as a user that can write, so a setup mistake can't slip through. Tests skip the checker to prove these guards hold on their own.
- Decided: the SQL runs exactly as the AI wrote it, which is also what "Show SQL" will display. (The checking library can rewrite SQL, but it renames some functions, so rewritten SQL could behave differently.)

**12. Connect Gemini.** First test which model is free, its limits, and whether the fixed reply format is reliable (needs the API key). Then build the AI instructions and call Gemini, with a command-line version first.
- Decided: start with the cheapest model that does the job, **`gemini-3.1-flash-lite`** (free: about 500 requests a day, replies in 2-8 seconds), and move up only if the accuracy test shows it isn't good enough. The full Flash models allow only about 20 requests a day on the free tier and take 9-43 seconds, and the Gemini 4 models aren't free at all. Details in `spikes/FINDINGS.md`.
- Decided: Gemini's "structured output" (a JSON format the reply must follow) gives the fixed reply format; every test reply came back valid.
- Decided: the AI is told about the tables from the database's own column descriptions (read when the app starts), so they can't drift from the real tables, plus hand-written rules, basketball definitions and five worked examples, and when each stat was first recorded.
- Decided: player names are stored without accents ("Luka Doncic", not "Luka Dončić"): nobody types them, and the source isn't consistent anyway ("Goran Dragic"). Before this, most models tested searched for "Luka Doncic" and found nothing.
- Decided: the AI matches player names itself with "contains" (`full_name ILIKE '%…%'`), using the words the question gives and rewriting them only for a well-known nickname, so it can't swap in a name it half-remembers. It writes the query before seeing any data, so it can't tell a misspelling from a name it doesn't know: misspellings are left to the step 13 retry, which sends a name search that found nothing back to the AI. The SQL returns every matching player, one row each, so players who share a name are never added together and the database, not the AI's memory, decides who exists. For part of a name ("James") the AI says which player it assumes (one active in the season asked about, otherwise the best known), and the answer leads with him and names the next few; it never refuses because a name is ambiguous, since each question is one request with no follow-up. No player ID numbers in the SQL, so it can't make one up. Looking names up in the code first did no better in testing, so it was removed (`spikes/FINDINGS.md`).
- **Base case:** the AI writes the SQL, the code safety-checks and runs it, and a second AI call phrases the answer from the result rows (see "What happens when someone asks a question").
- Build it behind a small interface (question in, answer, rows, SQL and usage out), so a different strategy can replace it without touching the rest.
- **Not now: an "agent" loop**, where the AI gets a `run_sql` tool and can query several times before answering. It handles multi-step questions better, but multiplies AI calls on a free tier that's already the tightest limit. Revisit only if the accuracy test shows the base case failing on multi-step questions; the interface above makes it a drop-in change (capped at about 4 tool calls and 20 seconds, since API Gateway cuts requests off at 29 seconds).

**13. Retries, refusals, cost logging.** Retry on errors, refuse when needed, log token usage and cost.
- Decided: retries and a backup model (`llm/resilient.py`): the main model, then `gemini-3.5-flash-lite` (its own free allowance), twice round with a 1-second pause, all within 25 seconds per question, counted from when the request arrives, so the web version answers before CloudFront stops waiting for it at 30 seconds. Overloads are usually per model, so the backup often replies when the main one doesn't. In the step 13 check every one of 60 questions got an answer; 9 needed the backup.
- Decided: a query that fails (refused, a database error, a timeout), or whose name search matches no player at all, goes back to the AI once with the reason. Misspellings ("Alan Iversen") are corrected that way, only after the name as typed has been shown to match nobody; a name that exists but found no rows (a retired player "this season") isn't "corrected".
- Decided: the answer's figures are checked in code (`query/grounding.py`): each must come from what the answer step was shown. The model had written Magic Johnson's official career steals (1,724) when the rows said 1,945. One retry, then a plain message with the rows. A rule in the instructions alone didn't hold.
- Questions about stats before they were first recorded are refused ("blocks weren't tracked in 1962-63"). For a stat only partly recorded in the seasons asked about, the total comes from the game rows (the season-totals view leaves out any season with a gap: Kareem's career blocks came out as 1,027 instead of 3,037) and the answer says what was counted. The code decides that note (`query/recorded.py`), not the AI: only when a player in the result has games before the stat was fully recorded that lack it, within the seasons asked about. The AI kept adding it for players like Nikola Jokic, whose seasons were all fully recorded.
- Accents are stripped from the question in the code, so "Dončić" always arrives as "Doncic".
- "Today" in the prompt is US Eastern time (`seasons.nba_today()`), the NBA's calendar, wherever the app runs; game dates stay as NBA.com gives them, and the instructions say they're US dates. The `tzdata` package supplies the time-zone data for AWS.
- Every question logs one line with models, calls, tries, tokens, time and what it would cost with billing on (about $0.002 a question at paid rates; $0 on the free tier).

**14. Accuracy test.**
- About 30 questions with known correct answers, plus about 6 the app *should refuse* (including stats asked about before they were recorded).
- Decided (2026-12-05): each question comes with a hand-checked correct SQL query, and both it and the app run against the real database, so the right answer is worked out fresh each run. That replaced the planned frozen copy of a few seasons: answers can't go stale, "this season" questions work, and it covers the full history without a second database to maintain. The output is a score like "27/30".
- Each answer is checked twice: are the result rows right, and does the plain-English answer say only what the rows show?
- Note which kinds of question fail (wrong table, misread stat, multi-step logic), since that decides what to improve: the instructions and examples, or an agent loop (see step 12).
- It runs only when triggered by hand, to save the free AI allowance.
- Result (2026-12-05): 33/39 on the first run. The failures were wrong queries, each fixed by a rule (empty values sorted first, a player's wins counted from the wrong table, the regular-season filter left out, a stat asked about before it existed) plus the recording note moved into code. Then 39/39. No agent loop needed for now. Details in `spikes/FINDINGS.md`.
- Later the same day, the NBA Cup final question was added (40 questions), and the model began leaving the regular-season filter out of Michael Jordan's points by opponent again, even without the new rule. One more line fixed it (the box-score tables have no season_type, so always join nba.games); then 40/40.

**15. Web API.** The `/api/ask` endpoint with rate limiting, caching, and clear error messages. Its tests use a fake AI.
- Decided (2026-12-05): FastAPI, with `POST /api/ask` and `GET /api/info` (newest game and season, for the webpage's "data up to").
- Rate limits and saved answers live in an `app` schema, written by a new login (role `nba_api`) that can't touch the stats. The AI's SQL still runs only as the read-only user, which can't even see `app`. So there are two database connections, both kept open between requests.
- Limits: 10 questions per visitor per hour (cached answers included, so one visitor can't hog the site), and 150 questions a day sent to the AI for everyone together (Gemini Flash-Lite allows about 500 calls a day, a question takes about 2). The day is Pacific time, when Gemini's allowance resets. Both are settings. A visitor is their IP address, with IPv6 counted by its /64 block (a home connection gets a whole block, so could otherwise switch addresses at will). Only a keyed hash of it is stored, with the key kept outside the database, so the hashes can't be turned back into addresses. IP-based limits can still be dodged with many addresses (VPNs, proxies), and people behind one shared address share a limit; the daily cap is the backstop, and with billing off the worst case is the day's allowance used up, not a bill.
- Saved answers are reused until the data version changes (new games loaded) or the day changes (US Eastern), since "this season" and ages depend on the date. Answers and refusals are saved, failures aren't. Nothing to clear by hand.
- Error messages: every reply has a `status` and a `text` fit to show a visitor. The technical detail of a failure (e.g. the database's error) goes to the log, not the page. HTTP codes: 422 for an empty or over-long question, 429 over the visitor limit, 503 over the daily limit or when the AI is unavailable (busy or out of allowance; both with the seconds to wait; an AI reply that can't be used, e.g. blocked, is a plain failure, since trying again wouldn't help), 404 for an address that doesn't exist, 500 for anything unexpected.
- `docs/ARCHITECTURE.md` describes the system as built: the request flow, the safety layers, the data source, and the key decisions and why. `CLAUDE.md`'s Architecture section points to it and keeps the code-level details. (Written at this step so it describes the real system, not the plan.)

**16. Webpage.** A question box, example questions, the plain-English answer with the results table under it, a "Show SQL" button, and friendly messages for refusals and limits. A note that dates are US dates, and "data up to <newest game>" from `meta.latest_game_date`.
- Decided (2026-12-05): three plain files in `web/` (HTML, CSS, JavaScript), no framework or build step, light and dark following the visitor's setting. Locally the API serves them at `/`; on AWS they go to S3 behind CloudFront, so the Lambda stays API-only.
- A note in the footer says questions are sent to Google's Gemini, and Google may keep them and use them to improve its products and AI models, so visitors shouldn't include personal information. (That's because the app uses Gemini's free tier.)
- Everything from the API goes into the page as text, never HTML, so a question or answer can't run as code in the browser (a test checks the script for the risky calls).
- A link with `?q=` asks that question when opened, then the question is removed from the address, so refreshing starts clean (and doesn't spend another question).
- The questions asked in a browser tab are listed under the answer, kept in the browser only (session storage, gone when the tab closes). Clicking one, or using Back and Forward, shows its saved answer again without asking again, so revisiting costs nothing and doesn't count against the limits.
- Ten example questions, each showing something different: this season's leaders, a champion, the NBA Cup final, a team's record, player details (college), ages, a single game, a nickname, a comparison, and an honest refusal (blocks before they were recorded). Each was tried on the real app; all but the college one are accuracy-test questions (the Warriors one asks for the record rather than the wins). They sit in a two-column grid, so the count stays even and the rows line up.
- Found while choosing them: "Who won the NBA Cup final in 2024-25?" got no answer. The final is at a neutral site, so neither team is stored as home or away, and the AI looked the teams up that way. Fixed: the AI's instructions say to find a game's teams and winner in `team_game_stats`, and the accuracy test and the examples have the question.

**17. Neon setup and first AWS deploy.** Test the Neon connection and its wake-up delay, check the real free storage limit, and copy the local data to it.
- Done (2026-12-05): Neon runs Postgres 18 in Sydney, about 100 ms per round trip from Perth. `migrate --neon` then `snapshot restore --neon` (73 s, downloading the published snapshot) gave a copy identical to the local database, row for row; 333 MB, about a third of the free plan's 1 GB per project (Neon's docs, November 2026). The data commands take `--neon` (`NEON_DATABASE_URL`, the owner login over a direct connection, not the pooler), so the daily update can target it.
- Before copying, rebuild the data from scratch into a new, empty local database (full backfill, about 10 minutes, and player details, about 2 hours for birth dates), run the data-quality report, and compare it with the current database (row counts per season, career totals, champions). That proves the current code alone produces the data, since the current database was built up in stages as the code changed, and it picks up any corrections NBA.com made to old box scores. The fresh database is the one copied to Neon.
- Done (2026-12-05): the rebuild matched the old database row for row, except one birth date NBA.com had changed between lookups (Jazian Gortman's), and the data-quality report found nothing unexplained. (The old database had been reloaded from 2015-16 on the same afternoon, so for those seasons the comparison couldn't show corrections; there were none before.)
- Export that fresh database as a **snapshot** (`db/snapshot.py`: every row of the nba tables as compressed CSV in one zip, 26 MB; it holds only public NBA stats, no logins or keys). Decided 2026-12-05: plain Python rather than `pg_dump`, because restoring a dump needs Postgres's own tools (not installed on a new machine), and a dump also carries table definitions, which would compete with the migrations; the snapshot holds rows only and records the migration it was taken at. The same file loads Neon, and it's published as a GitHub Release (a download attached to the repo, not stored in it), always named `nba-snapshot.zip`, so `restore` with no file downloads the latest. The README's Getting started then becomes: restore the snapshot (about a minute, no NBA.com needed), then top up with the backfill command `restore` prints, from the snapshot's season (a minute, the same path as the daily update). So a fresh clone doesn't depend on downloading 80 seasons from NBA.com, where one bad season or a block would stop it; if the top-up fails, it still has everything up to the snapshot date. The full backfill moves to a "rebuilding the data" section for maintainers.
- Run the web API on Lambda through an adapter (Mangum, `api/lambda_handler.py`), reached through its function URL behind CloudFront, not API Gateway (see Trade-offs). CloudFront signs each request (origin access control) and AWS refuses any it didn't sign, so nobody can go round CloudFront; the webpage sends the SHA-256 hash of each question it posts, which AWS requires for a signed POST.
- The visitor's real IP address comes from CloudFront's `CloudFront-Viewer-Address` header (`BEHIND_CLOUDFRONT`), since the connecting address is CloudFront's own (otherwise every visitor shares one limit). A visitor can't forge it by sending that header themselves: CloudFront replaces it (checked on the first deploy, below).
- The secrets (both database URLs, `VISITOR_HASH_KEY`, `GEMINI_API_KEY`) go in SSM Parameter Store, encrypted; the Lambda reads them on its first request, and again if it can't connect to the database, so passwords changed by rerunning `db/app_logins.py` are picked up without a redeploy. Done (2026-12-05): `db/app_logins.py` created the reader and API logins on Neon with random passwords saved straight to SSM (checked: the reader can't write or see `app`, the API can't read the stats); the Gemini key is added by hand. The Lambda connects to Neon directly, not through its pooler: each instance keeps its own two connections and handles one request at a time, so a pooler adds nothing, and a transaction-mode pooler can clash with the read-only transaction settings and server-side cursor used to run the AI's SQL.
- SAM config for the AWS pieces (`template.yaml`, `scripts/deploy.sh`). A **zero-spend budget** (an email at the first cent, since the project is meant to cost nothing) was set up with the account on 2026-12-05. The first deploy is by hand.
- Done (2026-12-05): deployed by hand. Checked: the page and API work through CloudFront; calling the function URL directly gets 403; three requests with different forged `CloudFront-Viewer-Address` values counted as one visitor, so CloudFront overwrites it; a new question takes about 9 s, a saved one 0.5 s; a cold start adds about 5 s to the first request (2.2 s loading the code, then SSM, Neon and the AI's instructions). The first attempt failed because CloudFront won't let an origin request policy list `x-amz-content-sha256` (it uses that header itself). The address stays CloudFront's own (`https://<id>.cloudfront.net`) for now (decided 2026-12-05): a custom name needs a domain (about A$15-25 a year, the project's only cost), then a free ACM certificate in `template.yaml` and a CNAME at the registrar's free DNS (not Route 53, US$0.50 a month). Neon's wake-up looked like about half a second, but it may not have been asleep yet; measure again after a long quiet spell.

**18. Automatic deploys** whenever code is merged to `main`.
- Done (2026-12-05): CI's `deploy` job runs after the checks on every push to `main` and runs `scripts/deploy.sh`, which ends by calling the live `/api/info`. GitHub signs in with OIDC (a short-lived token per run; no AWS keys stored in GitHub) as a role trusted only for this repository's `production` environment, which only `main` may use. That role can only update the app's stack, upload the code and webpage and clear CloudFront's cache; CloudFormation makes the changes with its own role, limited to the kinds of resources `template.yaml` has. Both roles are in `deploy/github-deploy-roles.yaml`, set up once by hand. Checked with AWS's policy simulator that the deploy role can do what a deploy needs and can't touch the Lambda directly, create roles, read the secrets or change its own roles. Every resource is tagged `project=nba-query-app`, for filtering AWS's cost reports. The first automatic deploy was refused at sign-in: GitHub's tokens name the repository with its owner's and its own permanent ID numbers (`repo:jono1762@153069960/nba-query-app@1462717544:...`), not only the names, so the role now trusts that form. That's safer too: a repository later created under the same name can't deploy. Since then, merges deploy end to end.

**19. Daily update.** A scheduled task on the home machine, a few hours after the last US games have finished, fetches the current season, upserts it, and so retires the saved answers (new data means a new data version). Missed days catch up automatically, and a failed run leaves the data as it was, a day older.
- Done (2026-12-05): `python -m nba_query_app.ingest.update` downloads the current season once (8 requests) and loads it into Neon and the local database (the scheduled script starts its container if Docker Desktop is running, and stops it again after), then adds new players' details, re-checks birth dates and runs the quality report; about a minute. A Windows scheduled task (`scripts/schedule_update.sh`) runs it daily (4 pm Perth time, converted to the PC's local time), hidden, as the signed-in user, and catches up after a missed time; output goes to `logs/daily-update.log`. Tested end to end: started from Task Scheduler (result 0, both databases updated, nothing unexplained), and with `uv` missing (the fallback notification arrived). Decided: a Windows notification rather than email or a GitHub issue (no accounts or passwords, and nothing posted publicly); the update only runs while the PC is on, so someone is usually there to see it.
- The daily time is 4 pm Perth time, converted to the PC's time zone when the task is created (decided 2026-12-05), so the same moment wherever the PC is. Perth has no daylight saving, so it's 08:00 UTC all year: 3 am in New York in the US winter, 4 am in the summer, a couple of hours after the last games end (around 1 am there). `--at HH:MM` overrides it.
- One update a day, from 4 pm Perth and never before (decided 2026-12-05): the other scheduled runs that day (at sign-in) check `logs/last-update.txt` and stop at once, with no requests. Not even after a missed day: a morning run could catch a night's games in progress, and partial logs would be out of date within hours, so a missed day waits for 4 pm and is caught up then. Running only once at boot was considered, but a morning boot comes before that night's games finish, so the site would often be a day behind.
- Since it only runs while the PC is on (stats.nba.com was confirmed to ignore AWS, see above), it also runs 5 minutes after each Windows sign-in, so the data catches up whenever the PC is in use, and a temporary failure (NBA.com or Neon not answering) gets one more try an hour later before it notifies (decided 2026-12-05). The fully hands-off alternative, for later if wanted: the same script on a small always-on device at home (e.g. a Raspberry Pi), since the requests must come from a home connection; paid proxies were ruled out (cost, and a grey area).
- **A notification only when something needs a person** (done: a Windows notification): the update failed (NBA.com down or blocking, or a row tripped a rule), or the data-quality report found something not seen before. Nothing on a normal day, so the update needs no watching. If it's ignored, the site keeps working and shows "data up to <date>".
- The published snapshot (step 17) is refreshed by the update itself (done, 2026-12-05, `db/publish.py`): after a run with no problems that changed the local database, it exports the local copy and creates the release `data-<newest game date>`, then deletes the older data release and its tag (decided 2026-12-05: one release, always current, rather than replacing the file in place, keeping every day's or publishing monthly). The new release is created before the old one is deleted, so the download link never breaks. It exports the local database rather than Neon, since an export reads about 300 MB and Neon's free plan allows 5 GB of network transfer a month, past which it suspends the database (checked 2026-12-05); so nothing is published on a day the local database was skipped, and the next update catches up. A failure to publish notifies, and the next update tries again.
- Each NBA.com request has a hard total time limit (done: 120 s per attempt, `ingest/fetch.py`). The `requests` timeout only limits each wait for data, so a connection that trickles data could hang a run with no error. An unattended update must fail and notify instead.
- Birth dates were looked up once per player, so a later correction on NBA.com never arrived (Jazian Gortman's changed between two lookups on 2026-12-05). Done: each day the update re-checks 1/30 of the season's players (by player ID), so every current player's birth date is re-checked about once a month, about 20 requests a day.

**20. Polish.** A README with the diagram, accuracy score, cost per question, and an explanation of the safety measures.
- Done (2026-12-05): the README now opens with how it works (two Mermaid diagrams, which GitHub draws: a question's path, and where it runs), the four safety layers and the checks on the answer, the accuracy score with its caveats, and the cost per question and per month. The cost is from the usage log's paid-rate figures (the 40-question accuracy test came to $0.08, about $0.002 a question), since the live site had had too few visitors to measure. The live check confirmed it (2026-12-06): five new questions on the live site each logged their usage line, with 2 AI calls, about 7,000 input tokens, $0.0020-0.0024 at paid rates and 3-9 s each.
- A review of the whole codebase first found and fixed: a made-up figure could pass the answer check if the AI repeated it on the retry; a blocked or cut-off AI reply told the visitor to try again in a minute; the 25-second budget didn't count a cold start's setup; NaN or infinity in the rows broke the reply; and changing the app's Neon passwords (`db/app_logins.py`) would have broken the live site until AWS replaced its warm instances (now each password is saved to SSM before it's set, and the API reads SSM again when it can't connect).

---

## Which games count
**Official, competitive games only:** regular season, NBA Cup final, play-in and playoffs. Exhibitions are excluded, including the All-Star game, Rising Stars and preseason. They don't count in official stats, so mixing them in would inflate totals and every question would have to filter them out. The All-Star game was also checked: the source has it from 1950-51 to 2023-24 but can't reliably identify the new-format games from 2024-25 on.

## Trade-offs
- **One database for everything.** Rate limits and the cache go in the same Postgres as the stats, in their own `app` schema with their own login: simpler than another service. Downside: even a cached answer wakes Neon, which takes under a second. Logs go to the AWS log store (CloudWatch), one line per request.
- **A Lambda function URL behind CloudFront, not API Gateway** (decided 2026-12-05). API Gateway's free allowance lasts only 12 months, then costs about US$1 per million requests; a function URL costs nothing beyond Lambda's always-free allowance, and AWS itself refuses requests that don't come through CloudFront. Downsides: no built-in requests-per-second cap (the per-visitor and daily limits remain, and Lambda's limit on how many copies run at once caps a flood), and the webpage must send a hash of each question. The time limit on a request becomes CloudFront's wait for the API, 30 seconds, which the 25-second budget per question fits under.
- **Upload the code as a zip, not a Docker image.** Simpler on AWS. Docker is still used locally and in testing.
- **Season totals are calculated from game rows.** They always match the game data; rare edge cases may differ slightly from NBA.com.
- **Answers are phrased by a second AI call.** Plain-English answers are much friendlier than a bare table, but every question takes at least two AI calls, which uses the free allowance twice as fast. The cache and the rate limits keep that in check. The phrasing call sees only the result rows, so it can't add facts from the AI's memory.
- **Accuracy is tested on the live data, against correct queries.** Nothing to keep in sync, and answers never go stale. The cost: a correct query can itself be wrong, so each was checked against official figures where known, and the score can shift slightly as new games arrive.
- **Full history, with gaps.** Going back to 1946-47 means many stats are "not recorded" for older games. The cost is extra AI rules and tests (steps 7, 13, 14) and storage: 333 MB on Neon, about a third of its free 1 GB.
- **Downloads run from a home machine,** because of stats.nba.com's block on cloud servers. The website itself is fully in the cloud.

## How to know it works
- Every push and pull request: the code-style check and all tests pass in GitHub Actions.
- Safety: the "try to break it" tests pass, *and* the database itself rejects writes from the read-only user.
- Accuracy: the eval score is recorded in the README.
- Full run-through: ask questions in the browser, locally and on the live site. Check that the logs show token counts and cost, that the next morning's data includes last night's games, and that the zero-spend budget exists.
