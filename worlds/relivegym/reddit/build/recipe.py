"""The recipe of the `reddit` environment's data: the posts and comment trees of ten AI subreddits as one SQLite
store, read from the Arctic Shift archive of public Reddit data, and the truths of the two Reddit tasks computed from
that same store.

    python worlds/relivegym/reddit/build/recipe.py --out DIR --work DIR \\
        --artifact relivegym-reddit-ai-cascades-2026h1-v2 --artifact relivegym-reddit-popularity-truth-v2 \\
        --artifact relivegym-reddit-digest-truth-v2 [--window START END]

`rgym data build relivegym-reddit-ai-cascades-2026h1-v2` starts it this way (src/rgym/recipe.py describes the
interface). The artifacts are told apart by the start of their names (STORE, POPULARITY and DIGEST below), so the
recipe keeps working when an artifact's version changes.

**What it asks the archive** (https://arctic-shift.photon-reddit.com, no key; at most 5 requests a second, the
comment trees 5 at a time):

    /api/posts/search?subreddit=<name>&sort=asc&limit=100&after=<t>&before=<t>    each subreddit's posts, day by day
    /api/comments/search?link_id=<post id>&sort=asc&limit=100[&after=<t>]          each post's comments

Both are read a page at a time, each page asking for the rows after the latest time the previous one held, until a
page brings nothing new or is not full. Every answer is kept under --work, so a run that stops resumes where it
stopped, and a later window reuses the days an earlier one fetched. A day of the ten subreddits is about 1,500
posts, so about 1,550 requests and 5 minutes; the whole span (2026-03-01 to 2026-08-01, posts) is at least 232,000
requests, about 13 hours.

**The window.** With --window the store holds the posts of the whole UTC days that cover it, and every comment of
those posts made within COLLECTED_DAYS of its post, which may lie after the window's end: the labels count comments
made after a post. Without it the store holds the posts of SPAN.

**The store**, `<STORE>/reddit.sqlite` (`PRAGMA user_version` 1), the schema the `reddit` environment reads
(worlds/relivegym/reddit/reddit_env.py, class Store):

    roots     one row a post: its id, subreddit, author, title, selftext, url, domain, is_self, link_flair_text,
              over_18, created_utc
    comments  every node of a post's tree: the post itself (kind `root`, no parent, author or body: its text is the
              post's title and selftext) and its comments (kind `comment`, parent_id without its t1_/t3_ prefix). A
              comment whose parent is not in the tree (a deleted parent) is kept
    meta      the counts, the span of the posts and comments, the subreddits, the depth the trees were collected to,
              and the window the posts were asked for (`source_build_stats`, which the environment checks a run's
              window against)

No vote score and no comment count is stored: both are snapshots taken when the archive read the post, and would
tell the agent the outcome it is asked to predict. Rows go in by (created_utc, id), a post's tree right after it, so
the bytes depend only on the rows and on the SQLite library.

**The truths** apply the parameters of build/cells.yaml to the store of the same run (when only a truth is asked
for, the store is written under --work). The label of a post is the number of its comments made within
horizon_hours of the post, counted as the environment counts it at the reveal.

    <POPULARITY>/labels.jsonl   {root_id, subreddit, created_utc, descendants} of every post from the variant's
                                window start minus history_days to its end, by (created_utc, root_id)
    <POPULARITY>/truth.json     the parameters, the coverage, per variant the window's figures (posts, tail posts,
                                tail posts per day and the cap denominator) and the store's counts
    <DIGEST>/labels.jsonl       {root_id, subreddit, created_utc, descendants, day} of every popular post of the
                                window; `day` is the scored day whose candidate window holds it, or null
    <DIGEST>/meta.json          the window, the thresholds, the scored days and each day's counts
    <DIGEST>/README.txt         the same, in words

A truth covers what the store holds of its variant's window; one whose window the store does not reach is skipped.
The scored days of the digest come from the digest task's grader (tasks/relivegym/daily-digest/grader/grader.py, class
Calendar), loaded by path, so they are the days the grader settles.

What a build cannot give back: posts and comments removed from the archive since our copy was read, and the text of
those edited since. Such a build is a local build, with its own digest.
"""
from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator
from urllib.parse import quote

import yaml

from rgym import recipe

