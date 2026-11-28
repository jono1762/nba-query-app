"""Helpers for working out NBA seasons from dates.

Dates follow the NBA's calendar, US Eastern time: a game's date is the day it was
played in the US (as NBA.com and every stats site list it), and `nba_today` is
today in New York, whatever the clock of the machine running the code says
(Perth on the home machine, UTC on AWS).
"""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

NBA_TIME_ZONE = ZoneInfo("America/New_York")  # tzdata package: AWS may lack the system copy

# The regular season starts in October, so October-December belong to the
# season that starts that year, and January-September to the one before.
SEASON_START_MONTH = 10


def nba_date(moment: datetime) -> date:
    """The NBA's date (US Eastern) at a moment: 10 am Saturday in Perth is Friday."""
    return moment.astimezone(NBA_TIME_ZONE).date()


def nba_today() -> date:
    """Today's date in US Eastern time, the NBA's calendar."""
    return nba_date(datetime.now(UTC))


def season_for_date(day: date) -> str:
    """Return the season label for a date, e.g. 2026-11-18 -> '2026-27'.

    The summer offseason (July-September) is counted as part of the season that
    just ended, which matches what "this season" means in a question asked then.
    """
    start_year = day.year if day.month >= SEASON_START_MONTH else day.year - 1
    end_year_short = str(start_year + 1)[-2:]
    return f"{start_year}-{end_year_short}"


def season_start_year(season: str) -> int:
    """'2026-27' -> 2026. Rejects anything that isn't a valid consecutive-year label."""
    parts = season.split("-")
    if len(parts) != 2 or not (parts[0].isdigit() and len(parts[0]) == 4):
        raise ValueError(f"Season must look like '2026-27', got {season!r}")
    start = int(parts[0])
    if parts[1] != str(start + 1)[-2:]:
        raise ValueError(f"Season {season!r} doesn't span consecutive years")
    return start


def seasons_between(first: str, last: str) -> list[str]:
    """Every season from first to last inclusive, e.g. ('2000-01', '2002-03') -> 3 seasons."""
    start, end = season_start_year(first), season_start_year(last)
    if start > end:
        raise ValueError(f"First season {first} is after last season {last}")
    return [f"{year}-{str(year + 1)[-2:]}" for year in range(start, end + 1)]
