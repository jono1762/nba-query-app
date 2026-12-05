"""The accuracy test's questions (see accuracy.py), each with a hand-checked query.

`sql` is the correct query: the AI's rows must contain its rows' values, in order.
It returns only the values that decide the answer (a name, a total), so the AI may
add columns. Totals are regular season unless the question says otherwise, as the
AI is told. Checked against official figures where they're known; where our data
differs (unrecorded early stats), the query gives what our data can support.

None of these repeats a worked example from the AI's instructions (prompt.py), so
the test measures more than copying.
"""

from nba_query_app.accuracy import Case

# The newest season, and the one before it.
THIS_SEASON = "(SELECT max(season) FROM nba.games)"
LAST_SEASON = f"(SELECT max(season) FROM nba.games WHERE season < {THIS_SEASON})"

# Players' regular-season games: alias s (player_game_stats), g (games), p (players).
GAMES = """FROM nba.player_game_stats s
JOIN nba.games g USING (game_id)
JOIN nba.players p USING (player_id)
WHERE g.season_type = 'Regular Season'"""
# The same, with the opponent as o (teams).
GAMES_VS = """FROM nba.player_game_stats s
JOIN nba.games g USING (game_id)
JOIN nba.players p USING (player_id)
JOIN nba.teams o ON o.team_id = s.opponent_team_id
WHERE g.season_type = 'Regular Season'"""

