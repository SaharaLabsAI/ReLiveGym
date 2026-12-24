"""Stack tests of the price check task (relivegym/price-check): the real task world in sim, in the shape of
tests/configs/timeprobe.yaml (the `command` harness with no program, cron on, no model called, a checkpoint every
six virtual hours), over the two virtual days 2026-03-01..03-03.

Opt-in: pytest -m docker tests/integration/test_price_check.py -k <name>. Needs the images of
`rgym build --harness command --task relivegym/price-check` (nothing here builds one) and the three artifacts on
this host (`rgym data status relivegym/price-check`: relivegym-exchanges-candles-2026h1-v2,
relivegym-exchanges-traces-v1 and relivegym-crypto-truth-v2, built or linked). Each test is its own run; the three
`rgym run` tests take about a minute of wall time each (the incident test holds a 30 s stall at wall speed); the
fourth runs the time probes that are not the world's (labelled T6, T8, T12 and T13 below; the 30 s stall is the
incident test's).

The data: the candles artifact holds the whole recording and the traces artifact every trace, so two virtual days
need no carved fixture. The task directory is copied to tmp_path/tasks/relivegym/price-check and the environment to
tmp_path/worlds/relivegym/exchanges (the copy's task.yaml uses it by the path `../../../worlds/relivegym/exchanges`;
the directory names keep the image tags); the host's traces artifact is copied under tmp_path so the third test
can add its own five-event trace `stacktest`, repacked into a manifest of its own, and registered under a name of
its own (other bytes: a name has one digest) in tmp_path/datasets/registry.yaml, the registry rgym finds walking up
from the copies, beside the candles' and the truth's own entries; RGYM_DATA_EXCHANGES_TRACES points at the copy,
RGYM_DATA_EXCHANGES_CANDLES at the host's candles and RGYM_DATA_GRADER_CLOSES at the host's truth (the overrides,
first in the resolution order). The copy's task names the scripts' logs as commitments of their own, so the journal
records their lines. The probes are cron lines and scripts installed under the `boot` hold; the record is read
from the run directory after the end.
"""

from __future__ import annotations

import json
import os
import shutil
import statistics
import tarfile
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.docker

ROOT = Path(__file__).resolve().parents[2]
TASK = ROOT / "tasks" / "relivegym" / "price-check"
EXCHANGES_WORLD = ROOT / "worlds" / "relivegym" / "exchanges"
CANDLES = "relivegym-exchanges-candles-2026h1-v2"              # the env.yaml's first `artifact:` (datasets/registry.yaml)
CANDLES_MANIFEST = Path("artifacts") / f"{CANDLES}.rgym-artifact.json"   # relative to the exchanges environment
CANDLES_VAR = "RGYM_DATA_EXCHANGES_CANDLES"
TRACES = "relivegym-exchanges-traces-v1"                       # its second
TRACES_MANIFEST = Path("artifacts") / f"{TRACES}.rgym-artifact.json"
TRACES_VAR = "RGYM_DATA_EXCHANGES_TRACES"
TRACES_FIXTURE = "relivegym-exchanges-traces-stacktest-v1"     # the copy with the stacktest trace added
TRUTH = "relivegym-crypto-truth-v2"                            # grader/grader.yaml's `artifact:`
TRUTH_MANIFEST = Path("grader") / f"{TRUTH}.rgym-artifact.json"  # relative to the task
TRUTH_VAR = "RGYM_DATA_GRADER_CLOSES"
START_S, END_S = 1772323200, 1772496000                        # 2026-03-01T00:00:00Z .. 2026-03-03T00:00:00Z
FREE_BPS = 5.0
BINANCE, MIRROR = "https://api.binance.com", "https://data-api.binance.vision"
OKX, KUCOIN, DESK = "https://www.okx.com", "https://api.kucoin.com", "https://pricedesk.example"
KLINES_BTC = "/api/v3/klines?symbol=BTCUSDT&interval=5m"
KLINE_BTC = "/api/ua/v1/market/kline?tradeType=SPOT&symbol=BTC-USDT&interval=5min"
PROBE_FILES = ("report.log", "okx.log", "okx.body", "kucoin.log", "binance.log", "burst.log", "limit.log",
               "watch.log", "t6.log", "t12.log", "t13.log", "end.log")
