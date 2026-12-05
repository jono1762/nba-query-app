"""Say when an answer counts a stat that wasn't recorded in every game it covers.

Many stats were recorded only in some games before a certain season (steals from
1970-71, in every game only from 1983-84), so a total over those years is short of
the official one (Magic Johnson's career steals: 1,597 from our games, 1,724
officially). The answer must say so, but only when it applies: the AI added the note
for Nikola Jokic too, whose seasons were all fully recorded, even when told not to.
So the code decides, from the data:

1. which partly recorded stats the query uses (`nba.stat_tracked_since`: first
   recorded before it was fully recorded), from the column names in its SQL;
2. which players are in the result rows (any text value that is a player's name);
3. whether any of their games before the stat was fully recorded lacks it, within
   the seasons and season types the query names, if it names any.

If so, `recording_note` returns a sentence for the answer step, worded from the
data; otherwise "". It works for any player query (careers, single seasons,
leaderboards) without the AI having to get it right.
"""

import psycopg
import sqlglot
from psycopg import sql as pgsql
from sqlglot import exp

from nba_query_app.query.run import QueryResult

STAT_NAMES = {
    "ast": "Assists",
    "blk": "Blocks",
    "dreb": "Defensive rebounds",
    "fg3a": "Three-point attempts",
    "fg3m": "Three-pointers",
    "fga": "Field-goal attempts",
    "fta": "Free-throw attempts",
    "minutes": "Minutes",
    "oreb": "Offensive rebounds",
    "pf": "Personal fouls",
    "reb": "Rebounds",
    "stl": "Steals",
    "tov": "Turnovers",
}

# stat -> (first season with any value, season from which it's fully recorded)
PartlyRecorded = dict[str, tuple[str, str]]


def partly_recorded_stats(conn: psycopg.Connection) -> PartlyRecorded:
    rows = conn.execute(
        "SELECT stat, first_recorded_season, tracked_since FROM nba.stat_tracked_since "
        "WHERE first_recorded_season < tracked_since"
    ).fetchall()
    conn.rollback()  # leave no transaction open (run_query needs that)
    return {stat: (first, fully) for stat, first, fully in rows}


def stats_used(sql: str, partly: PartlyRecorded) -> list[str]:
    """The partly recorded stats the query mentions, by column name."""
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except sqlglot.errors.ParseError:
        return []
    names = {column.name for column in tree.find_all(exp.Column)}
    return sorted(stat for stat in partly if stat in names)


def filtered_values(sql: str, column: str) -> list[str]:
    """The text values the query compares `column` to (= 'x' or IN ('x', 'y')), so the
    check covers only the seasons asked about. Empty if it names none."""
    try:
        tree = sqlglot.parse_one(sql, read="postgres")
    except sqlglot.errors.ParseError:
        return []
    values = []
    for node in tree.find_all(exp.EQ, exp.In):
        if isinstance(node, exp.EQ):
            sides = [node.left, node.right]
            if any(isinstance(s, exp.Column) and s.name == column for s in sides):
                values += [s.name for s in sides if isinstance(s, exp.Literal) and s.is_string]
        elif isinstance(node.this, exp.Column) and node.this.name == column:
            values += [v.name for v in node.expressions if isinstance(v, exp.Literal)]
    return sorted(set(values))


def recording_note(
    conn: psycopg.Connection, sql: str, result: QueryResult, partly: PartlyRecorded
) -> str:
    stats = stats_used(sql, partly)
    names = sorted({v for row in result.rows for v in row if isinstance(v, str)})
    if not stats or not names:
        return ""
    seasons = filtered_values(sql, "season") or None
    season_types = filtered_values(sql, "season_type") or None
    notes = []
    for stat in stats:
        first, fully = partly[stat]
        missing = conn.execute(
            pgsql.SQL(
                "SELECT EXISTS (SELECT 1 FROM nba.player_game_stats s "
                "JOIN nba.games g USING (game_id) JOIN nba.players p USING (player_id) "
                "WHERE p.full_name = ANY(%s) AND g.season < %s AND s.{} IS NULL "
                "AND (%s::text[] IS NULL OR g.season = ANY(%s)) "
                "AND (%s::text[] IS NULL OR g.season_type = ANY(%s)))"
            ).format(pgsql.Identifier(stat)),
            (names, fully, seasons, seasons, season_types, season_types),
        ).fetchone()[0]
        if missing:
            notes.append(
                f"{STAT_NAMES.get(stat, stat)} were recorded from {first}, and not in every "
                f"game until {fully}, so games without them aren't counted."
            )
    conn.rollback()  # leave no transaction open (run_query needs that)
    return " ".join(notes)
