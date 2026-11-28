"""Answers may only use figures from the query results (query/grounding.py)."""

from nba_query_app.query.grounding import unsupported_figures


def test_figures_from_the_rows_pass() -> None:
    rows = "Magic Johnson | 1945"
    assert unsupported_figures("Magic Johnson had 1,945 career steals.", [rows]) == []


def test_a_figure_from_memory_is_caught() -> None:
    rows = "Magic Johnson | 1945"
    assert unsupported_figures("Magic Johnson had 1,724 career steals.", [rows]) == ["1,724"]


def test_rounding_and_percentages_pass() -> None:
    rows = "Luka Doncic | 33.48 | 0.39706780696395846060"
    assert unsupported_figures("He averaged 33.5 points and shot 39.7%.", [rows]) == []


def test_only_fractions_count_as_percentages() -> None:
    # 1 in the rows doesn't make "100" a percentage of it.
    assert unsupported_figures("He scored 100.", ["LIMIT 1 | 73"]) == ["100"]


def test_dates_seasons_and_small_numbers_pass() -> None:
    sources = ["Devin Booker | 70 | 2017-03-24", "Blocks were recorded from 1973-74"]
    answer = "Devin Booker scored 70 on 2017-03-24; 2 others are listed. Blocks from 1973-74."
    assert unsupported_figures(answer, sources) == []


def test_figures_from_the_question_or_sql_pass() -> None:
    sources = ["Who scored 40 or more in 2026-27?", "WHERE pts >= 40", "Joe | 12"]
    assert unsupported_figures("Joe scored 40 or more 12 times in 2026-27.", sources) == []