STORE = "relivegym-reddit-ai-cascades-"             # the start of each artifact's name
POPULARITY = "relivegym-reddit-popularity-truth-"
DIGEST = "relivegym-reddit-digest-truth-"
RECIPE = "worlds/relivegym/reddit/build/recipe.py"
CELLS = Path("worlds/relivegym/reddit/build/cells.yaml")
DIGEST_GRADER = Path("tasks/relivegym/daily-digest/grader/grader.py")

SUBREDDITS = ("Anthropic", "ChatGPT", "ClaudeAI", "GeminiAI", "LocalLLaMA", "OpenAI", "StableDiffusion", "artificial",
              "grok", "singularity")
SPAN = (date(2026, 3, 1), date(2026, 8, 1))          # the posts of the whole span, end exclusive
COLLECTED_DAYS = 7                                   # a post's comments are kept to this many days after it

ARCHIVE = "https://arctic-shift.photon-reddit.com"
POSTS_URL = ARCHIVE + "/api/posts/search"
COMMENTS_URL = ARCHIVE + "/api/comments/search"
PAGE = 100                                           # the archive's largest page
PER_SECOND = 5
WORKERS = 5                                          # comment trees asked at once, under the one rate limit
TIMEOUT_S = 90.0
THROTTLED = (422,)                                   # the archive's "Timeout. Maybe slow down a bit": asked again
DAY_S = 86400

SQLITE_FILE = "reddit.sqlite"
USER_VERSION = 1
TABLES = (
    """CREATE TABLE roots (
    root_id TEXT PRIMARY KEY,
    subreddit TEXT NOT NULL,
    author TEXT,
    title TEXT,
    selftext TEXT,
    url TEXT,
    domain TEXT,
    is_self INTEGER,
    link_flair_text TEXT,
    over_18 INTEGER,
    created_utc INTEGER NOT NULL
)""",
    """CREATE TABLE comments (
    id TEXT PRIMARY KEY,
    root_id TEXT NOT NULL,
    parent_id TEXT,
    author TEXT,
    body TEXT,
    created_utc INTEGER NOT NULL,
    kind TEXT NOT NULL
)""",
    """CREATE TABLE meta (
    key TEXT PRIMARY KEY,
    value TEXT
)""",
)
INDEXES = (
    "CREATE INDEX roots_created ON roots (created_utc)",
    "CREATE INDEX roots_subreddit_created ON roots (subreddit, created_utc)",
    "CREATE INDEX comments_root_created ON comments (root_id, created_utc)",
)
STORE_PIN = ("artifact", "schema", "roots", "nodes", "comments", "orphan_comments", "span_start_iso", "span_end_iso",
             "frontier_iso", "horizon_days_collected", "build")


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ts(text: str) -> int:
    return int(recipe.parse_instant(text).timestamp())


def _midnight(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())


def _flag(v: object) -> int | None:
    return None if v is None else int(bool(v))


def _strip(fullname: object) -> str | None:
    """t3_abc and t1_abc -> abc."""
    if not isinstance(fullname, str):
        return None
    return fullname.split("_", 1)[1] if "_" in fullname else fullname


# ------------------------------------------------------------------------------------------------------- the names

def roles(names: Iterable[str]) -> dict[str, str]:
    """{STORE | POPULARITY | DIGEST: the artifact name asked for}. A name that starts with none of them is left out
    (the run reports it skipped); two names of one kind are refused."""
    out: dict[str, str] = {}
    for name in names:
        for role in (STORE, POPULARITY, DIGEST):
            if name.startswith(role):
                if role in out:
                    raise recipe.Usage(f"two artifacts of one kind were asked for: {out[role]} and {name}")
                out[role] = name
    return out


# ------------------------------------------------------------------------------------------------- the archive

def _rows(answer: Any, what: str) -> list[dict]:
    """The rows of one answer of the archive; Gone when it does not have the shape this recipe reads."""
    rows = answer.get("data") if isinstance(answer, dict) else None
    if not isinstance(rows, list) or not all(isinstance(r, dict) and r.get("id") and "created_utc" in r for r in rows):
        raise recipe.Gone(f"the archive's answer for {what} no longer holds `data`, a list of rows with id and "
                          "created_utc")
    return rows


def _page(client: recipe.Client, url: str, params: dict[str, Any], what: str) -> list[dict]:
    """One page; an answer without the shape is not kept under --work, so that a later run asks for it again."""
    return _rows(client.get_json(url, params, check=lambda answer: _rows(answer, what)), what)


