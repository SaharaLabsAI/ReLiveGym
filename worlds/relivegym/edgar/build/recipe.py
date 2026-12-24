"""The recipe of the `edgar` environment's data: a snapshot of SEC EDGAR's public JSON for the companies of the web
filing tracking task, and that task's truth computed from the same snapshot.

    SEC_USER_AGENT="<your name> <your address>" python worlds/relivegym/edgar/build/recipe.py \\
        --out DIR --work DIR --artifact relivegym-edgar-snapshot-20260916-v1 --artifact relivegym-edgar-truth-v1

`rgym data build relivegym-edgar-snapshot-20260916-v1` starts it this way (src/rgym/recipe.py describes the
interface). It takes no --window: a snapshot is the SEC's data as of the moment it is taken.

The SEC asks every automated client for a name and a contact address in its User-Agent, and at most 10 requests a
second. The address is the person's own, in SEC_USER_AGENT; the recipe refuses to start without it, sends it as the
User-Agent and nothing else that identifies anyone. 71 requests for the 35 companies of the task's roster:

    https://www.sec.gov/files/company_tickers.json                   the ticker map
    https://data.sec.gov/submissions/CIK##########.json              each company's filing index
    https://data.sec.gov/api/xbrl/companyfacts/CIK##########.json    each company's XBRL facts

What it writes:

    relivegym-edgar-snapshot-20260916-v1/
        company_tickers.json            the ticker map, as served
        submissions/CIK##########.json  each company's filing index, as served
        companyfacts/CIK##########.json each company's XBRL facts, as served
        fetch_manifest.json             the fetch time and each company's CIK and file sizes
        meta.json                       the counts, the bytes, the fetch time
    relivegym-edgar-truth-v1/
        truth.json                      every scorable filing of each roster, with its gold

The snapshot is served by the environment (edgar_env.py) cut as of the virtual now. The truth applies the rules of
edgar_store.py (`EdgarStore.events`, loaded by path) to the same files, with the window, holdings, blotter and
tolerances of the committed roster (tasks/relivegym/filing-tracking/envs/portfolio/rosters/q1s.json). A snapshot taken today
holds later filings than the registered one, so its bytes differ and it is a local build; inside a window that has
closed, the filings are the same apart from the SEC's own corrections.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from rgym import recipe

SNAPSHOT = "relivegym-edgar-snapshot-20260916-v1"
TRUTH = "relivegym-edgar-truth-v1"
ROSTERS = ("q1s",)                          # tasks/relivegym/filing-tracking/envs/portfolio/rosters/<name>.json
ROSTER_DIR = Path("tasks/relivegym/filing-tracking/envs/portfolio/rosters")
STORE = Path("worlds/relivegym/edgar/edgar_store.py")

USER_AGENT_VAR = "SEC_USER_AGENT"
NEEDS_USER_AGENT = ("the SEC asks every client for a name and a contact address: "
                    'set SEC_USER_AGENT="<your name> <your address>" and run again')
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
DATA_URL = "https://data.sec.gov/"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
PER_SECOND = 8                              # the SEC allows at most 10 a second
SHARP = timedelta(hours=6)                  # a filing is sharp when its deadline is under 6 h after acceptance


# ------------------------------------------------------------------------------------------------------ the roster

def read_rosters(root: Path) -> dict[str, dict]:
    """The committed rosters by name: window, holdings, blotter, tolerances, and each ticker's CIK."""
    return {name: json.loads((root / ROSTER_DIR / f"{name}.json").read_text(encoding="utf-8")) for name in ROSTERS}


def companies(rosters: dict[str, dict]) -> dict[str, int]:
    """Every ticker of the rosters with the CIK the roster gives it, by ticker."""
    out: dict[str, int] = {}
    for roster in rosters.values():
        for ticker, info in roster["tickers"].items():
            out[ticker] = int(str(info["cik"]).removeprefix("CIK"))
    return dict(sorted(out.items()))


# ---------------------------------------------------------------------------------------------------- the snapshot

def _parse(body: bytes, what: str):
    try:
        return json.loads(body)
    except ValueError:
        raise recipe.Gone(f"the SEC answered something that is not JSON for {what}") from None


