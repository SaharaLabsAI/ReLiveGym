"""The Reddit recipe (worlds/relivegym/reddit/build/recipe.py) without the network: made-up answers of the archive's
shape read into the store's rows and cut to the window, and each truth built from a made-up store. Every post,
comment, user name and text here is made up."""
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from rgym import recipe

ROOT = Path(__file__).resolve().parents[3]
RECIPE = ROOT / "worlds" / "relivegym" / "reddit" / "build" / "recipe.py"
NAMES = ("relivegym-reddit-ai-cascades-2026h1-v2", "relivegym-reddit-popularity-truth-v2",
         "relivegym-reddit-digest-truth-v2")
H = 3600


def ts(text):
    return int(datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp())


@pytest.fixture(scope="module")
def r():
    return recipe.load_module(RECIPE, "reddit_recipe")


def post(pid, sub, at):
    return {"id": pid, "name": f"t3_{pid}", "subreddit": sub, "author": f"user_{pid}", "title": f"Made-up title {pid}",
            "selftext": "made-up text", "url": f"https://example.org/{pid}", "domain": "example.org", "is_self": True,
            "over_18": False, "link_flair_text": None, "created_utc": ts(at), "score": 7, "num_comments": 3,
            "retrieved_on": ts(at) + 60}


def comment(cid, link, parent, at):
    return {"id": cid, "link_id": f"t3_{link}", "parent_id": parent, "author": f"user_{cid}", "body": f"made-up {cid}",
            "created_utc": at, "score": 1}


