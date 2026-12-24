"""The toy environment's own rules. The recipe beside it (build/recipe.py) loads this file by path, so the rule
that makes a day's rows and the rule that scores them exist once."""
from datetime import date

LETTERS = "abcdefghij"
NOTES = {"alphabet": LETTERS, "rows_a_day": 4}


def rows_of(day: date) -> list[dict]:
    """The four rows of one day: the hour, and a letter that depends on the day and the hour."""
    return [{"t": f"{day.isoformat()}T{hour:02d}:00:00Z", "letter": LETTERS[(day.toordinal() + hour) % len(LETTERS)]}
            for hour in (0, 6, 12, 18)]


def answer(rows: list[dict]) -> str:
    """What a grader expects for one day: its letters in time order."""
    return "".join(r["letter"] for r in sorted(rows, key=lambda r: r["t"]))