def _check_tickers(body: bytes, wanted: dict[str, int]) -> None:
    """The environment and the truth look each ticker up in the map: each must still name its roster CIK."""
    rows = _parse(body, "company_tickers.json")
    try:
        by_ticker = {v["ticker"]: int(v["cik_str"]) for v in rows.values()}
    except (AttributeError, KeyError, TypeError, ValueError):
        raise recipe.Gone("company_tickers.json no longer maps tickers to CIKs as {n: {cik_str, ticker, title}}") from None
    wrong = [f"{t} (CIK {c})" for t, c in wanted.items() if by_ticker.get(t) != c]
    if wrong:
        raise recipe.Gone(f"the SEC's ticker map no longer lists {', '.join(wrong)} under the roster's CIK")


def _check_submissions(body: bytes, ticker: str, starts: list[datetime], parse_iso) -> int:
    """The filing index must hold the fields the truth reads, and its recent block must reach back to every
    window's start: older filings move to further files, which neither the environment nor the truth reads."""
    sub = _parse(body, f"the submissions of {ticker}")
    try:
        recent = sub["filings"]["recent"]
        accepted = recent["acceptanceDateTime"]
        for key in ("accessionNumber", "form", "items"):
            if len(recent[key]) != len(accepted):
                raise KeyError(key)
        older = sub["filings"].get("files") or []
    except (KeyError, TypeError):
        raise recipe.Gone(f"the submissions of {ticker} no longer hold filings.recent with accessionNumber, "
                          "acceptanceDateTime, form and items") from None
    if older and accepted:
        first = min(parse_iso(a) for a in accepted)
        late = [s for s in starts if first > s]
        if late:
            raise recipe.Gone(f"the recent filing index of {ticker} now starts at {recipe.iso(first)}, after the "
                              f"window start {recipe.iso(min(late))}: the window's filings are in its older files")
    return len(accepted)


def _check_facts(body: bytes, ticker: str) -> None:
    facts = _parse(body, f"the companyfacts of {ticker}")
    if not isinstance(facts, dict) or not {"cik", "entityName", "facts"} <= facts.keys():
        raise recipe.Gone(f"the companyfacts of {ticker} no longer hold cik, entityName and facts")


def fetch_snapshot(run: recipe.Run, out: Path, rosters: dict[str, dict], user_agent: str,
                   parse_iso) -> dict[str, int]:
    """The three endpoints into `out`, each body as served. Returns the rows for the report."""
    wanted = companies(rosters)
    starts = [parse_iso(r["window"]["start"]) for r in rosters.values()]
    # The requests go one after the other, the ticker map's first, so the two limits never add up past the SEC's.
    # A snapshot is taken whole, so that its files share one fetch time: nothing is kept under --work.
    tickers = run.client("SEC company tickers", TICKERS_URL, per_second=PER_SECOND, user_agent=user_agent, cache=None)
    data = run.client("SEC EDGAR data API", DATA_URL, per_second=PER_SECOND, user_agent=user_agent, cache=None)
    fetched_at = datetime.now(timezone.utc).replace(microsecond=0)
    try:
        body = tickers.get(TICKERS_URL)
        _check_tickers(body, wanted)
        (out / "submissions").mkdir(parents=True, exist_ok=True)
        (out / "companyfacts").mkdir(parents=True, exist_ok=True)
        (out / "company_tickers.json").write_bytes(body)
        total, filings, sizes = len(body), 0, {}
        for ticker, cik in wanted.items():
            sub = data.get(SUBMISSIONS_URL.format(cik=cik))
            filings += _check_submissions(sub, ticker, starts, parse_iso)
            facts = data.get(FACTS_URL.format(cik=cik))
            _check_facts(facts, ticker)
            name = f"CIK{cik:010d}.json"
            (out / "submissions" / name).write_bytes(sub)
            (out / "companyfacts" / name).write_bytes(facts)
            total += len(sub) + len(facts)
            sizes[ticker] = {"cik": cik, "submissions": len(sub), "companyfacts": len(facts)}
            run.say(f"{ticker:6s} CIK{cik:010d} submissions={len(sub):>9,d} companyfacts={len(facts):>11,d}")
    except recipe.Unreachable as e:
        if "HTTP 403" in str(e):
            raise recipe.Unreachable(f"{e}\nthe SEC refuses a client whose User-Agent holds no contact address, "
                                     "or one that asks more than 10 times a second: check SEC_USER_AGENT") from None
        raise
    manifest = {"fetched_at": fetched_at.isoformat(timespec="seconds"), "user_agent_declared": True,
                "tickers": sizes}
    manifest_text = json.dumps(manifest, indent=1)
    (out / "fetch_manifest.json").write_text(manifest_text, encoding="utf-8")
    total += len(manifest_text.encode("utf-8"))
    meta = {"artifact": SNAPSHOT, "source": "the SEC's public data API (www.sec.gov, data.sec.gov)",
            "fetched_at": manifest["fetched_at"], "ciks": len(sizes), "files": 2 * len(sizes) + 2,
            "bytes_copied": total, "built": fetched_at.date().isoformat(),
            "note": "SEC EDGAR JSON as served on the fetch date; the environment cuts it as of now"}
    recipe.write_json(out / "meta.json", meta)
    return {"companies": len(sizes), "filings": filings}