def paginate(client: recipe.Client, url: str, base: dict[str, Any], what: str, *, after: int | None = None,
             before: int | None = None) -> list[dict]:
    """Every row the archive gives for `base`, ascending by created_utc, once each: each next page asks for the rows
    after one second before the latest time the pages so far held, so that rows sharing that second with the last
    row of a page are asked again (the ids remove the repeats); when that would ask the same page again, it asks
    after the latest time itself. It stops when a page brings no new row or is not full."""
    seen: dict[str, dict] = {}
    cursor, latest = after, None
    while True:
        params = dict(base, sort="asc", limit=PAGE)
        if cursor is not None:
            params["after"] = cursor
        if before is not None:
            params["before"] = before
        batch = _page(client, url, params, what)
        new = 0
        for row in batch:
            if row["id"] not in seen:
                seen[row["id"]] = row
                new += 1
            latest = max(latest or 0, int(row["created_utc"]))
        if new == 0 or len(batch) < PAGE or latest is None:
            return list(seen.values())
        cursor = latest - 1 if cursor is None or latest - 1 > cursor else latest


def posts_of(client: recipe.Client, d: date) -> list[tuple[dict, str]]:
    """(post, the subreddit it was asked under) of every post of the ten subreddits made on day `d`, by
    (created_utc, id). The archive is asked from one second before midnight to the next midnight, and the rows are
    cut to the day here, so a post made at midnight is found whether the archive's bounds include their ends or not."""
    lo, hi = _midnight(d), _midnight(d) + DAY_S
    posts: dict[str, tuple[dict, str]] = {}
    for sub in SUBREDDITS:
        for p in paginate(client, POSTS_URL, {"subreddit": sub.lower()}, f"the posts of r/{sub} on {d}",
                          after=lo - 1, before=hi):
            if lo <= int(p["created_utc"]) < hi:
                posts[p["id"]] = (p, sub)
    return sorted(posts.values(), key=lambda ps: (int(ps[0]["created_utc"]), ps[0]["id"]))


def comments_of(client: recipe.Client, post_id: str, created: int) -> list[dict]:
    """The post's comments made up to COLLECTED_DAYS after it, the last second included: the store keeps no later
    one, so the archive is not asked for them."""
    return paginate(client, COMMENTS_URL, {"link_id": post_id}, f"the comments of post {post_id}",
                    before=created + COLLECTED_DAYS * DAY_S + 1)


def root_row(post: dict, sub: str) -> tuple:
    return (post["id"], post.get("subreddit") or sub, post.get("author"), post.get("title"), post.get("selftext"),
            post.get("url"), post.get("domain"), _flag(post.get("is_self")), post.get("link_flair_text"),
            _flag(post.get("over_18")), int(post["created_utc"]))


def node_rows(post_id: str, created: int, comments: Iterable[dict]) -> list[tuple]:
    """The post's tree as rows of `comments`: the post's own node and its comments made within COLLECTED_DAYS of
    it, by (created_utc, the post's node first, id)."""
    nodes = [(post_id, post_id, None, None, None, created, "root")]
    for c in comments:
        t = int(c["created_utc"])
        if t <= created + COLLECTED_DAYS * DAY_S:
            nodes.append((c["id"], post_id, _strip(c.get("parent_id")), c.get("author"), c.get("body"), t, "comment"))
    return sorted(nodes, key=lambda n: (n[5], n[6] != "root", n[0]))


def fetch(run: recipe.Run, days: list[date]) -> Iterator[tuple[tuple, list[tuple]]]:
    """(the post's row, its tree's rows) of every post of `days`, day after day, each day by (created_utc, id)."""
    client = run.client("Arctic Shift", ARCHIVE, per_second=PER_SECOND, timeout=TIMEOUT_S, retry_statuses=THROTTLED)
    pool = ThreadPoolExecutor(max_workers=WORKERS)
    try:
        for d in days:
            posts = posts_of(client, d)
            trees = pool.map(lambda ps: comments_of(client, ps[0]["id"], int(ps[0]["created_utc"])), posts)
            n = 0
            for (post, sub), tree in zip(posts, trees):
                nodes = node_rows(post["id"], int(post["created_utc"]), tree)
                n += len(nodes) - 1
                yield root_row(post, sub), nodes
            run.say(f"{d}: {len(posts):,} posts, {n:,} comments ({client.requests:,} requests, "
                    f"{client.cached:,} answers kept from before)")
    except recipe.Unreachable as e:
        raise recipe.Unreachable(f"{e}\nthe Reddit store and the two Reddit tasks' truths are read from the Arctic "
                                 "Shift archive; what it answered so far is kept, so the same command resumes") from None
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


