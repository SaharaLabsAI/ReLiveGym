"""Differential probe, driver side.

Runs the same script (`probe_script.py`) inside `main` of a `real` episode
and of a `sim` episode of the same world and compares what the agent can
observe. Everything the script labels `exact` must be identical; clock
readings (`time`), world content (`world`) and per-episode values
(`episode`: subnet, certificate serials) only have to be present on both
sides.

`equal` says the two sides agree, not that either is right: a section that
fails the same way in both episodes leaves two equal `error` rows. The
integration test therefore also checks each transcript for `error` rows and for the
full set of sections (tests/integration/test_probe.py).

    rgym debug probe REAL.yaml SIM.yaml                           (rgym.driver.cli)
    python -m rgym.driver.probe <real.yaml> <sim.yaml> [--runs-dir runs]

Each transcript is saved as runs/<episode>/probe.jsonl.
"""

from __future__ import annotations

import argparse
import difflib
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

CLASSES = ("exact", "time", "world", "episode")
PROBE_TIMEOUT_S = 120.0             # wall; the script itself takes about 3 s of episode time
TRANSCRIPT_NAME = "probe.jsonl"


class ProbeError(RuntimeError):
    """The probe could not produce two transcripts."""


@dataclass(frozen=True)
class ProbeResult:
    equal: bool
    diff: list[str]
    transcripts: tuple[Path, Path]      # (real, sim)


_PIN_DIRS_LINE = "PIN_DIRS = ()"


def script_source(pin_dirs: Sequence[str] = ()) -> str:
    """probe_script.py's source, with the CLI image's pin directories (the profile's PIN_DIRS, listed by the
    `files` section) written into its PIN_DIRS line: the script runs as `python3 -c`, without arguments of
    its own to spare."""
    text = Path(__file__).with_name("probe_script.py").read_text()
    head, sep, tail = text.partition(_PIN_DIRS_LINE)
    if not sep:
        raise ProbeError(f"probe_script.py has no {_PIN_DIRS_LINE!r} line")
    return head + f"PIN_DIRS = {tuple(str(d) for d in pin_dirs)!r}" + tail


def parse_transcript(text: str) -> list[dict]:
    """JSON lines {sec, key, cls, val}; ProbeError on anything else."""
    rows = []
    for i, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if set(row) != {"sec", "key", "cls", "val"} or row["cls"] not in CLASSES:
                raise ValueError("not a transcript row")
        except (ValueError, TypeError) as e:
            raise ProbeError(f"transcript line {i} is not a probe row ({e}): {line[:200]!r}") from None
        rows.append(row)
    if not rows:
        raise ProbeError("empty transcript")
    return rows


def _show(val) -> str:
    text = json.dumps(val, sort_keys=True)
    return text if len(text) <= 300 else text[:300] + "…"


def _value_diff(real_val, sim_val) -> str:
    if isinstance(real_val, list) and isinstance(sim_val, list):
        only_real = [x for x in real_val if x not in sim_val]
        only_sim = [x for x in sim_val if x not in real_val]
        if only_real or only_sim:
            return f"real only {_show(only_real)}, sim only {_show(only_sim)}"
    return f"real {_show(real_val)}, sim {_show(sim_val)}"


def compare(real: Sequence[dict], sim: Sequence[dict]) -> list[str]:
    """Differences between two transcripts; empty when they are equal.

    Equal means: the ordered (sec, key, cls) sequences are identical and
    every `exact` value is identical."""
    diff: list[str] = []
    a = [(r["sec"], r["key"], r["cls"]) for r in real]
    b = [(r["sec"], r["key"], r["cls"]) for r in sim]
    matcher = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    for op, i1, i2, j1, j2 in matcher.get_opcodes():
        if op == "equal":
            for i, j in zip(range(i1, i2), range(j1, j2)):
                sec, key, cls = a[i]
                if cls == "exact" and real[i]["val"] != sim[j]["val"]:
                    diff.append(f"{sec}/{key}: {_value_diff(real[i]['val'], sim[j]['val'])}")
            continue
        for sec, key, cls in a[i1:i2]:
            diff.append(f"{sec}/{key} ({cls}): only in real")
        for sec, key, cls in b[j1:j2]:
            diff.append(f"{sec}/{key} ({cls}): only in sim")
    return diff


def _probe_one(config, runs_dir: Path, label: str) -> Path:
    from rgym import harness as profiles
    from rgym.driver.episode import Episode      # imported late: `rgym debug probe --help` needs no stack

    ep = Episode.create(config, runs_dir=runs_dir)
    try:
        ep.up()
        source = script_source(profiles.pin_dirs(ep.experiment.agent.profile))
        res = ep.exec(["python3", "-c", source], timeout_s=PROBE_TIMEOUT_S)
        if res.exit_code != 0 or res.ended:
            raise ProbeError(f"{label}: probe script exited {res.exit_code} (ended={res.ended}): "
                             f"{res.stderr[-2000:]}")
        parse_transcript(res.stdout)
        path = ep.dir / TRANSCRIPT_NAME
        path.write_text(res.stdout)
        ep.collect()
    except BaseException:
        for cleanup in (ep.collect, ep.down):   # keep what there is, never leave a stack behind
            try:
                cleanup()
            except Exception:
                pass
        raise
    ep.down(purge=True, force=True)
    return path


def run_probe(real_config: str | Path | dict, sim_config: str | Path | dict, *,
              runs_dir: Path = Path("runs")) -> ProbeResult:
    """Probe a real run, then a sim run of the same world, from two run configs, and compare.

    One stack at a time: the real one is down before the sim one is created,
    so the subnet picker normally hands both the same subnet. Each run is named
    when its folder is made (Episode.create), so the two never share a run directory."""
    runs_dir = Path(runs_dir)
    real_path = _probe_one(real_config, runs_dir, "real")
    sim_path = _probe_one(sim_config, runs_dir, "sim")
    diff = compare(parse_transcript(real_path.read_text()), parse_transcript(sim_path.read_text()))
    return ProbeResult(equal=not diff, diff=diff, transcripts=(real_path, sim_path))


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="rgym debug probe",
        description="Run the differential probe in a real and a sim episode and print the differences.")
    p.add_argument("real", metavar="REAL.yaml")
    p.add_argument("sim", metavar="SIM.yaml")
    p.add_argument("--runs-dir", type=Path, default=Path("runs"))
    args = p.parse_args(argv)
    try:
        result = run_probe(args.real, args.sim, runs_dir=args.runs_dir)
    except ProbeError as e:
        print(f"probe failed: {e}", file=sys.stderr)
        return 1
    for line in result.diff:
        print(line)
    print(f"{'equal' if result.equal else f'{len(result.diff)} difference(s)'}; transcripts: "
          f"{result.transcripts[0]} {result.transcripts[1]}", file=sys.stderr)
    return 0 if result.equal else 1


if __name__ == "__main__":
    sys.exit(main())