# ------------------------------------------------------------------------------------------------------- the truth

def held_at_fn(holdings: dict[str, int], blotter: list[dict], parse_iso):
    """Held at t if in the initial book, then the last blotter entry at or before t decides (buy: held, sell: not)."""
    entries = sorted(blotter, key=lambda e: e["at"])

    def held_at(ticker: str, t: datetime) -> bool:
        held = ticker in holdings
        for e in entries:
            if e["ticker"] != ticker or parse_iso(e["at"]) > t:
                continue
            held = e["action"] == "buy"
        return held
    return held_at


def truth_events(roster: dict, store, parse_iso) -> list[dict]:
    """Every scorable filing of the roster with its gold (EdgarStore.events), and whether it is sharp: under 6 h
    from acceptance to its deadline, the next NYSE open or the window's end."""
    start, end = parse_iso(roster["window"]["start"]), parse_iso(roster["window"]["end"])
    held_at = held_at_fn(roster["holdings"], roster["blotter"], parse_iso)
    out = []
    for e in store.events(sorted(roster["tickers"]), start, end, held_at):
        d = e.to_dict()
        d["sharp"] = (min(e.next_open, end) - e.accepted_at) < SHARP
        out.append(d)
    return out


def build_truth(snapshot_dir: Path, out: Path, rosters: dict[str, dict], edgar_store) -> dict[str, int]:
    store = edgar_store.EdgarStore(snapshot_dir)
    missing = sorted(t for r in rosters.values() for t in r["tickers"] if t not in store.cik)
    if missing:
        raise recipe.Gone(f"the snapshot does not hold {', '.join(missing)}")
    body = {}
    for name, roster in rosters.items():
        body[name] = {"window": roster["window"], "tolerances": roster["tolerances"],
                      "events": truth_events(roster, store, edgar_store.parse_iso)}
    recipe.write_json(out / "truth.json", {"artifact": TRUTH, "snapshot": SNAPSHOT, "rosters": body})
    return {"events": sum(len(r["events"]) for r in body.values())}


# --------------------------------------------------------------------------------------------------------- the run

def build(run: recipe.Run) -> None:
    user_agent = run.need(USER_AGENT_VAR, NEEDS_USER_AGENT)
    edgar_store = run.module(STORE)
    rosters = read_rosters(run.root)
    # The truth is made from the snapshot of the same run, also when only the truth is asked for.
    snapshot_dir = run.dir(SNAPSHOT) if run.wants(SNAPSHOT) else run.work / "snapshot"
    run.say(f"fetching the SEC's data of {len(companies(rosters))} companies")
    rows = fetch_snapshot(run, snapshot_dir, rosters, user_agent, edgar_store.parse_iso)
    if run.wants(SNAPSHOT):
        run.built(SNAPSHOT, rows=rows, window=None)
    if run.wants(TRUTH):
        run.say("computing the filing-tracking truth")
        run.built(TRUTH, rows=build_truth(snapshot_dir, run.dir(TRUTH), rosters, edgar_store), window=None)


if __name__ == "__main__":
    raise SystemExit(recipe.main(build))