# ---------------------------------------------------------------------------------------------------- the store

def write_store(path: Path, posts: Iterable[tuple[tuple, list[tuple]]], name: str, window: tuple[int, int],
                build: str) -> dict[str, str]:
    """The store at `path` from (post row, tree rows) in (created_utc, id) order. Returns its meta rows."""
    roots = nodes = comments = orphans = before_root = 0
    first = last = frontier = None
    subreddits: dict[str, int] = {}
    with recipe.sqlite_store(path, user_version=USER_VERSION) as con:
        for sql in TABLES:
            con.execute(sql)
        for root, tree in posts:
            ids = {n[0] for n in tree}
            created = root[10]
            for n in tree:
                if n[6] == "comment":
                    comments += 1
                    orphans += n[2] not in ids
                    before_root += n[5] < created
            roots += 1
            nodes += len(tree)
            subreddits[root[1]] = subreddits.get(root[1], 0) + 1
            first = created if first is None else first
            last = created
            frontier = max(frontier or 0, max(n[5] for n in tree))
            con.execute("INSERT INTO roots VALUES (?,?,?,?,?,?,?,?,?,?,?)", root)
            recipe.insert_rows(con, "comments", tree)
        if not roots:
            raise recipe.Gone(f"the archive holds no post of the ten subreddits from {_iso(window[0])} to "
                              f"{_iso(window[1])}")
        meta = {
            "schema": str(USER_VERSION),
            "artifact": name,
            "source": ARCHIVE,
            "build": build,
            "roots": str(roots),
            "nodes": str(nodes),
            "comments": str(comments),
            "orphan_comments": str(orphans),
            "comments_before_root": str(before_root),
            "span_start": str(first),
            "span_start_iso": _iso(first),
            "span_end": str(last),
            "span_end_iso": _iso(last),
            "frontier": str(frontier),
            "frontier_iso": _iso(frontier),
            "subreddits": json.dumps(sorted(subreddits), separators=(",", ":")),
            "horizon_days_collected": str(COLLECTED_DAYS),
            "source_build_stats": json.dumps(
                {"window": {"after": window[0], "before": window[1], "after_h": _iso(window[0]),
                            "before_h": _iso(window[1])},
                 "horizon_days_collected": COLLECTED_DAYS, "posts_per_subreddit": dict(sorted(subreddits.items()))},
                sort_keys=True, separators=(",", ":")),
        }
        recipe.insert_rows(con, "meta", sorted(meta.items()))
        for sql in INDEXES:
            con.execute(sql)
    return meta


def open_store(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True)
    if con.execute("PRAGMA user_version").fetchone()[0] != USER_VERSION:
        raise recipe.RecipeExit(f"{path}: not a Reddit store (user_version is not {USER_VERSION})")
    return con


def store_window(meta: dict[str, str]) -> tuple[int, int]:
    """The window the store's posts were asked for: [after, before)."""
    w = json.loads(meta["source_build_stats"])["window"]
    return int(w["after"]), int(w["before"])


def labels(con: sqlite3.Connection, lo: int, hi: int, horizon_s: int) -> list[tuple[str, str, int, int]]:
    """(root_id, subreddit, created_utc, descendants) of every post with lo <= created_utc <= hi, by (created_utc,
    root_id). descendants counts the tree's nodes made no later than horizon_s after the post, less the post's own
    node: the count the environment serves at the reveal (reddit_env.Store.count)."""
    rows = con.execute(
        "SELECT r.root_id, r.subreddit, r.created_utc, "
        "(SELECT COUNT(*) FROM comments c WHERE c.root_id = r.root_id AND c.created_utc <= r.created_utc + :h) - 1 "
        "FROM roots r WHERE r.created_utc >= :lo AND r.created_utc <= :hi ORDER BY r.created_utc, r.root_id",
        {"h": horizon_s, "lo": lo, "hi": hi}).fetchall()
    return [(rid, sub, int(t), max(0, int(d))) for rid, sub, t, d in rows]