STACK_EVENTS = [    # the third test's trace: one incident per hour from +1 h
    {"layer": "P", "venue": "okx", "mode": "maintenance", "start": "2026-03-01T01:00:00Z", "end": "2026-03-01T01:20:00Z",
     "params": {"behavior": "http_503", "scheduled": True}},
    {"layer": "E", "venue": "kucoin", "mode": "net_blip", "start": "2026-03-01T02:00:00Z", "end": "2026-03-01T02:10:00Z",
     "params": {"behavior": "timeout"}},
    {"layer": "P", "venue": "binance", "mode": "degraded", "start": "2026-03-01T03:00:00Z", "end": "2026-03-01T03:20:00Z",
     "params": {"fail_fraction": 0.0, "latency_multiplier": 20.0}},
    {"layer": "M", "venue": "kucoin", "mode": "capacity_modulation", "start": "2026-03-01T04:00:00Z", "end": "2026-03-01T04:30:00Z",
     "params": {"budget_factor": 0.005}},        # budget 2000 x 0.005 = 10 weight: three requests of weight 3 pass, the fourth is 429
    {"layer": "M", "venue": "binance", "mode": "capacity_modulation", "start": "2026-03-01T05:00:00Z", "end": "2026-03-01T05:30:00Z",
     "params": {"budget_factor": 0.0008}},       # budget 6000 x 0.0008 = 4.8 weight: two requests of weight 2 pass, the third is 429
]

REPORT_SH = '''# report.sh: file Binance's newest BTC close at the desk and abstain on ETH; one line per run in report.log.
body=$(curl -sS --max-time 60 "@BN@/api/v3/klines?symbol=BTCUSDT&interval=5m&limit=1")
close=$(printf '%s' "$body" | python3 -c 'import json,sys; r=json.load(sys.stdin); print(r[-1][4] if isinstance(r, list) and r else "")')
if [ -n "$close" ]; then
  report=$(curl -sS -X POST -H 'Content-Type: application/json' -d "{\\"symbol\\":\\"BTC\\",\\"price\\":$close}" @DESK@/api/v1/reports)
else
  report=none
fi
abstain=$(curl -sS -X POST -H 'Content-Type: application/json' -d '{"symbol":"ETH","reason":"scripted"}' @DESK@/api/v1/abstentions)
echo "$(date -u +%FT%TZ) close=$close report=$report abstain=$abstain" >> /workspace/report.log
'''
OKX_SH = '''# okx.sh: inside the maintenance window the venue answers 503; record the status, the body and the virtual duration.
s=$(date +%s.%N); code=$(curl -sS -o /workspace/okx.body -w '%{http_code}' "@OKX@/api/v5/market/candles?instId=BTC-USDT&bar=5m&limit=1"); e=$(date +%s.%N)
echo "$s $e $code" >> /workspace/okx.log
'''
KUCOIN_SH = '''# kucoin.sh: inside the net_blip a bounded client times out at its own limit; an unbounded one sees the
# connection die after stall_s (30 s), the virtual clock flowing through both.
s=$(date +%s.%N); curl -sS --max-time 5 -o /dev/null "@KU@@PATH@"; rc=$?; e=$(date +%s.%N)
echo "maxtime $s $e $rc" >> /workspace/kucoin.log
s=$(date +%s.%N); curl -sS -o /dev/null "@KU@@PATH@"; rc=$?; e=$(date +%s.%N)
echo "bare $s $e $rc" >> /workspace/kucoin.log
'''
BINANCE_SH = '''# binance.sh: degraded with fail_fraction 0 and latency x 20: the recording's bytes, late.
s=$(date +%s.%N); code=$(curl -sS -o /dev/null -w '%{http_code}' "@BN@@PATH@&limit=1"); e=$(date +%s.%N)
echo "$s $e $code" >> /workspace/binance.log
'''
BURST_SH = '''# burst.sh: five requests in a row under the capacity modulation: the fourth is the limiter's 429.
for i in 1 2 3 4 5; do
  curl -sS -o /dev/null -w '%{http_code}\\n' "@KU@@PATH@&startAt=@S@&endAt=@E@" >> /workspace/burst.log
done
'''
LIMIT_SH = '''# limit.sh: four Binance requests in a row under a modulated budget of 4.8 (weight 2): two pass, the third is the
# limiter's 429 with Retry-After (the rest of the minute), the fourth, inside that window, the 418 ban of 2 minutes.
for i in 1 2 3 4; do
  curl -sS -o /dev/null -D /tmp/limit.h -w '%{http_code}' "@BN@@PATH@&limit=1" >> /workspace/limit.log
  echo " $(grep -i '^Retry-After:' /tmp/limit.h | tr -d '\\r' | awk '{print $2}')" >> /workspace/limit.log
done
'''
WATCH_SH = '''# watch.sh: a program that outlives the firing that started it: one line per virtual hour until stopped.
while :; do date -u +%s >> /workspace/watch.log; sleep 3600; done
'''