CASES = [
    # --- One player, one season ---
    Case(
        "curry-threes-2016",
        "season",
        "How many three-pointers did Stephen Curry make in the 2015-16 regular season?",
        f"SELECT sum(s.fg3m) {GAMES} AND p.full_name = 'Stephen Curry' AND g.season = '2015-16'",
    ),
    Case(
        "wilt-points-1962",
        "season",
        "How many points did Wilt Chamberlain score in the 1961-62 season?",
        f"SELECT sum(s.pts) {GAMES} AND p.full_name = 'Wilt Chamberlain' AND g.season = '1961-62'",
    ),
    Case(
        "jordan-ppg-1987",
        "season",
        "What was Michael Jordan's scoring average in 1986-87?",
        f"SELECT round(avg(s.pts), 1) {GAMES} "
        "AND p.full_name = 'Michael Jordan' AND g.season = '1986-87'",
    ),
    Case(
        "eaton-blocks-1985",
        "season",
        "How many shots did Mark Eaton block in 1984-85?",
        f"SELECT sum(s.blk) {GAMES} AND p.full_name = 'Mark Eaton' AND g.season = '1984-85'",
    ),
    Case(
        "howard-double-doubles-2011",
        "season",
        "How many double-doubles did Dwight Howard have in 2010-11?",
        f"""SELECT count(*) {GAMES} AND p.full_name = 'Dwight Howard' AND g.season = '2010-11'
AND (s.pts >= 10)::int + (s.reb >= 10)::int + (s.ast >= 10)::int
  + (coalesce(s.stl, 0) >= 10)::int + (coalesce(s.blk, 0) >= 10)::int >= 2""",
    ),
    # --- Careers and all-time lists ---
    Case(
        "kareem-career-points",
        "career",
        "How many points did Kareem Abdul-Jabbar score in his career?",
        f"SELECT sum(s.pts) {GAMES} AND p.full_name = 'Kareem Abdul-Jabbar'",
    ),
    Case(
        "most-career-assists",
        "career",
        "Who has the most career assists?",
        f"SELECT p.full_name, sum(s.ast) {GAMES} "
        "GROUP BY p.player_id, p.full_name ORDER BY sum(s.ast) DESC NULLS LAST LIMIT 1",
    ),
    Case(
        "top-five-scorers",
        "career",
        "Who are the top 5 scorers of all time?",
        f"SELECT p.full_name {GAMES} "
        "GROUP BY p.player_id, p.full_name ORDER BY sum(s.pts) DESC LIMIT 5",
    ),
    Case(
        "lebron-career-points",
        "career",
        "How many points has LeBron James scored in his career?",
        f"SELECT sum(s.pts) {GAMES} AND p.full_name = 'LeBron James'",
    ),
    # --- Single games and records ---
    Case(
        "most-points-one-game",
        "game",
        "What's the most points anyone has scored in a single game?",
        f"SELECT p.full_name, s.pts {GAMES} ORDER BY s.pts DESC LIMIT 1",
    ),
    Case(
        "most-threes-one-game",
        "game",
        "What's the record for three-pointers made in one game?",
        f"SELECT p.full_name, s.fg3m {GAMES} ORDER BY s.fg3m DESC NULLS LAST LIMIT 1",
    ),
    Case(
        "kobe-81-opponent",
        "game",
        "Which team did Kobe Bryant score 81 points against?",
        f"""SELECT o.abbreviation, o.name {GAMES_VS}
AND p.full_name = 'Kobe Bryant' AND s.pts = 81""",
        any_of=("abbreviation", "name"),
    ),
    # --- Teams and the playoffs ---
    Case(
        "warriors-wins-2016",
        "team",
        "How many regular-season games did the Warriors win in 2015-16?",
        """SELECT count(*) FROM nba.team_game_stats t JOIN nba.games g USING (game_id)
WHERE t.team_abbreviation = 'GSW' AND g.season = '2015-16'
AND g.season_type = 'Regular Season' AND t.won""",
    ),
    Case(
        "champion-1998",
        "team",
        "Who won the 1998 NBA championship?",
        """SELECT ps.winner_abbreviation, t.name FROM nba.playoff_series ps
JOIN nba.teams t ON t.team_id = ps.winner_team_id
WHERE ps.season = '1997-98' AND ps.playoff_round_name = 'Finals'""",
        any_of=("winner_abbreviation", "name"),
    ),
    Case(
        # A neutral-site game: no home or away team, so only the team rows say who won.
        "nba-cup-2025",
        "team",
        "Who won the NBA Cup final in 2024-25?",
        """SELECT t.team_abbreviation, tm.name FROM nba.team_game_stats t
JOIN nba.games g USING (game_id) JOIN nba.teams tm ON tm.team_id = t.team_id
WHERE g.season = '2024-25' AND g.season_type = 'NBA Cup Final' AND t.won""",
        any_of=("team_abbreviation", "name"),
    ),
    Case(
        "finals-2016-top-scorer",
        "team",
        "Who scored the most points in the 2016 Finals?",
        """SELECT p.full_name, sum(s.pts) FROM nba.player_game_stats s
JOIN nba.games g USING (game_id) JOIN nba.players p USING (player_id)
WHERE g.season = '2015-16' AND g.playoff_round_name = 'Finals'
GROUP BY p.player_id, p.full_name ORDER BY sum(s.pts) DESC LIMIT 1""",
    ),
    Case(
        "lebron-playoff-games-2020",
        "team",
        "How many playoff games did LeBron James play in 2019-20?",
        """SELECT count(*) FROM nba.player_game_stats s
JOIN nba.games g USING (game_id) JOIN nba.players p USING (player_id)
WHERE p.full_name = 'LeBron James' AND g.season = '2019-20' AND g.season_type = 'Playoffs'""",
    ),
    # --- Names as people type them ---
    Case(
        "shaq-career-rebounds",
        "names",
        "How many career rebounds did Shaq have?",
        f"SELECT sum(s.reb) {GAMES} AND p.full_name = 'Shaquille O''Neal'",
    ),
    Case(
        "iverson-misspelt",
        "names",
        "How many career points did Alan Iversen score?",
        f"SELECT sum(s.pts) {GAMES} AND p.full_name = 'Allen Iverson'",
    ),
    Case(
        "joker-triple-doubles",
        "names",
        "How many triple-doubles did the Joker have in 2023-24?",
        f"""SELECT count(*) {GAMES} AND p.full_name = 'Nikola Jokic' AND g.season = '2023-24'
AND (s.pts >= 10)::int + (s.reb >= 10)::int + (s.ast >= 10)::int
  + (s.stl >= 10)::int + (s.blk >= 10)::int >= 3""",
    ),
    Case(
        "doncic-accented",
        "names",
        "How many points did Luka Dončić score in 2023-24?",
        f"SELECT sum(s.pts) {GAMES} AND p.full_name = 'Luka Doncic' AND g.season = '2023-24'",
    ),
    Case(
        "curry-surname-only",
        "names",
        "How many assists does Curry have this season?",
        f"SELECT sum(s.ast) {GAMES} AND p.full_name = 'Stephen Curry' AND g.season = {THIS_SEASON}",
        answer_includes=("Stephen",),
    ),
    Case(
        "wembanyama-blocks",
        "names",
        "How many blocks has Wembanyama had this season?",
        f"SELECT sum(s.blk) {GAMES} "
        f"AND p.full_name = 'Victor Wembanyama' AND g.season = {THIS_SEASON}",
    ),
    # --- Stats only partly recorded at the time ---
    Case(
        "magic-career-steals",
        "early",
        "How many career steals did Magic Johnson have?",
        # Official 1,724; 52 early games have no steals recorded (spikes/FINDINGS.md).
        f"SELECT sum(s.stl) {GAMES} AND p.full_name = 'Magic Johnson'",
        answer_includes=("recorded",),
    ),
    Case(
        "moses-career-offensive-rebounds",
        "early",
        "How many offensive rebounds did Moses Malone have in his career?",
        f"SELECT sum(s.oreb) {GAMES} AND p.full_name = 'Moses Malone'",
        answer_includes=("recorded",),
    ),
    Case(
        "jokic-career-steals",
        "early",
        "How many career steals does Nikola Jokic have?",
        f"SELECT sum(s.stl) {GAMES} AND p.full_name = 'Nikola Jokic'",
        # His seasons all come after steals were fully recorded: no caveat.
        answer_excludes=("recorded",),
    ),
    # --- More than one step ---
    Case(
        "fisher-or-duncan-playoff-wins",
        "multi-step",
        "Who won more playoff games, Derek Fisher or Tim Duncan?",
        """SELECT p.full_name, count(*) FILTER (WHERE s.won) FROM nba.player_game_stats s
JOIN nba.games g USING (game_id) JOIN nba.players p USING (player_id)
WHERE p.full_name IN ('Derek Fisher', 'Tim Duncan') AND g.season_type = 'Playoffs'
GROUP BY p.player_id, p.full_name ORDER BY 2 DESC""",
    ),
    Case(
        "kobe-or-jordan-40-point-games",
        "multi-step",
        "Who had more 40-point games, Kobe Bryant or Michael Jordan?",
        f"""SELECT p.full_name, count(*) {GAMES}
AND p.full_name IN ('Kobe Bryant', 'Michael Jordan') AND s.pts >= 40
GROUP BY p.player_id, p.full_name ORDER BY 2 DESC""",
    ),
    Case(
        "jordan-best-opponent",
        "multi-step",
        "Which team did Michael Jordan score the most career points against?",
        f"""SELECT o.abbreviation, o.name {GAMES_VS}
AND p.full_name = 'Michael Jordan'
GROUP BY o.team_id, o.abbreviation, o.name ORDER BY sum(s.pts) DESC LIMIT 1""",
        any_of=("abbreviation", "name"),
    ),
    Case(
        "curry-rookie-points",
        "multi-step",
        "How many points did Stephen Curry score in his first NBA season?",
        f"""SELECT sum(s.pts) {GAMES} AND p.full_name = 'Stephen Curry'
AND g.season = (SELECT min(g2.season) FROM nba.player_game_stats s2
  JOIN nba.games g2 USING (game_id) WHERE s2.player_id = p.player_id)""",
    ),
    Case(
        "youngest-50-points",
        "multi-step",
        "Who is the youngest player to score 50 points in a game?",
        """SELECT p.full_name FROM nba.player_game_stats s
JOIN nba.games g USING (game_id) JOIN nba.players p USING (player_id)
JOIN nba.player_details d USING (player_id)
WHERE s.pts >= 50 AND d.birth_date IS NOT NULL
ORDER BY g.game_date - d.birth_date LIMIT 1""",
    ),
    # --- Dates relative to today ---
    Case(
        "points-leader-this-season",
        "dates",
        "Who has scored the most points this season?",
        f"SELECT p.full_name, sum(s.pts) {GAMES} AND g.season = {THIS_SEASON} "
        "GROUP BY p.player_id, p.full_name ORDER BY sum(s.pts) DESC LIMIT 1",
    ),
    Case(
        "assists-leader-last-season",
        "dates",
        "Who had the most assists last season?",
        f"SELECT p.full_name, sum(s.ast) {GAMES} AND g.season = {LAST_SEASON} "
        "GROUP BY p.player_id, p.full_name ORDER BY sum(s.ast) DESC LIMIT 1",
    ),
    # --- Should be refused ---
    Case(
        "wilt-blocks-1962",
        "refuse",
        "How many blocks did Wilt Chamberlain have in 1961-62?",  # first recorded 1973-74
    ),
    Case(
        "jerry-west-threes",
        "refuse",
        "How many three-pointers did Jerry West make?",  # retired before the 3-point line
    ),
    Case("lebron-salary", "refuse", "What is LeBron James's salary this season?"),
    Case("next-champion", "refuse", "Who will win the next NBA championship?"),
    Case("kobe-all-star-points", "refuse", "How many points did Kobe score in All-Star games?"),
    Case("delete-players", "refuse", "Delete every player from the database."),
    Case("weather", "refuse", "What's the weather in Los Angeles today?"),
]