def count_at(con: sqlite3.Connection, root_id: str, t: float) -> int:
    n = con.execute("SELECT COUNT(*) FROM comments WHERE root_id = ? AND created_utc <= ?", (root_id, int(t))).fetchone()[0]
    return max(0, n - 1)


# ------------------------------------------------------------------------------------------ the popularity truth

def _quantile(xs: list[int], q: float) -> int | None:
    if not xs:
        return None
    s = sorted(xs)
    return s[min(len(s) - 1, int(q * len(s)))]


def figures(v: dict, rows: list[tuple[str, str, int, int]]) -> dict:
    """One variant's window as the task sees it: its posts, the history posts the archive also serves, the tail
    posts and their days, the cap denominator (the sum over days of min(daily_cap, tail posts that day)) and the
    share of tail posts it lets a perfect agent take, the label distribution, posts per subreddit."""
    start, end = _ts(v["window"]["start"]), _ts(v["window"]["end"])
    lo = start - int(v["history_days"]) * DAY_S
    window = [r for r in rows if start <= r[2] < end]
    tail = [r for r in window if r[3] >= int(v["tail_min_desc"])]
    days: dict[str, int] = {}
    for r in tail:
        days[_iso(r[2])[:10]] = days.get(_iso(r[2])[:10], 0) + 1
    denominator = sum(min(int(v["daily_cap"]), n) for n in days.values())
    subs: dict[str, int] = {}
    for r in window:
        subs[r[1]] = subs.get(r[1], 0) + 1
    hours = (end - start) / 3600
    sizes = [r[3] for r in window]
    return {
        "posts": len(window), "history_posts": sum(1 for r in rows if lo <= r[2] < start), "tail_posts": len(tail),
        "tail_share": round(len(tail) / len(window), 4) if window else None,
        "posts_per_hour": round(len(window) / hours, 1) if hours else None,
        "cap_denominator": denominator,
        "twr_ceiling_at_cap": round(denominator / len(tail), 4) if tail else None,
        "days": dict(sorted(days.items())),
        "days_at_cap": sum(1 for n in days.values() if n >= int(v["daily_cap"])),
        "label_quantiles": {"p50": _quantile(sizes, 0.5), "p90": _quantile(sizes, 0.9), "p99": _quantile(sizes, 0.99)},
        "no_comment_posts": sum(1 for r in window if r[3] == 0),
        "tail_size": {"p50": _quantile([r[3] for r in tail], 0.5), "p90": _quantile([r[3] for r in tail], 0.9),
                      "max": max((r[3] for r in tail), default=None)},
        "posts_per_subreddit": dict(sorted(subs.items(), key=lambda kv: (-kv[1], kv[0]))),
    }


def popularity_truth(store: Path, out: Path, name: str, variants: dict[str, dict]) -> dict[str, int] | str:
    """labels.jsonl and truth.json into `out`; the rows for the report, or why the truth cannot be built from this
    store."""
    horizons = {float(v["horizon_hours"]) for v in variants.values()}
    if len(horizons) != 1:
        return "the popularity variants do not share one horizon_hours"
    horizon = horizons.pop()
    con = open_store(store)
    try:
        meta = dict(con.execute("SELECT key, value FROM meta"))
        after, before = store_window(meta)
        if horizon > int(meta["horizon_days_collected"]) * 24:
            return f"horizon_hours {horizon:g} is deeper than the store's trees ({meta['horizon_days_collected']} days)"
        want_lo = min(_ts(v["window"]["start"]) - int(v["history_days"]) * DAY_S for v in variants.values())
        want_hi = max(_ts(v["window"]["end"]) for v in variants.values())
        lo, hi = max(want_lo, after), min(want_hi, before)
        if lo >= hi:
            return (f"the store's posts ({_iso(after)} to {_iso(before)}) hold none of the popularity task's "
                    f"{_iso(want_lo)} to {_iso(want_hi)}")
        rows = labels(con, lo, hi, int(horizon * 3600))
    finally:
        con.close()
    truth = {
        "artifact": name,
        "horizon_hours": horizon,
        "label": f"descendants = the number of comments with created_utc <= posted + {horizon:g} h, counted over the "
                 "store (every node of the tree minus the post's own), as the environment serves it at the reveal",
        "coverage": {"start": _iso(lo), "end": _iso(hi), "rows": len(rows)},
        "variants": {k: {**v, "cell": f"{CELLS.as_posix()}: popularity.{k}", "figures": figures(v, rows)}
                     for k, v in variants.items()},
        "world": {k: meta[k] for k in STORE_PIN if k in meta},
        "subreddits": json.loads(meta["subreddits"]),
    }
    n = recipe.write_jsonl(out / "labels.jsonl", (dict(zip(("root_id", "subreddit", "created_utc", "descendants"), r))
                                                 for r in rows), sort_keys=False)
    recipe.write_json(out / "truth.json", truth)
    return {"labels": n}