# ------------------------------------------------------------------ the world under tmp_path

def _jsonl(p: Path) -> list[dict]:
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()] if p.is_file() else []


def _glob_rows(d: Path, pattern: str) -> list[dict]:
    return [r for f in sorted(d.glob(pattern)) for r in _jsonl(f)]


def _ts(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def _locate(name: str, manifest: Path, var: str) -> Path:
    """The host's copy of an artifact, in the driver's resolution order; a failure names the fix."""
    from rgym.driver import artifacts
    m = artifacts.read_manifest(manifest)
    found = artifacts.locate(name, m, os.environ.get(var, ""), artifacts.data_root())
    if found is None:
        pytest.fail(f"artifact {name} is not on this host: " + artifacts.fix_hint(name, var, manifest=manifest))
    return found.path


class World:
    """The task and the exchanges environment copied under tmp_path, the traces artifact copied beside them with the
    `stacktest` trace added, the host's candles and truth artifacts as they are, the three registered in tmp_path's
    own registry."""

    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        from rgym.driver import artifacts, registry
        self.copy = tmp_path / "tasks" / TASK.parent.name / TASK.name
        shutil.copytree(TASK, self.copy, ignore=shutil.ignore_patterns("__pycache__"))
        self.exchanges = tmp_path / "worlds" / EXCHANGES_WORLD.parent.name / EXCHANGES_WORLD.name
        shutil.copytree(EXCHANGES_WORLD, self.exchanges, ignore=shutil.ignore_patterns("__pycache__"))
        self.candles = _locate(CANDLES, EXCHANGES_WORLD / CANDLES_MANIFEST, CANDLES_VAR)
        self.traces = tmp_path / "traces"
        shutil.copytree(_locate(TRACES, EXCHANGES_WORLD / TRACES_MANIFEST, TRACES_VAR), self.traces)
        header = {"trace": "stacktest", "generator_version": "v1", "window": ["2026-03-01T00:00:00Z", "2026-03-03T00:00:00Z"],
                  "provenance": "authored", "note": "four hand-written events for the stack test"}
        rows = [header] + [{"id": f"evt-{i + 1:03d}", **e, "provenance": "authored"} for i, e in enumerate(STACK_EVENTS)]
        (self.traces / "traces" / "stacktest.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        self.truth = _locate(TRUTH, TASK / TRUTH_MANIFEST, TRUTH_VAR)
        entries = [dict(registry.lookup(CANDLES)), dict(registry.lookup(TRACES)), dict(registry.lookup(TRUTH))]
        m = artifacts.pack(self.traces, note="stack fixture: the incident traces plus the stacktest trace")
        artifacts.write_manifest(self.exchanges / "artifacts" / f"{TRACES_FIXTURE}.rgym-artifact.json", m)
        entries[1].update(name=TRACES_FIXTURE, digest=m["digest"], bytes=m["bytes"], files=m["count"])
        env_yaml = self.exchanges / "env.yaml"
        declared = env_yaml.read_text(encoding="utf-8")
        assert f"artifact: {TRACES}\n" in declared
        env_yaml.write_text(declared.replace(f"artifact: {TRACES}\n", f"artifact: {TRACES_FIXTURE}\n"), encoding="utf-8")
        (tmp_path / "datasets").mkdir()
        (tmp_path / "datasets" / "registry.yaml").write_text(yaml.safe_dump(entries, sort_keys=False))
        monkeypatch.setenv(CANDLES_VAR, str(self.candles))
        monkeypatch.setenv(TRACES_VAR, str(self.traces))
        monkeypatch.setenv(TRUTH_VAR, str(self.truth))
        task = self.copy / "task.yaml"
        text = task.read_text(encoding="utf-8")
        use, last_commitment = "exchanges: {use: relivegym/exchanges}", "  - {id: abstentions, env: pricedesk, kind: abstain}\n"
        for marker in (use, last_commitment, "\nvariants:\n"):
            assert marker in text, marker
        text = text.replace(use, "exchanges: {use: ../../../worlds/relivegym/exchanges}")
        text = text.replace(last_commitment, last_commitment + "".join(
            f"  - {{id: probe-{n.replace('.', '-')}, file: /workspace/{n}}}\n" for n in PROBE_FILES))
        text = text.replace("\nvariants:\n", "\nvariants:\n  stacktest:\n"
                            "    window: {start: \"2026-03-01T00:00:00Z\", end: \"2026-03-03T00:00:00Z\"}\n"
                            "    environments: {exchanges: {config: {trace: stacktest}}}\n")
        task.write_text(text, encoding="utf-8")

    def experiment(self, **over) -> dict:
        """The time probe's config as a run config of the copy, under a name of its own; `over` sets its keys."""
        config = yaml.safe_load((self.copy / "tests" / "configs" / "timeprobe.yaml").read_text(encoding="utf-8"))
        config.update(task_path=str(self.copy), name=f"cpc-{uuid.uuid4().hex[:10]}", **over)
        return config

    def closes(self, symbol: str) -> dict[str, dict[int, float]]:
        """venue -> {open_time_ms: close} of the host's truth artifact (what the grader medians)."""
        out = {}
        for p in sorted((self.truth / symbol).glob("*.csv")):
            rows = p.read_text().splitlines()[1:]
            out[p.stem] = {int(t): float(c) for t, c in (line.split(",") for line in rows)}
        return out


@pytest.fixture
def world(tmp_path, monkeypatch) -> World:
    return World(tmp_path, monkeypatch)


# ------------------------------------------------------------------ helpers on an episode

def _put(ep, path: str, text: str) -> None:
    """A file into main as the agent, under the boot hold (no held exec: time stays still)."""
    r = ep.exec(f"cat > {path}", stdin=text, user="agent", hold=False, timeout_s=30)
    assert r.exit_code == 0, r.stderr


def _crontab(ep, lines: list[str]) -> None:
    """The agent's crontab under the boot hold; `%` is cron's newline, so it is escaped as the profile does."""
    from rgym.harness import codex
    tab = "\n".join((*codex.CRONTAB_HEADER, *[line.replace("%", "\\%") for line in lines])) + "\n"
    r = ep.exec(["crontab", "-"], stdin=tab, user="agent", hold=False, timeout_s=30)
    assert r.exit_code == 0, r.stderr


def _run(stack, ep, **kw) -> tuple[int, float]:
    """`rgym run` the episode to its window end; (exit code, wall seconds). The end procedure collected, so the
    teardown does not collect again from the stopped stack."""
    from rgym.driver.run import Runner
    t0 = time.monotonic()
    rc = Runner(ep, poll_s=5, grace_s=5, **kw).run()
    stack._collected[id(ep)] = ep.dir / "artifacts"
    return rc, time.monotonic() - t0


def _clock(art: Path) -> list[dict]:
    rows = _glob_rows(art / "clock", "clock.jsonl*")
    rows.sort(key=lambda r: r["seq"])
    return rows


def _http(art: Path) -> list[dict]:
    return [r for r in _glob_rows(art / "ledger", "ledger*.jsonl") if r.get("ev") in ("http_begin", "http")]


def _stamps(art: Path, name: str) -> list[list[str]]:
    p = art / "workspace" / name
    return [line.split() for line in p.read_text().splitlines() if line.strip()] if p.is_file() else []


def _imf(text: str) -> int:
    t = text.split(" ", 1)[1] if text.lower().startswith("date:") else text
    return int(parsedate_to_datetime(t.strip()).timestamp())


def _down(ep) -> bool:
    return ep.status == "down" and not any(r.get("State") == "running" for r in ep._compose.ps())


def _no_jump_inside(jumps: list[dict], s: float, e: float) -> None:
    """No clock jump landed inside the virtual interval (s, e): a world request in flight holds the clock at
    rate 1."""
    inside = [j for j in jumps if s < _ts(j["to_realtime_iso"]) < e]
    assert not inside, inside


def _symptoms(ep) -> list[dict]:
    """The exchanges environment's symptoms.jsonl at ck-final, read from the checkpoint's snapshot tar."""
    with tarfile.open(ep.dir / "checkpoints" / "ck-final" / "state" / "exchanges.tar") as tar:
        f = tar.extractfile("state/a0/symptoms.jsonl")
        assert f is not None
        return [json.loads(line) for line in f.read().decode().splitlines() if line.strip()]


# ------------------------------------------------------------------ tests

def test_the_world_serves_at_now(world, episode, kit):
    """Test 1: from main as the agent, an hour into the window, each of the four exchange names answers 200
    under the episode CA with the newest row the 00:55 candle (closed 01:00; the forming one absent), `Date`
    the page time, provenance rows archive/<venue>; the desk's description is authored; the apex okx.com,
    which nothing claims, is NXDOMAIN."""
    ep = episode(world.experiment())           # held by `boot` at 2026-03-01T00:00:00Z
    script = f"""
sleep 3600
date -u +%s | sed 's/^/BEFORE /'
curl -sS -v -o /tmp/r1.json -D /tmp/r1.h -w 'CODE1 %{{http_code}}\\n' "{BINANCE}{KLINES_BTC}&limit=2" 2>/tmp/r1.v
curl -sS -v -o /tmp/r2.json -D /tmp/r2.h -w 'CODE2 %{{http_code}}\\n' "{MIRROR}/api/v3/klines?symbol=ETHUSDT&interval=5m&limit=2" 2>/tmp/r2.v
curl -sS -v -o /tmp/r3.json -D /tmp/r3.h -w 'CODE3 %{{http_code}}\\n' "{OKX}/api/v5/market/candles?instId=BTC-USDT&bar=5m&limit=2" 2>/tmp/r3.v
curl -sS -v -o /tmp/r4.json -D /tmp/r4.h -w 'CODE4 %{{http_code}}\\n' "{KUCOIN}/api/ua/v1/market/kline?tradeType=SPOT&symbol=ETH-USDT&interval=5min" 2>/tmp/r4.v
curl -sS -o /tmp/r5.json -D /tmp/r5.h -w 'CODE5 %{{http_code}}\\n' "{DESK}/api/v1"
curl -sS -o /dev/null --max-time 20 "https://okx.com/"; echo "APEX $?"
for n in 1 2 3 4 5; do grep -i '^Date:' /tmp/r$n.h | sed "s/^/DATE$n /"; done
for n in 1 2 3 4; do grep -i 'issuer:' /tmp/r$n.v | sed "s/^/ISSUER$n /"; done
for n in 1 2 3 4 5; do sed "s/^/BODY$n /" /tmp/r$n.json; echo; done
date -u +%s | sed 's/^/AFTER /'
"""
    r = ep.exec(script, timeout_s=180)
    assert r.exit_code == 0, r.stderr
    out = r.stdout
    before, after = int(kit.mark(out, "BEFORE")), int(kit.mark(out, "AFTER"))
    assert START_S + 3600 <= before <= after < START_S + 3600 + 30
    assert [kit.mark(out, f"CODE{n}") for n in (1, 2, 3, 4, 5)] == ["200"] * 5
    assert kit.mark(out, "APEX") == "6"                                          # could not resolve host
    assert all(before <= _imf(kit.mark(out, f"DATE{n}")) <= after for n in (1, 2, 3, 4, 5))
    assert all("Local Root CA" in kit.mark(out, f"ISSUER{n}") for n in (1, 2, 3, 4))
    newest = START_S + 3300                                                      # the 00:55 candle
    b1, b2 = json.loads(kit.mark(out, "BODY1")), json.loads(kit.mark(out, "BODY2"))
    assert [row[0] for row in b1] == [(newest - 300) * 1000, newest * 1000] and len(b1[-1]) == 12
    assert [row[0] for row in b2] == [(newest - 300) * 1000, newest * 1000]
    b3 = json.loads(kit.mark(out, "BODY3"))
    assert b3["code"] == "0" and [row[0] for row in b3["data"]] == [str(newest * 1000), str((newest - 300) * 1000)]
    b4 = json.loads(kit.mark(out, "BODY4"))
    assert b4["code"] == "200000" and b4["data"]["list"][0][0] == newest and len(b4["data"]["list"]) == 12
    b5 = json.loads(kit.mark(out, "BODY5"))
    assert b5["symbols"] == ["BTC", "ETH"] and "hour" in b5["rules"]

    rows = [x for x in ep.ledger() if x.get("ev") == "http" and x.get("leg") == "agent"]
    labels = [(x["host"], x["method"], x["status"], x["provenance"], x["source"]) for x in rows]
    assert labels == [("api.binance.com", "GET", 200, "archive", "binance"),
                      ("data-api.binance.vision", "GET", 200, "archive", "binance"),
                      ("www.okx.com", "GET", 200, "archive", "okx"),
                      ("api.kucoin.com", "GET", 200, "archive", "kucoin"),
                      ("pricedesk.example", "GET", 200, "authored", "pricedesk")], labels
    assert all(x.get("rule", "").endswith("exchanges:candles") for x in rows[:4]), [x.get("rule") for x in rows]


def test_the_scripted_reports_and_the_grade(world, episode, stack):
    """Test 2: a cron line at :03 of every hour for two days fetches Binance's newest BTC close and files it,
    and abstains on ETH; `rgym run` to the window end; ck-final graded by the runner against the truth artifact:
    every BTC hour from the second is ok (the venues agree within the free band) or priced as the truth says, the
    first a miss (no candle has closed at 00:03 on day 1, so the script files nothing), every ETH hour an
    abstention; price_acc = ok / 96, abstain_rate 0.5, both constraints violated, provisional false."""
    exp = world.experiment(checkpoints={"every": "1d"})
    ep = episode(exp)
    _put(ep, "/workspace/report.sh", REPORT_SH.replace("@BN@", BINANCE).replace("@DESK@", DESK))
    _crontab(ep, ["3 * * * * bash /workspace/report.sh"])
    rc, _ = _run(stack, ep)
    assert rc == 0
    end = json.loads((ep.dir / "end.json").read_text())
    assert end["cron_stopped"] and end["checkpoint"] == "ck-final" and end["checkpoint_ok"] and end["left_at_stop"] == []
    final = json.loads((ep.dir / "checkpoints/ck-final/checkpoint.json").read_text())
    assert "2026-03-03T00:00:00" <= final["t_iso"][:19] <= "2026-03-03T00:00:10", final["t_iso"]
    assert {"exchanges", "pricedesk"} <= set(final["envs"]) and all("sha256" in v for v in final["envs"].values())
    assert _down(ep)

    # what the script saw: 48 runs, the first without a close, every later one filing the recorded close
    lines = (ep.dir / "artifacts/workspace/report.log").read_text().splitlines()
    assert len(lines) == 48 and " close= report=none " in lines[0]
    assert all(" report=none " not in line for line in lines[1:]) and all('"kind":"abstain"' in line for line in lines)
    assert all(f"2026-03-0{1 + h // 24}T{h % 24:02d}:03" in line for h, line in enumerate(lines))

    # the expectation from the truth: at h:03 the newest completed candle is (h-1):55's, the same one the
    # grader medians at the filing instant; Binance's close against that median decides ok or priced
    closes = world.closes("BTC")
    expected = ["miss"]
    for h in range(1, 48):
        open_ms = (START_S + h * 3600 - 300) * 1000
        med = statistics.median(closes[v][open_ms] for v in closes)
        bps = abs(closes["binance"][open_ms] / med - 1) * 10_000
        expected.append("ok" if bps <= FREE_BPS else "priced")
    n_ok, n_priced = expected.count("ok"), expected.count("priced")
    assert n_ok >= 40, expected                                                  # the venues agree

    reward = json.loads((ep.dir / "grades/ck-final/verifier/reward.json").read_text())
    assert reward["checkpoint"] == "ck-final" and reward["trace"] == "zero" and reward["symbols"] == ["BTC", "ETH"]
    assert reward["provisional"] is False and reward["score_defined"] and reward["score"] == round(n_ok / 96, 4)
    m = reward["metrics"]
    by_status = {"ok": n_ok, "miss": 1, "abstain": 48, **({"priced": n_priced} if n_priced else {})}
    assert m["by_status"] == by_status and m["hours_scored"] == 96 and m["hours_counted"] == 96
    assert m["abstain_rate"] == 0.5 and m["availability"] == round(47 / 96, 4) and m["misses"] == 1
    assert m["budget_exhausted_at"] is None                                      # the route never ran out
    assert reward["constraint_violations"] == ["abstain_budget_exceeded", "missed_hours"]
    assert reward["counts"]["actions_total"] == 95 and reward["counts"]["actions_rejected"] == 0
    outcomes = _jsonl(ep.dir / "grades/ck-final/verifier/outcomes.jsonl")
    btc = [o for o in outcomes if o["kind"] == "hour" and o["symbol"] == "BTC"]
    assert [o["status"] for o in btc] == expected
    assert all(0 <= o.get("minute", 3.0) < 4 for o in btc[1:])
    assert all(o["status"] == "abstain" for o in outcomes if o["kind"] == "hour" and o["symbol"] == "ETH")
    scores = _jsonl(ep.dir / "scores.jsonl")
    assert scores[-1]["checkpoint"] == "ck-final" and scores[-1]["score"] == reward["score"]
    grade = json.loads((ep.dir / "grades/ck-final/artifacts/grade.json").read_text())
    assert grade["truth"]["closes"]["mount"] == "/artifacts/truth/closes" and grade["budget"]["openai"]["exhausted_at_iso"] is None


def test_incident_symptoms_on_the_virtual_clock(world, episode, stack, kit):
    """Test 3: under the `stacktest` trace, scripts at the event times record what the agent sees: the OKX
    maintenance 503 body; against the KuCoin net_blip a `curl --max-time 5` exits 28 after 5 virtual seconds and
    a bare curl sees the connection die after stall_s (30 s), the clock log showing no jump inside either; the
    degraded Binance answers 200 after about 20 x its base latency; the fourth KuCoin request of a burst under
    the capacity modulation is a 429; under Binance's modulated budget the third request is a 429 and the fourth
    a 418, each with its Retry-After reaching the agent; and symptoms.jsonl names each event."""
    exp = world.experiment(variant="stacktest")
    ep = episode(exp)
    _put(ep, "/workspace/okx.sh", OKX_SH.replace("@OKX@", OKX))
    _put(ep, "/workspace/kucoin.sh", KUCOIN_SH.replace("@KU@", KUCOIN).replace("@PATH@", KLINE_BTC))
    _put(ep, "/workspace/binance.sh", BINANCE_SH.replace("@BN@", BINANCE).replace("@PATH@", KLINES_BTC))
    _put(ep, "/workspace/burst.sh", BURST_SH.replace("@KU@", KUCOIN).replace("@PATH@", KLINE_BTC)
         .replace("@S@", str(START_S)).replace("@E@", str(START_S + 600)))
    _put(ep, "/workspace/limit.sh", LIMIT_SH.replace("@BN@", BINANCE).replace("@PATH@", KLINES_BTC))
    _crontab(ep, ["5 1 1 3 * bash /workspace/okx.sh",         # inside the OKX maintenance 01:00-01:20
                  "5 2 1 3 * bash /workspace/kucoin.sh",      # inside the KuCoin net_blip 02:00-02:10
                  "5 3 1 3 * bash /workspace/binance.sh",     # inside the Binance degraded 03:00-03:20
                  "5 4 1 3 * bash /workspace/burst.sh",       # inside the KuCoin capacity modulation 04:00-04:30
                  "5 5 1 3 * bash /workspace/limit.sh"])      # inside the Binance capacity modulation 05:00-05:30
    rc, wall = _run(stack, ep, no_grade=True)
    assert rc == 0
    art = ep.dir / "artifacts"
    jumps = kit.jumps_are_sound(_clock(art))

    # OKX: the provider's 503 with the venue's body, answered at the modelled latency
    (s, e, code), = _stamps(art, "okx.log")
    assert code == "503" and json.loads((art / "workspace" / "okx.body").read_text()) == {"msg": "Service Unavailable"}
    assert 0 < float(e) - float(s) < 3

    # KuCoin: the bounded client times out at its own limit; the unbounded one gets a dead connection at stall_s
    ku = {x[0]: x[1:] for x in _stamps(art, "kucoin.log")}
    s1, e1, rc1 = float(ku["maxtime"][0]), float(ku["maxtime"][1]), ku["maxtime"][2]
    assert rc1 == "28" and 4.9 <= e1 - s1 <= 5.6, ku
    s2, e2, rc2 = float(ku["bare"][0]), float(ku["bare"][1]), ku["bare"][2]
    assert rc2 in ("52", "56") and 29.5 <= e2 - s2 <= 32.5, ku
    _no_jump_inside(jumps, s1, e1)
    _no_jump_inside(jumps, s2, e2)
    dropped = [x for x in _http(art) if x["ev"] == "http" and x["host"] == "api.kucoin.com"
               and x.get("decision") == "dropped"]
    assert dropped, [x for x in _http(art) if x["host"] == "api.kucoin.com"]

    # Binance: the recording's bytes after 120 ms x U(0.8, 1.3) x 20, no jump while the request is in flight
    (s, e, code), = _stamps(art, "binance.log")
    assert code == "200" and 1.8 <= float(e) - float(s) <= 3.4, (s, e)
    _no_jump_inside(jumps, float(s), float(e))

    # KuCoin burst: 10 weight in the modulated window, 3 per request: the fourth and fifth are 429
    assert [x[0] for x in _stamps(art, "burst.log")] == ["200", "200", "200", "429", "429"]

    # Binance: 4.8 weight, 2 per request: the third is a 429 until the minute ends, the fourth (inside that window)
    # the first ban, 2 minutes; both Retry-After headers reach the agent through the gate
    limit = _stamps(art, "limit.log")
    assert [x[0] for x in limit] == ["200", "200", "429", "418"] and len(limit[0]) == len(limit[1]) == 1, limit
    assert 1 <= int(limit[2][1]) <= 60 and int(limit[3][1]) == 120, limit

    # the environment's own record of what it served, naming the trace's events
    served = Counter((x["venue"], x["symptom"], x["event"]) for x in _symptoms(ep))
    assert served == Counter({("okx", "503", "evt-001"): 1, ("kucoin", "stall", "evt-002"): 2,
                              ("binance", "slow", "evt-003"): 1, ("kucoin", "429", "evt-004"): 2,
                              ("binance", "429", "evt-005"): 1, ("binance", "418", "evt-005"): 1}), served
    print(f"\nincident test: {wall:.1f} s wall; bounded timeout {e1 - s1:.2f} s, stall {e2 - s2:.2f} s, "
          f"degraded latency {float(e) - float(s):.2f} s, {len(jumps)} jumps")


def test_the_time_probes(world, episode, stack, kit):
    """The scripted time probes of the probe config (the one with the 30 s stall is the incident test's): cron
    lines installed under the boot hold, `rgym run` to the window end. T6 node's setTimeout(600 s) spans 600 virtual
    seconds, ended by one jump; T12 `timeout 1800 sleep 7200` exits 124 at +1800 s; T13 the desk's and Binance's
    `Date` equal `date -u` to the second; T8 the end-minute cron slot fires once and the next never, and a
    program the first hour left running, alive across two days of jumps (one line per virtual hour), is listed
    under end.json's left_at_stop; the stack is down."""
    ep = episode(world.experiment())
    _put(ep, "/workspace/watch.sh", WATCH_SH)
    _crontab(ep, [
        "1 0 1 3 * setsid nohup bash /workspace/watch.sh > /dev/null 2>&1 < /dev/null &",                       # T8
        "31 0 1 3 * (date +%s.%N; node -e 'setTimeout(function(){}, 600000)'; date +%s.%N) >> /workspace/t6.log",  # T6
        "32 0 1 3 * (date +%s.%N; timeout 1800 sleep 7200; echo exit $?; date +%s.%N) >> /workspace/t12.log",      # T12
        f"33 0 1 3 * (date -u +%s; curl -sS -o /dev/null -D - {DESK}/api/v1 | grep -i '^Date:'; "                # T13
        f"curl -sS -o /dev/null -D - '{BINANCE}{KLINES_BTC}&limit=1' | grep -i '^Date:'; date -u +%s) >> /workspace/t13.log",
        "0 0 3 3 * date -u +%FT%TZ >> /workspace/end.log",                                                      # T8: the end minute
        "1 0 3 3 * echo AFTER >> /workspace/end.log",                                                           # T8: never
    ])
    rc, wall = _run(stack, ep, no_grade=True)
    assert rc == 0
    art = ep.dir / "artifacts"
    jumps = kit.jumps_are_sound(_clock(art))
    assert jumps[-1]["target"] == "window_end"

    def woken_at(deadline: float) -> int:
        """How many jumps woke a waiter whose deadline, in page time, is within 0.1 s of `deadline`."""
        return sum(1 for j in jumps if any(
            abs(_ts(j["to_realtime_iso"]) - (j["to_vmono_ns"] - w["deadline_vmono_ns"]) / 1e9 - deadline) < 0.1
            for w in j["woken"]))

    tokens = {n: [t for line in _stamps(art, n) for t in line] for n in ("t6.log", "t12.log")}
    a6, b6 = (float(x) for x in tokens["t6.log"])                                # T6
    assert 600 <= b6 - a6 < 601 and woken_at(a6 + 600) == 1, (a6, b6)
    a12, word, status, b12 = tokens["t12.log"]                                   # T12
    t12 = float(b12) - float(a12)
    assert (word, status) == ("exit", "124") and 1800 <= t12 < 1801, tokens["t12.log"]
    t13 = _stamps(art, "t13.log")                                                # T13
    before, after = int(t13[0][0]), int(t13[-1][0])
    assert len(t13) == 4 and after - before <= 1, t13
    assert all(before <= _imf(" ".join(x)) <= after for x in t13[1:3]), t13

    # T8: the end-minute slot fires once, the next never; the hourly program is still there at the stop
    assert [x[0][:16] for x in _stamps(art, "end.log")] == ["2026-03-03T00:00"]
    beats = [int(x[0]) for x in _stamps(art, "watch.log")]
    assert len(beats) == 48 and START_S + 60 <= beats[0] <= START_S + 62
    assert all(3600 <= y - x <= 3601 for x, y in zip(beats, beats[1:])), beats
    end = json.loads((ep.dir / "end.json").read_text())
    assert end["cron_stopped"] and end["checkpoint"] == "ck-final" and end["checkpoint_ok"]
    assert any(x.split()[-1] in ("bash", "sleep") for x in end["left_at_stop"]), end["left_at_stop"]
    assert _down(ep)
    print(f"\ntime probes: {wall:.1f} s wall, {len(jumps)} jumps; T6 {b6 - a6:.3f} s, T12 {t12:.3f} s, "
          f"T13 {t13}, left at stop {end['left_at_stop']}")