def archive(posts, comments):
    """A stand-in for the archive's two endpoints: rows after `after` and before `before` (both bounds exclusive),
    ascending, `limit` to a page."""
    def answer(url, headers, timeout):
        u, q = urlsplit(url), {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        if u.path == "/api/posts/search":
            rows = [p for p in posts if p["subreddit"].lower() == q["subreddit"]]
        else:
            rows = [c for c in comments if c["link_id"] == "t3_" + q["link_id"]]
        rows = sorted((x for x in rows if x["created_utc"] > int(q.get("after", -1))
                       and x["created_utc"] < int(q.get("before", 2 ** 40))), key=lambda x: (x["created_utc"], x["id"]))
        answer.asked.append(dict(headers))
        return 200, {}, json.dumps({"data": rows[:int(q["limit"])]}).encode()
    answer.asked = []
    return answer


def test_made_up_answers_become_the_stores_rows_cut_to_the_window(r, tmp_path, monkeypatch):
    monkeypatch.setattr(r, "PAGE", 2)                    # three OpenAI posts on the day: two pages
    day = "2026-04-02T"
    posts = [post("a1", "OpenAI", day + "00:00:00Z"), post("a2", "OpenAI", day + "09:00:00Z"),
             post("a3", "OpenAI", day + "23:59:59Z"), post("b1", "ClaudeAI", day + "10:00:00Z"),
             post("x1", "grok", "2026-04-01T23:59:59Z"), post("x2", "OpenAI", "2026-04-03T00:00:00Z")]
    t = ts(day + "00:00:00Z")
    comments = [comment("c1", "a1", "t3_a1", t + H), comment("c2", "a1", "t1_c1", t + 2 * H),
                comment("c3", "a1", "t1_gone", t + 3 * H), comment("c0", "a1", "t3_a1", t),
                comment("c9", "a1", "t3_a1", t + 8 * 86400),              # past the seven days: not kept
                comment("d1", "b1", "t3_b1", t + 30 * H)]                 # after the window's end: kept
    fake = archive(posts, comments)
    run = recipe.Run(tmp_path / "out", tmp_path / "work", NAMES,
                     (recipe.parse_instant("2026-04-02T06:00:00Z"), recipe.parse_instant("2026-04-02T18:00:00Z")),
                     ROOT, transport=fake, sleep=lambda s: None, log=lambda line: None)
    r.build(run)

    assert all(h == {"User-Agent": recipe.client_name(), "Accept-Encoding": "gzip"} for h in fake.asked)
    store = tmp_path / "out" / NAMES[0] / "reddit.sqlite"
    con = sqlite3.connect(store)
    # the posts of the whole UTC day, in (created_utc, id) order; no vote score or comment count anywhere
    assert [row[0] for row in con.execute("SELECT root_id FROM roots ORDER BY rowid")] == ["a1", "a2", "b1", "a3"]
    assert con.execute("SELECT * FROM roots WHERE root_id = 'b1'").fetchone() == (
        "b1", "ClaudeAI", "user_b1", "Made-up title b1", "made-up text", "https://example.org/b1", "example.org", 1,
        None, 0, ts(day + "10:00:00Z"))
    cols = {c[1] for table in ("roots", "comments") for c in con.execute(f"PRAGMA table_info({table})")}
    assert not cols & {"score", "num_comments", "retrieved_on"}
    # the tree: the post's own node first at a tie, the prefixes stripped, the orphan kept, the eighth day cut
    assert con.execute("SELECT id, parent_id, kind, created_utc FROM comments WHERE root_id = 'a1' ORDER BY rowid").fetchall() == [
        ("a1", None, "root", t), ("c0", "a1", "comment", t), ("c1", "a1", "comment", t + H),
        ("c2", "c1", "comment", t + 2 * H), ("c3", "gone", "comment", t + 3 * H)]
    meta = dict(con.execute("SELECT key, value FROM meta"))
    assert json.loads(meta["source_build_stats"])["window"]["after"] == t
    assert (meta["roots"], meta["comments"], meta["orphan_comments"], meta["frontier"]) == ("4", "5", "1", str(t + 30 * H))
    con.close()

    # the environment reads it: its counts are the store's
    env = recipe.load_module(ROOT / "worlds" / "relivegym" / "reddit" / "reddit_env.py", "reddit_env_for_recipe")
    served = env.Store(store)
    assert served.count("a1", t + 2 * H) == 3 and served.roots == 4

    report = run.report()
    day_window = {"start": "2026-04-02T00:00:00Z", "end": "2026-04-03T00:00:00Z"}
    assert report["built"][NAMES[0]] == {"window": day_window, "rows": {"posts": 4, "comments": 5}}
    assert report["built"][NAMES[1]]["window"] == day_window
    # one day holds no scored digest day: its candidate window starts the day before
    assert "no scored day" in report["skipped"][NAMES[2]]


def test_comments_that_share_a_second_across_a_page_edge_are_all_kept_and_a_window_outside_the_span_is_refused(
        r, tmp_path, monkeypatch):
    monkeypatch.setattr(r, "PAGE", 3)                    # c2 ends the first page; c3 shares its second
    t = ts("2026-04-02T10:00:00Z")
    posts = [post("a1", "OpenAI", "2026-04-02T10:00:00Z")]
    comments = [comment("c0", "a1", "t3_a1", t + 30)] + [comment(c, "a1", "t3_a1", t + 60) for c in ("c1", "c2", "c3")] \
        + [comment("c4", "a1", "t3_a1", t + 120)]
    run = recipe.Run(tmp_path / "out", tmp_path / "work", NAMES[:1],
                     (recipe.parse_instant("2026-04-02T00:00:00Z"), recipe.parse_instant("2026-04-03T00:00:00Z")),
                     ROOT, transport=archive(posts, comments), sleep=lambda s: None, log=lambda line: None)
    r.build(run)
    con = sqlite3.connect(tmp_path / "out" / NAMES[0] / "reddit.sqlite")
    assert [x[0] for x in con.execute("SELECT id FROM comments WHERE kind = 'comment' ORDER BY rowid")] == \
        ["c0", "c1", "c2", "c3", "c4"]
    con.close()

    fake = archive([], [])
    run = recipe.Run(tmp_path / "out2", tmp_path / "work2", NAMES[:1],
                     (recipe.parse_instant("2027-01-01T00:00:00Z"), recipe.parse_instant("2027-01-02T00:00:00Z")),
                     ROOT, transport=fake, sleep=lambda s: None, log=lambda line: None)
    with pytest.raises(recipe.Usage, match="outside the store's span"):
        r.build(run)
    assert fake.asked == []


def made_up_store(r, path, window, trees):
    """A store of made-up posts: trees = [(post id, subreddit, created, [comment times])]."""
    rows = []
    for pid, sub, created, times in sorted(trees, key=lambda x: (x[2], x[0])):
        root = (pid, sub, f"user_{pid}", "Made-up title", None, None, None, 1, None, 0, created)
        rows.append((root, r.node_rows(pid, created, [comment(f"{pid}c{i}", pid, f"t3_{pid}", at)
                                                      for i, at in enumerate(times)])))
    return r.write_store(path, rows, NAMES[0], window, "made up")


def test_the_popularity_truth_from_a_made_up_store(r, tmp_path):
    start, end = ts("2026-04-01T00:00:00Z"), ts("2026-04-03T00:00:00Z")
    trees = [("h1", "OpenAI", start - 2 * 86400, [start - 2 * 86400 + 60]),                # history
             ("p1", "OpenAI", start + H, [start + 2 * H, start + 25 * H, start + 25 * H + 1]),  # +24 h counts, +24 h 1 s not
             ("p2", "grok", start + 2 * H, [start + 3 * H, start + 4 * H]),
             ("p3", "grok", start + 30 * H, [])]
    made_up_store(r, tmp_path / "s.sqlite", (start - 3 * 86400, end), trees)
    variant = {"window": {"start": "2026-04-01T00:00:00Z", "end": "2026-04-03T00:00:00Z"}, "history_days": 7,
               "horizon_hours": 24, "decay_hours": 6, "daily_cap": 1, "page_size": 50, "tail_min_desc": 2}
    out = tmp_path / "truth"
    assert r.popularity_truth(tmp_path / "s.sqlite", out, NAMES[1], {"apr": variant}) == {"labels": 4}

    grader = recipe.load_module(ROOT / "tasks" / "relivegym" / "popularity-prediction" / "grader" / "grader.py", "rp_grader_for_recipe")
    labels, truth = grader.load_truth(out)
    assert {k: v.descendants for k, v in labels.items()} == {"h1": 1, "p1": 2, "p2": 2, "p3": 0}
    # the store starts three days before the window: the coverage is cut to it
    assert truth["coverage"] == {"start": "2026-03-29T00:00:00Z", "end": "2026-04-03T00:00:00Z", "rows": 4}
    f = truth["variants"]["apr"]["figures"]
    assert (f["posts"], f["history_posts"], f["tail_posts"], f["cap_denominator"], f["days"]) == (
        3, 1, 2, 1, {"2026-04-01": 2})
    assert truth["world"]["roots"] == "4"


def test_the_digest_truth_from_a_made_up_store(r, tmp_path):
    start, end = ts("2026-04-01T00:00:00Z"), ts("2026-04-03T00:00:00Z")
    noon = ts("2026-04-02T12:00:00Z")
    trees = [("a", "OpenAI", start + 13 * H, [start + 14 * H, noon - 60, noon + 30 * 60]),  # popular, scored on 04-02
             ("b", "ClaudeAI", start + 8 * H, [start + 9 * H, start + 10 * H]),          # popular, before the candidates
             ("c", "grok", start + 37 * H, [start + 38 * H])]                            # not popular
    made_up_store(r, tmp_path / "s.sqlite", (start, end), trees)
    cell = {"window": {"start": "2026-04-01T00:00:00Z", "end": "2026-04-05T00:00:00Z"}, "history_days": 7,
            "horizon_hours": 24, "digest_hour_utc": 12, "delivery_window_hours": 1, "lookback_hours": 24,
            "digest_size": 10, "popular_min_desc": 2, "page_size": 50}
    grader = recipe.load_module(ROOT / "tasks" / "relivegym" / "daily-digest" / "grader" / "grader.py", "dd_grader_for_recipe")
    out = tmp_path / "truth"
    assert r.digest_truth(tmp_path / "s.sqlite", out, NAMES[2], cell, grader) == {"labels": 2, "scored_days": 1}

    rows = [json.loads(line) for line in (out / "labels.jsonl").read_text().splitlines()]
    assert [(x["root_id"], x["descendants"], x["day"]) for x in rows] == [("b", 2, None), ("a", 3, "2026-04-02")]
    meta = json.loads((out / "meta.json").read_text())
    # the window is cut to the store's two days, and the grader takes the truth for the days it scores there
    assert meta["window"] == {"start": "2026-04-01T00:00:00Z", "end": "2026-04-03T00:00:00Z"}
    assert meta["per_day"] == [{"day": "2026-04-02", "popular": 1, "sure_at_open": 1, "sure_at_close": 1}]
    cfg = {**cell, "window": meta["window"]}
    assert set(grader.load_truth(out, cfg, r.scored_days(grader, cfg, start, end))) == {"a", "b"}
    assert (out / "README.txt").is_file()


def test_the_recipes_cells_agree_with_the_environment_and_every_variant_of_the_two_tasks():
    """The recipe takes the tasks' parameters from build/cells.yaml; the agent and the grader take them from the
    environment's config and each variant's window. Every variant must see the values its truth was built with."""
    import yaml
    cells = yaml.safe_load((RECIPE.parent / "cells.yaml").read_text(encoding="utf-8"))
    config = yaml.safe_load((RECIPE.parents[1] / "env.yaml").read_text(encoding="utf-8"))["config"]
    for kind, task in (("popularity", "popularity-prediction"), ("digest", "daily-digest")):
        doc = yaml.safe_load((ROOT / "tasks" / "relivegym" / task / "task.yaml").read_text(encoding="utf-8"))
        top = doc["world"]["environments"]["reddit"].get("config") or {}
        for name, variant in doc["variants"].items():
            cell = cells[kind].get(name) or (next(iter(cells[kind].values())) if len(cells[kind]) == 1 else None)
            assert cell is not None, (task, name)
            seen = {**config, **top, **variant["environments"]["reddit"]["config"]}
            assert {k: seen.get(k) for k in cell} == cell, (task, name)