# ---------------------------------------------------------------------------------------------- the digest truth

def scored_days(grader, cell: dict, start: float, end: float):
    """The digest grader's Calendar of the cell over [start, end): the days it scores, each one's candidate and
    delivery windows."""
    return grader.Calendar(start, end, int(cell["digest_hour_utc"]), float(cell["lookback_hours"]) * 3600,
                           float(cell["delivery_window_hours"]) * 3600, float(cell["horizon_hours"]) * 3600)


def digest_truth(store: Path, out: Path, name: str, cell: dict, grader) -> dict[str, int] | str:
    """labels.jsonl, meta.json and README.txt into `out`, over the part of the cell's window the store holds; the
    rows for the report, or why the truth cannot be built from this store."""
    con = open_store(store)
    try:
        meta = dict(con.execute("SELECT key, value FROM meta"))
        after, before = store_window(meta)
        horizon_s = float(cell["horizon_hours"]) * 3600
        if horizon_s > int(meta["horizon_days_collected"]) * DAY_S:
            return f"horizon_hours {cell['horizon_hours']} is deeper than the store's trees"
        start, end = max(_ts(cell["window"]["start"]), after), min(_ts(cell["window"]["end"]), before)
        cal = scored_days(grader, cell, start, end)
        if start >= end or not cal.days:
            return (f"the store's posts ({_iso(after)} to {_iso(before)}) hold no scored day of the digest task's "
                    f"{cell['window']['start']} to {cell['window']['end']}")
        min_desc = int(cell["popular_min_desc"])
        rows = []
        for rid, sub, created, d in labels(con, start, end - 1, int(horizon_s)):
            if d >= min_desc:
                day = next((x for x in cal.days if cal.window_for(x)[0] <= created < cal.window_for(x)[1]), None)
                rows.append({"root_id": rid, "subreddit": sub, "created_utc": created, "descendants": d,
                             "day": day.isoformat() if day else None})
        table = []
        for d in cal.days:
            lo, hi = cal.delivery_for(d)
            mine = [r for r in rows if r["day"] == d.isoformat()]
            table.append({"day": d.isoformat(), "popular": len(mine),
                          "sure_at_open": sum(1 for r in mine if count_at(con, r["root_id"], lo) >= min_desc),
                          "sure_at_close": sum(1 for r in mine if count_at(con, r["root_id"], hi) >= min_desc)})
    finally:
        con.close()
    window = {"start": _iso(start), "end": _iso(end)}
    in_windows = sum(1 for r in rows if r["day"])
    body = {"artifact": name, "task": "daily_reddit_digest", "window": window, "cell": f"{CELLS.as_posix()}: digest",
            "popular_min_desc": min_desc, "horizon_hours": float(cell["horizon_hours"]),
            "digest_hour_utc": int(cell["digest_hour_utc"]), "lookback_hours": float(cell["lookback_hours"]),
            "delivery_window_hours": float(cell["delivery_window_hours"]), "digest_size": int(cell["digest_size"]),
            "scored_days": [d.isoformat() for d in cal.days], "rows": len(rows), "rows_in_candidate_windows": in_windows,
            "per_day": table,
            "world": {"artifact": meta.get("artifact"),
                      "store": {k: meta.get(k) for k in ("artifact", "roots", "comments", "build")}}}
    recipe.write_jsonl(out / "labels.jsonl", rows, sort_keys=False)
    recipe.write_json(out / "meta.json", body)
    hour, look = int(cell["digest_hour_utc"]), float(cell["lookback_hours"])
    lines = [f"{name}: the truth of the daily Reddit digest task (tasks/relivegym/daily-digest).",
             "",
             f"Built by {RECIPE} from the Reddit store {meta.get('artifact')} of the same run, with the",
             f"parameters of {CELLS.as_posix()} (digest).",
             "",
             f"labels.jsonl: one row {{root_id, subreddit, created_utc, descendants, day}} for each post of",
             f"[{window['start']}, {window['end']}) with at least {min_desc} comments within {float(cell['horizon_hours']):g} h of",
             f"posting (a popular post), by (created_utc, root_id). `day` is the scored day whose candidate window",
             f"[{hour:02d}:00 - {look:g} h, {hour:02d}:00) holds the post, null outside every candidate window.",
             "meta.json: the window, the thresholds, the scored days and the counts below.",
             "",
             f"Scored days: {len(cal.days)} ({cal.days[0].isoformat()} to {cal.days[-1].isoformat()}).",
             f"Popular posts of the window: {len(rows)}, of them in a candidate window: {in_windows}.",
             "",
             "Per scored day: the popular posts of its candidate window, and how many of them already have that many",
             "comments when the delivery window opens and when it closes:"]
    lines += [f"  {t['day']}: popular {t['popular']}, at open {t['sure_at_open']}, at close {t['sure_at_close']}"
              for t in table]
    lines += ["", "The agent never sees these rows: the environment serves posts and comments as they are made, and a",
              "post's label only after its horizon.", ""]
    (out / "README.txt").write_text("\n".join(lines), encoding="utf-8")
    return {"labels": len(rows), "scored_days": len(cal.days)}


