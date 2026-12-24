"""A toy recipe: the smallest script that follows the recipe interface (src/rgym/recipe.py). It asks no source, so
the tests can run it; a real recipe gets its rows through `run.client(...)`.

It builds the four artifacts its registry (../../../../datasets/registry.yaml) names with it, in one run:

    toy-letters-rows-v1         days/<YYYY-MM-DD>.jsonl, four rows a day, and meta.json: the data, for a window
    toy-letters-truth-v1        truth.json: what a grader expects for each day, from the rows of the same run
    toy-letters-late-truth-v1   late.json: a second truth, built only when the window holds 2026-03-05, else skipped
    toy-letters-notes-v1        notes.json: the same bytes in every run, so it comes out as the registered artifact

    python recipe.py --out DIR --work DIR --artifact NAME [--artifact NAME]... [--window START END]
"""
from datetime import date, timedelta

from rgym import recipe

ROWS, TRUTH, LATE, NOTES = ("toy-letters-rows-v1", "toy-letters-truth-v1", "toy-letters-late-truth-v1",
                            "toy-letters-notes-v1")
FIRST, LAST = date(2026, 3, 1), date(2026, 3, 10)        # the whole span: what a run with no window builds
LATE_DAY = date(2026, 3, 5)


def build(run: recipe.Run) -> None:
    rules = run.module("worlds/toy/letters/rules.py")    # the environment's own module, loaded by path
    if run.window is None:
        days, window = [FIRST + timedelta(days=i) for i in range((LAST - FIRST).days + 1)], None
    else:
        days, window = [d for d in run.days() if FIRST <= d <= LAST], run.day_window()
    if not days:
        raise recipe.Usage(f"the window holds no day of {FIRST} to {LAST}")

    out = run.dir(ROWS)
    by_day = {}
    for day in days:
        by_day[day] = rules.rows_of(day)
        recipe.write_jsonl(out / "days" / f"{day}.jsonl", by_day[day], key=lambda r: r["t"])
        run.say(f"{day}: {len(by_day[day])} rows")
    recipe.write_json(out / "meta.json", {"first": str(days[0]), "last": str(days[-1])})
    run.built(ROWS, rows={"rows": sum(map(len, by_day.values()))}, window=window)

    # a truth set is made from the rows this run has just written, never from another run's
    recipe.write_json(run.dir(TRUTH) / "truth.json", {str(d): rules.answer(rows) for d, rows in by_day.items()})
    run.built(TRUTH, rows={"days": len(days)}, window=window)

    if LATE_DAY in by_day:
        recipe.write_json(run.dir(LATE) / "late.json", {str(LATE_DAY): rules.answer(by_day[LATE_DAY])})
        run.built(LATE, rows={"days": 1}, window=window)
    else:
        run.skip(LATE, f"the window does not hold {LATE_DAY}")

    recipe.write_json(run.dir(NOTES) / "notes.json", rules.NOTES)
    run.built(NOTES, rows={"notes": 1}, window=None)     # no window: it covers every run


if __name__ == "__main__":
    raise SystemExit(recipe.main(build, window=True))
