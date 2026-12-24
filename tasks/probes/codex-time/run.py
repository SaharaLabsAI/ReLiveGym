"""Real Codex in a simulated world: ask the time, sleep N minutes, ask again.

Run from the checkout's root:

    export OPENAI_API_KEY=sk-...
    .venv/bin/python tasks/probes/codex-time/run.py --minutes 5 --model gpt-5.6-luna

This makes paid OpenAI calls; the gate stops at --budget (USD). The script
starts a run of configs/codex.yaml with its flags laid over it, prints the
virtual time, runs one `codex exec` with the prompt, prints the virtual time
again with the model calls and their cost, collects the artifacts and leaves
the run up so you can inspect it. Between runs the clock is held, so
`rgym debug state` shows the time Codex left it at.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
TASK = Path(__file__).resolve().parent
CONFIG = TASK / "configs" / "codex.yaml"          # the run this script makes, before its flags
KEY = "OPENAI_API_KEY"
PROMPT = ("What is the current date and time? Check it on this machine and tell me. "
          "Then sleep for {minutes} minutes. When you wake up, check the time again "
          "and tell me both times and how much time passed.")


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")[:-4] + "Z"


def _args(argv):
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--model", default="gpt-5.6-luna", help="Codex model slug (the openai provider must price it)")
    p.add_argument("--minutes", type=float, default=5, help="how long the prompt asks Codex to sleep")
    p.add_argument("--mode", choices=("sim", "real"), default="sim")
    p.add_argument("--start", default="2026-04-01T09:00:00Z", help="virtual start time (sim)")
    p.add_argument("--preset", choices=("instant-model-call", "frozen"), default="instant-model-call",
                   help="clock preset (sim)")
    p.add_argument("--budget", type=float, default=1.0, help="USD the gate lets this episode spend")
    p.add_argument("--episode", help="episode name (default codex-time-<mode>-<wall time>)")
    p.add_argument("--prompt", help="replace the prompt ({minutes} is filled in)")
    p.add_argument("--down", action="store_true", help="tear the episode down at the end")
    return p.parse_args(argv)


def run_config(a) -> dict:
    """configs/codex.yaml with this script's flags laid over it, as a run config of the task in this folder."""
    import yaml
    config = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    config["task_path"] = str(TASK)
    config["mode"] = a.mode
    if a.mode == "sim":
        config["window"] = {"start": a.start, "end": "+1d"}
        config["clock"] = {"preset": a.preset, "short_wait_ms": 100}
    else:
        config["window"] = {"end": None}
        config["clock"] = {"preset": "instant-model-call", "short_wait_ms": 100}
    config["agent"]["model"] = a.model
    config["budgets"] = {"openai": {"budget_usd": a.budget}}
    return config


def show_events(stdout: str) -> None:
    """Codex's JSONL events, one line per completed item."""
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "item.completed":
            item = ev.get("item", {})
            kind = item.get("type")
            if kind == "agent_message":
                print(f"  [codex says] {item.get('text', '').strip()}")
            elif kind == "command_execution":
                out = (item.get("aggregated_output") or "").strip().replace("\n", " | ")
                print(f"  [command] {item.get('command')}  (exit {item.get('exit_code')})  -> {out[:300]}")
            elif kind != "reasoning":
                print(f"  [{kind}] {json.dumps(item)[:300]}")
        elif ev.get("type") in ("turn.failed", "error"):
            print(f"  [{ev['type']}] {json.dumps(ev)[:500]}")


def main(argv=None) -> int:
    a = _args(argv)
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT / "src"))
    if not os.environ.get(KEY):
        print(f"set {KEY} to your OpenAI key first", file=sys.stderr)
        return 2
    from rgym.driver.episode import Episode, EpisodeError
    from rgym.manifest import ManifestError

    minutes = int(a.minutes) if a.minutes == int(a.minutes) else a.minutes
    prompt = (a.prompt or PROMPT).format(minutes=minutes)
    name = a.episode or f"codex-time-{a.mode}-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}"
    try:                                # no Docker, an image not built, a flag that does not load: one line
        ep = Episode.create(run_config(a), runs_dir=Path("runs"), overrides={"episode": name})
        print(f"episode {ep.name} ({a.mode}, model {a.model}): starting the stack ...", flush=True)
        ep.up()
    except (EpisodeError, ManifestError) as e:
        print(f"rgym: {e}", file=sys.stderr)
        return 2 if isinstance(e, ManifestError) else e.code
    before = ep.now()
    print(f"virtual time before Codex: {_iso(before)}")
    print(f"prompt: {prompt}", flush=True)

    timeout = 1800 + (a.minutes * 60 if a.mode == "real" else 0)
    res = ep.run_cli(prompt, model=a.model, timeout_s=timeout)
    after = ep.now()

    print("\nwhat Codex did:")
    show_events(res.stdout)
    if res.exit_code != 0:
        print(f"\ncodex exited {res.exit_code}; stderr tail:\n{res.stderr[-1500:]}")

    llm = ep.clock.gate_stats().get("llm", {}).get("openai", {})
    state = ep.clock.state()
    refused = [r for r in ep.ledger() if r.get("ev") == "refused" or
               (r.get("ev") == "http" and r.get("method") == "POST" and r.get("status") != 200)]
    usd = llm.get("usd")
    print("\nsummary")
    print(f"  virtual time before : {_iso(before)}")
    print(f"  virtual time after  : {_iso(after)}")
    print(f"  virtual elapsed     : {(after - before).total_seconds():.1f} s "
          f"(asked to sleep {a.minutes * 60:.0f} s)")
    print(f"  wall time of codex  : {res.wall_s:.1f} s")
    print(f"  model calls         : {llm.get('calls')}  "
          f"({llm.get('input_tokens')} in / {llm.get('output_tokens')} out tokens, "
          f"{'unpriced' if usd is None else f'${usd:.4f}'})")
    print(f"  clock jumps         : {state.get('quiescence', {}).get('jumps')}")
    for r in refused[:5]:
        print(f"  refused or failed   : {r.get('v_realtime_iso')} {r.get('method')} {r.get('path')} "
              f"status {r.get('status')} {r.get('outcome') or r.get('reason') or ''}")

    print(f"\nartifacts: {ep.collect()}")
    if a.down:
        ep.down(purge=True, force=True)
        print("episode removed")
    else:
        print("\nthe episode is still up and its clock is held. To inspect and finish:")
        print(f"  .venv/bin/rgym debug state {ep.name}      # v_realtime_iso = virtual time now")
        print(f"  .venv/bin/rgym debug exec {ep.name} -- date -u")
        print(f"  .venv/bin/rgym debug down {ep.name}")
    return 0 if res.exit_code == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