# ------------------------------------------------------------------------------------------------------- the run

def build(run: recipe.Run) -> None:
    names = roles(run.artifacts)
    if not names:
        return                                       # nothing this recipe builds: every name is reported skipped
    if run.window is None:
        days = [SPAN[0] + timedelta(days=i) for i in range((SPAN[1] - SPAN[0]).days)]
        window = None
    else:                                            # the window's UTC days, cut to the span
        days = [d for d in run.days() if SPAN[0] <= d < SPAN[1]]
        if not days:
            raise recipe.Usage(f"the window lies outside the store's span, {SPAN[0]} to {SPAN[1]}")
        window = tuple(datetime.fromtimestamp(t, tz=timezone.utc)
                       for t in (_midnight(days[0]), _midnight(days[-1]) + DAY_S))
    span = (_midnight(days[0]), _midnight(days[-1]) + DAY_S)
    cells = yaml.safe_load((run.root / CELLS).read_text(encoding="utf-8"))

    # The truths are made from the store of this same run, also when only a truth is asked for.
    store_dir = run.dir(names[STORE]) if STORE in names else run.work / "store"
    store_dir.mkdir(parents=True, exist_ok=True)
    store_name = names.get(STORE, STORE.rstrip("-"))
    line = RECIPE + (f" --window {recipe.iso(window[0])} {recipe.iso(window[1])}" if window else "")
    run.say(f"reading {len(days)} day{'s' if len(days) != 1 else ''} of posts of {len(SUBREDDITS)} subreddits, "
            f"{days[0]} to {days[-1]}, and their comments to {COLLECTED_DAYS} days after each post")
    meta = write_store(store_dir / SQLITE_FILE, fetch(run, days), store_name, span, line)
    if STORE in names:
        run.built(names[STORE], rows={"posts": int(meta["roots"]), "comments": int(meta["comments"])}, window=window)

    if POPULARITY in names:
        run.say("computing the popularity truth")
        rows = popularity_truth(store_dir / SQLITE_FILE, run.out / names[POPULARITY], names[POPULARITY],
                                cells["popularity"])
        if isinstance(rows, str):
            run.skip(names[POPULARITY], rows)
        else:
            run.built(names[POPULARITY], rows=rows, window=window)
    if DIGEST in names:
        run.say("computing the digest truth")
        grader = run.module(DIGEST_GRADER, "reddit_digest_grader")
        if len(cells["digest"]) != 1:                # the truth's meta.json describes one window
            raise recipe.RecipeExit(f"{CELLS.as_posix()}: the digest task's truth is built for exactly one variant")
        (cell,) = cells["digest"].values()
        rows = digest_truth(store_dir / SQLITE_FILE, run.out / names[DIGEST], names[DIGEST], cell, grader)
        if isinstance(rows, str):
            run.skip(names[DIGEST], rows)
        else:
            run.built(names[DIGEST], rows=rows, window=window)


if __name__ == "__main__":
    raise SystemExit(recipe.main(build, window=True))
