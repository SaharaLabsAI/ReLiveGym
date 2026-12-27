"""`rgym` command line, entry point `rgym.driver.cli:main`.

    rgym [--runs-dir DIR] [--version] COMMAND ...

    rgym run TASK | RUN.yaml [--config NAME] [--harness H] [--model M] [--effort E] [--provider NAME] [--budget USD]
             [--variant V] [--preset PRESET] [--name NAME] [--yes] [--dry-run] [--no-grade] [--keep-volumes]
             [--at-end end|pause] [--limits cpus=N,memory=Ng,pids=N] [--grace S] [--poll S] [--timeout S]
    rgym bash --world W [--at TIME] [--end TIME|+DURATION] [--preset PRESET] [--cron] [--budget USD]
              [--provider NAME] [--name NAME] [--keep] [--yes] [--timeout S]
    rgym bash --task TASK [--variant V] [--preset PRESET] [--cron] [--budget USD] [--provider NAME] [--name NAME]
              [--yes] [--no-grade] [--keep-volumes] [--grace S] [--timeout S]
    rgym status RUN [--json]
    rgym stop RUN [--by TEXT]
    rgym resume RUN [--wake ID] [--timeout S] [--no-grade] [--grace S] [--poll S]
    rgym pause RUN [--at TIME] [--no-checkpoint] [--drain-timeout S] [--by TEXT]
    rgym continue RUN [--end TIME|+DURATION] [--at-end end|pause] [--by TEXT] [--timeout S]
    rgym fork RUN [--at CHECKPOINT|TIME] [--name NAME] [--end TIME|+DURATION] [--at-end end|pause]
              [--budgets JSON] [--limits cpus=N,memory=Ng,pids=N] [--wake ID] [--hold] [--yes] [--grace S]
              [--poll S] [--timeout S] [--no-grade]
    rgym watch RUN [--port 7070] [--no-follow] | rgym watch --stop RUN
    rgym grade RUN [--checkpoint ID] [--no-build] [--keep-artifacts] [--yes]
    rgym doctor [--json]
    rgym build [--harness NAME]... [--task TASK]... [--only KEY]...
    rgym tasks list | show NAME [--json]
    rgym envs list | show NAME [--json]
    rgym harnesses list | show NAME [--json]
    rgym data status [TASK | NAME] [--variant V] [--config NAME] [--json]
              | fetch NAME [--days FIRST LAST] | fetch --task TASK [--variant V] [--config NAME] [--truth]
              | build NAME | verify NAME | verify DIR MANIFEST
              | pack DIR --out MANIFEST | push DIR --name NAME --out MANIFEST
    rgym debug up TASK | RUN.yaml [the flags of `run` that declare a run] [--timeout S]
    rgym debug resume RUN [--wake ID] [--timeout S]
    rgym debug exec RUN [-u USER] [--no-hold] [--timeout S] -- CMD...
    rgym debug run-harness RUN -m MODEL [--resume ID] PROMPT | -
    rgym debug checkpoint RUN | checkout RUN CHECKPOINT DEST [--root workspace|home|cron]
    rgym debug end RUN [--wait] [--grace S] | down RUN [--volumes | --purge] [--force]
    rgym debug summary RUN [--json] | pack-record RUN [--unpack] | state RUN | collect RUN
    rgym debug lock TASK | WORLD [--out PATH] [--check]
    rgym debug probe REAL.yaml SIM.yaml
    rgym debug data link NAME DIR [--manifest PATH] | unlink NAME | gc (--dry-run | --yes)

`RUN` is a run's name under the runs directory (`--runs-dir`, default `runs`) or the path of a run directory.
`TASK` is a task's name, or a path to its folder that starts with `./`, `../` or `/`.

A run (src/rgym/driver/run.py, src/rgym/driver/episode.py). `rgym run` takes a task or a run config's file
(rgym.manifest.run_target reads the argument: a name that ends in `.yaml` or `.yml` is a run config, a value that
starts with `./`, `../` or `/` a task's folder, anything else a task's name), builds the run from the task's
defaults, the config and the flags (rgym.manifest.load_run), and then, in this order: refuses a name that a run
already has, and checks the window against the environments' spans; asks Docker whether it answers, and says so
when it does not; refuses a run whose harness image is missing, with the command that builds it; lists the data
and the images the run needs and does not find, asks once (`--yes` answers), fetches the data that has a
published copy, builds the data that only a recipe gives, then builds the images, and refuses the run when data
cannot be had or an image is one a run does not build (src/rgym/driver/needs.py `prepare`, over the plan of
src/rgym/driver/rundata.py); starts the run and follows it to its end and its grade; removes the run's volumes and
keeps its image pins, unless `--keep-volumes`. `--dry-run` stops after the first of these steps: it prints the
effective run config and the resolved schedule on standard output, as two YAML documents, and what the run uses on
standard error, and starts nothing; a key that is not set is then a warning.
`rgym resume` comes back to a run that exists and follows it; `rgym stop` ends one now, attaching a runner of its
own when none follows the run.

A shell (src/rgym/driver/shell.py, which says how the clock treats it and what each way out of it does).
`rgym bash` makes a run and opens an interactive shell in its agent's container, as the user `agent` in
`/workspace`. `--world W` takes a world with no task (a world.yaml, a folder that holds one, or an example's
name such as `examples/garden`: src/rgym/driver/worldshell.py): the run is removed when the shell exits, or kept
as a record with `--keep`. `--task TASK` takes a task: the run `rgym run TASK` would make, with nothing started
in it, ended and graded when the shell exits. Before the run starts the command does what `rgym run` does, in
the same order: the name, the spans, Docker, the list, the question, the fetch and the build. It needs a
terminal, and refuses without one before anything is read.

Pausing, continuing and forking (src/rgym/driver/fork.py and src/rgym/driver/checkpoint.py).
`rgym pause` holds a run in place with nothing lost: virtual time is held,
the gate keeps back new model calls until those under way have finished, and the agent's container is frozen; a
checkpoint is taken unless `--no-checkpoint`. `--at TIME` asks the attached runner to do it exactly at that time.
`rgym continue` lets it go on (an attached runner carries it out, so that its next stop is with the clock before time
is let go; the command waits for the runner's answer); `--end` moves the window end first (alone, on a running run,
it only moves the end), and a run with `clock.at_end: pause` (or `rgym run --at-end pause`) pauses at its window end
instead of ending.
`rgym fork` starts a new run from a checkpoint of another, which may have ended: the parent's run config, the
agent's files, the world's state and the clock as of the checkpoint, and none of the agent's processes (a reboot).
It asks first whether Docker answers and whether the parent's image is still here (a fork runs on it, by the id the
parent pinned); it then lists and fetches the data of the new run's window, and builds the images it lacks, as
`rgym run` does (never the agent's image, which is the parent's), and binds a local build the parent ran on. It
then follows it as `rgym run` does; with `--hold` it stops with the new run up and held, and `rgym resume` starts it.
`--end +DURATION` counts from the run's current time (`continue`) or from the checkpoint (`fork`); from the window
end itself for a run paused at its end and for a parent's final checkpoint. `--wake ID` names the wake
to start once after the agent's computer has been started again (`rgym resume`, `rgym fork`); the schedule's own
`restart_wake` is the default, and `--wake ""` starts none.

`rgym doctor` (src/rgym/driver/doctor.py): one line per check of this machine, `ok`, `warn` or `FAIL` and the
fact, on standard output; exit 1 when a check is FAIL. It asks Docker and, for a release's images, the registry;
it pulls, builds and starts nothing but one throw-away container of the core image, and names keys, never their
values.

`rgym tasks`, `rgym envs` and `rgym harnesses` (src/rgym/driver/listing.py): `list` prints the names rgym finds
(rgym.discovery: in the current folder, in installed content packages, in rgym itself) with where each comes
from, and `show NAME` prints one as rgym loads it. They start nothing and read no data bytes.

`rgym data`: data artifacts
(src/rgym/driver/artifacts.py, the registry datasets/registry.yaml in src/rgym/driver/registry.py, the fetch in
src/rgym/driver/datafetch.py, status, verify, link and unlink in src/rgym/driver/datacommands.py).
`RGYM_DATA_ROOT` (the environment or .env, default ~/.cache/rgym/data) is where the commands put and look for the
bytes. `status` and `fetch` take one artifact by its name, or the data one run of a task is given
(src/rgym/driver/rundata.py): each entry of the run's environments, whole, or, for an entry that is kept by day
and whose environment says which days a run needs, the files every run needs and the days of the run's window.

`rgym debug` holds the commands for people working on the framework: each step of a run by hand, the run
report, the packed record layout, a task's lock file, and a data folder kept by hand. `rgym watch`:
src/rgym/driver/viewer.py and src/rgym/viewer/. `rgym grade`: src/rgym/driver/grade.py.

Exit codes: 0 done (for `rgym run`: the window end was reached, or the user detached; for `rgym bash`: the shell
was opened and its run closed after it, whatever status the shell itself ended with); 1 it could not be done
(Docker, the stack, a build, an image or data that is missing); 2 the input is wrong (a file that does not load, an
unknown name, a run's name that is in use, flags that do not go together); 130 stopped by a second Ctrl-C;
`rgym grade` ends with the grader's own. Messages go to standard error, each line starting with `rgym: `; what a
script reads (a run's name, an address, a tag, JSON) goes to standard output.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path
from typing import Sequence

from rgym.driver import dotenv, images


def _say(text: str) -> None:
    """A message: standard error, each line after `rgym: ` (a line that starts with two spaces is a detail of
    the line before it and is printed as it is)."""
    for line in str(text).splitlines() or [""]:
        print(line if line.startswith("  ") else f"rgym: {line}", file=sys.stderr, flush=True)


class _Messages(logging.Handler):
    """What the driver and the loader log (a warning of a load, a step that was retried) as lines of the command:
    standard error as it is when the line is printed, after `rgym: `."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            _say(record.getMessage())
        except Exception:               # noqa: BLE001 -- a line that cannot be printed never ends the command
            self.handleError(record)


def _log_as_messages() -> None:
    logger = logging.getLogger("rgym")
    if not any(isinstance(h, _Messages) for h in logger.handlers):
        logger.addHandler(_Messages(level=logging.WARNING))


def _task_file(ref: str) -> str:
    """The task.yaml of the task `ref`, as `rgym build --task` and `rgym debug lock` take a task: a name that ends
    in `.yaml` or `.yml` is that file; anything else is a task's name, or its folder as a path that starts with
    `./`, `../` or `/` (rgym.manifest.find_task); failing that, a world's name or folder, as a run config's
    `world_file` takes one (rgym.manifest.find_world). A ref that is neither is refused as a task."""
    from rgym import manifest
    if ref.endswith((".yaml", ".yml")):
        return ref
    try:
        return str(manifest.find_task(ref))
    except manifest.ManifestError as not_a_task:
        try:
            return str(manifest.find_world(ref))
        except manifest.ManifestError:
            raise not_a_task from None


def _cmd_doctor(args: argparse.Namespace) -> int:
    from rgym.driver import doctor
    return doctor.main(as_json=args.json)


def _cmd_build(args: argparse.Namespace) -> int:
    from rgym.driver import episode
    from rgym.manifest import ManifestError
    down = episode.docker_problem()     # as `rgym run` asks: a stopped daemon is said once, before any image
    if down:
        _say(down)
        return 1
    try:
        built = images.build(clis=args.harness or (), only=args.only,
                             worlds=[_task_file(t) for t in args.task] if args.task else ())
    except images.BuildError as e:
        _say(e)
        return 1
    except ManifestError as e:
        _say(e)
        return 2
    for tag in built:
        print(tag)
    for name, version in (images.split_version(h) for h in args.harness or ()):
        tested, tag = images.tested_version(name), images.cli_build(name).tag if version else None
        if version not in (None, tested) and tag in built:
            _say(f"{tag} holds {name} {version}; rgym is tested with {tested}. What the checks of this image found: "
                 f"docker run --rm --entrypoint cat {tag} /etc/{name}/PINCHECK")
    return 0


def _open(args: argparse.Namespace):
    from rgym.driver.episode import Episode
    return Episode.open(args.run, runs_dir=Path(args.runs_dir))


def _run_dir(args: argparse.Namespace) -> Path:
    """The run directory `RUN` names, for a command that reads it without opening the run: the path when it is
    one, else the name under the runs directory."""
    from rgym.driver.episode import run_dir
    return run_dir(args.run, Path(args.runs_dir))


def _not_a_run(args: argparse.Namespace) -> int:
    """Say that `RUN` opens no run (episode.not_a_run); the exit code, 2."""
    from rgym.driver.episode import not_a_run
    _say(not_a_run(args.run, Path(args.runs_dir)))
    return 2


def _declared(args: argparse.Namespace):
    """What `rgym run` and `rgym debug up` make a run from: (the source Episode.create takes, the flags over it,
    the overrides of the create). The argument is read by rgym.manifest.run_target. The flags that are settings of
    the run are rgym.manifest.RUN_FLAGS: the top layer, over the run config, the variant's defaults and the task's
    (`--name` is not one of them: it is the run's whole name)."""
    from rgym import manifest
    target = args.target
    try:
        src = manifest.run_target(target, config=args.config, harness=args.harness)
    except manifest.ManifestError as e:
        if (Path(args.runs_dir) / target / "episode.json").is_file():
            raise manifest.ManifestError(f"{target} is a run, not a task or a run config: `rgym resume {target}` "
                                         "comes back to it") from None
        if not target.startswith(("./", "../", "/")) and not target.endswith((".yaml", ".yml")):
            try:
                manifest.find_task(target)
            except manifest.ManifestError:      # a name that no task has: where the names are listed
                raise manifest.ManifestError([*e.errors, "`rgym tasks list` prints the names rgym finds"],
                                             warnings=e.warnings) from None
        raise
    flags = {k: getattr(args, k) for k in manifest.RUN_FLAGS if getattr(args, k) is not None}
    return src, flags, {"episode": args.name}


def _cmd_up(args: argparse.Namespace) -> int:
    """`rgym debug up`: create a run and start its stack; no schedule, no runner."""
    from rgym.driver.episode import Episode
    src, flags, overrides = _declared(args)
    ep = Episode.create(src, runs_dir=Path(args.runs_dir), overrides=overrides, **({"flags": flags} if flags else {}))
    if ep.experiment.scheduled:
        _say("this starts the stack only; checkpoints, the first run and the window end are `rgym run`'s")
    ep.up(timeout_s=args.timeout)
    print(ep.name)
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    """`rgym run`: the module docstring gives the order."""
    from rgym import manifest
    from rgym.config import providers
    from rgym.driver import needs
    from rgym.driver.episode import check_spans, docker_problem
    from rgym.driver.run import Runner, RunError, check_name
    src, flags, overrides = _declared(args)
    # The run as it would be made, loaded here first: a file or a flag that is wrong ends the command before
    # anything is asked of Docker. Episode.create loads it once more when it makes the run.
    exp = manifest.load_run(src, flags, overrides=overrides, providers_dir=providers.user_dir(),
                            keys_required=not args.dry_run)
    try:                                # what a dry run refuses as the run would: a name in use, and the span
        check_name(Path(args.runs_dir), args.name)
    except RunError as e:
        _say(e)
        return e.code
    check_spans(exp)
    if args.dry_run:
        sys.stdout.write(exp.source_text if exp.source_text.endswith("\n") else exp.source_text + "\n")
        print("---")                    # a second YAML document: the resolved schedule (JSON is YAML)
        print(json.dumps(manifest.resolve_schedule(exp).as_json(), indent=2))
        for line in manifest.unsaid(exp.warnings):     # a note the lookups printed is not printed again
            _say(f"warning: {line}")
        _say("this run uses:")
        for line in needs.lines(needs.listing(exp, grade=not args.no_grade)):
            print(line, file=sys.stderr)
        for line in needs.key_lines(exp):
            _say(line)
        _say("dry run: nothing was started")
        return 0
    down = docker_problem()             # before any image is looked for: with Docker down each one looks missing
    if down:
        _say(down)
        return 1
    refused = needs.harness_image(exp)
    if refused:
        _say(refused)
        return 1
    # The list of what the run lacks, the question, the fetch and the build (needs.prepare). The run starts on
    # the plan this leaves; a row that nothing puts in place, and an image that is missing, end the command here.
    ready = needs.prepare(exp, grade=not args.no_grade, yes=args.yes,
                          image_needs=needs.image_rows(exp, grade=not args.no_grade), again=_again(args))
    if ready.code is not None:
        return ready.code
    for line in needs.key_lines(exp):   # before the gate holds any key
        _say(line)
    try:
        r = Runner.start(src, runs_dir=Path(args.runs_dir), episode=args.name, timeout_s=args.timeout,
                         keep_volumes=args.keep_volumes, grace_s=args.grace, poll_s=args.poll, no_grade=args.no_grade,
                         data_consent=ready.consent, flags=flags)
    except RunError as e:
        _say(e)
        return e.code
    print(r.ep.name, flush=True)
    return r.run()


# `rgym bash`: the flags that go with one of its two forms only, as (the attribute, the flag)
_WORLD_ONLY = (("at", "--at"), ("end", "--end"), ("keep", "--keep"))
_TASK_ONLY = (("variant", "--variant"), ("no_grade", "--no-grade"), ("keep_volumes", "--keep-volumes"),
              ("grace", "--grace"))


def _cmd_bash(args: argparse.Namespace) -> int:
    """`rgym bash`: a shell in a world, or in a run of a task (src/rgym/driver/shell.py). The run config is made
    in memory, from the world (worldshell.open_world) or from the task (shell.task_config), and what follows is
    `rgym run`'s order: the load, the name and the spans, Docker, the list with its question, fetch and build
    (needs.prepare), then the run, with the shell in it."""
    from rgym import manifest
    from rgym.config import providers
    from rgym.driver import needs, shell, worldshell
    from rgym.driver.episode import check_spans, docker_problem
    from rgym.driver.run import RunError, check_name
    world = args.world is not None
    wrong = [flag for name, flag in (_TASK_ONLY if world else _WORLD_ONLY)
             if getattr(args, name) is not None and getattr(args, name) is not False]
    if wrong:
        _say(f"{', '.join(wrong)} {'goes' if len(wrong) == 1 else 'go'} with "
             f"{'--task' if world else '--world'}, not with {'--world' if world else '--task'}")
        return 2
    if not shell.has_terminal():        # before anything is read, fetched or started
        _say(shell.NO_TERMINAL)
        return 2
    flags = {k: getattr(args, k) for k in ("preset", "budget", "provider") if getattr(args, k) is not None}
    if world:
        try:
            at = manifest.parse_time(args.at) if args.at is not None else None
        except ValueError as e:
            _say(f"--at {args.at!r}: {e}")
            return 2
        try:                            # the window: the start, the end, a world whose data needs an end
            config = worldshell.open_world(args.world, at=at, end=args.end, cron=args.cron).config
        except ValueError as e:
            _say(e)
            return 2
    else:
        config = shell.task_config(args.task, cron=args.cron)
        if args.variant is not None:
            flags["variant"] = args.variant
    exp = manifest.load_run(config, flags, overrides={"episode": args.name}, providers_dir=providers.user_dir())
    try:
        check_name(Path(args.runs_dir), args.name)
    except RunError as e:
        _say(e)
        return e.code
    check_spans(exp)
    down = docker_problem()             # before any image is looked for: with Docker down each one looks missing
    if down:
        _say(down)
        return 1
    grade = not world and not args.no_grade
    ready = needs.prepare(exp, grade=grade, yes=args.yes, image_needs=needs.image_rows(exp, grade=grade),
                          again=_again(args))
    if ready.code is not None:
        return ready.code
    return shell.run(config, flags=flags, runs_dir=Path(args.runs_dir), name=args.name, task=not world,
                     keep=args.keep, keep_volumes=args.keep_volumes, no_grade=not grade,
                     grace_s=600.0 if args.grace is None else args.grace, timeout_s=args.timeout,
                     data_consent=ready.consent)


def _again(args: argparse.Namespace) -> str:
    """How a refusal names the command that was run, with `--yes` added: for a run that has to ask and has no
    terminal to ask at."""
    import shlex
    return "run again with --yes: " + shlex.join(["rgym", *getattr(args, "argv", ()), "--yes"])


def _cmd_status(args: argparse.Namespace) -> int:
    from rgym.driver.run import status_json, status_report
    ep = _open(args)
    if args.json:
        p = ep.dir / "status.json"
        try:
            status = json.loads(p.read_text()) if p.is_file() else {}
        except ValueError:
            status = {}
        print(json.dumps(status_json(status) if isinstance(status, dict) else {}, indent=2))
        return 0
    print("\n".join(status_report(ep)))
    return 0


# The run report's keys as summary.summarize gives them -> the names `rgym debug summary --json` prints
_SUMMARY_KEYS = {"episode": "run", "provenance_mismatches": "label_mismatches"}


def _cmd_summary(args: argparse.Namespace) -> int:
    """The run report from the run directory alone (no Docker, no load of the run's file)."""
    from rgym.driver import summary
    d = _run_dir(args)
    if not (d / "episode.json").is_file():
        return _not_a_run(args)
    s = summary.summarize(d)
    if not args.json:
        print(summary.text(s))
        return 0
    shown = {_SUMMARY_KEYS.get(k, k): v for k, v in s.items()}
    if isinstance(shown.get("parent"), dict):
        shown["parent"] = {_SUMMARY_KEYS.get(k, k): v for k, v in shown["parent"].items()}
    print(json.dumps(shown, indent=2))
    return 0


def _cmd_pack_record(args: argparse.Namespace) -> int:
    """The packed record layout of a collected run directory, and back (src/rgym/recordpack.py)."""
    from rgym import recordpack
    # This command deletes files: the run under --runs-dir wins; a bare path only when it names a folder ("a/b")
    # or no such run is there.
    d = Path(args.runs_dir) / args.run
    if ("/" in args.run or not d.exists()) and (Path(args.run) / "episode.json").is_file():
        d = Path(args.run)
    try:
        print(f"{d.name}: {recordpack.run_one(d, args.unpack)}")
    except (recordpack.PackError, OSError, ValueError) as e:
        _say(e)
        return 1
    return 0


def _cmd_resume(args: argparse.Namespace) -> int:
    """`rgym resume`: come back to a run and follow it (Runner.start, Runner.run): its stack is started again when
    it is stopped, and a run that ended ungraded is graded."""
    from rgym.driver.run import Runner, RunError, declares_run
    if declares_run(args.run):
        _say(f"{args.run} is a run config, not a run: `rgym run {args.run}` starts a run of it")
        return 2
    try:
        r = Runner.start(args.run, runs_dir=Path(args.runs_dir), timeout_s=args.timeout, wake=args.wake,
                         grace_s=args.grace, poll_s=args.poll, no_grade=args.no_grade)
    except RunError as e:
        _say(e)
        return e.code
    if r is None:
        print("ended")
        return 0
    return r.run()


def _cmd_debug_resume(args: argparse.Namespace) -> int:
    """`rgym debug resume`: bring a stopped stack back and attach no runner."""
    ep = _open(args)
    ep.resume(timeout_s=args.timeout, wake=args.wake)
    print(ep.name)
    return 0


def _end_arg(text: str | None, base):
    """`--end`: an RFC 3339 time, or `+<n>m|h|d` counted from `base` (a datetime, or a callable that gives one:
    the run's current time is asked for only when it is needed). None for no `--end`."""
    from rgym.manifest import parse_duration, parse_time
    if text is None:
        return None
    text = text.strip()
    if text.startswith("+"):
        try:
            dur = parse_duration(text[1:])
        except (ValueError, IndexError, KeyError):
            raise ValueError(f"--end {text!r}: a duration looks like +30d, +72h or +90m") from None
        return (base() if callable(base) else base) + dur
    try:
        return parse_time(text)
    except ValueError as e:
        raise ValueError(f"--end {text!r}: {e}") from None


def _cmd_pause(args: argparse.Namespace) -> int:
    """`rgym pause`: hold the run in place (Episode.pause), or with `--at` leave a request the attached runner
    carries out at that time (run.py PAUSE_REQUEST)."""
    from rgym.driver.run import PAUSE_REQUEST, _wall_iso, runner_pid
    from rgym.manifest import format_time, parse_time
    ep = _open(args)
    if args.at is None:
        rec = ep.pause(by=args.by, checkpoint=not args.no_checkpoint, drain_timeout_s=args.drain_timeout)
        print(json.dumps(rec, indent=2))
        return 0
    try:
        at = parse_time(args.at)
    except ValueError as e:
        _say(f"--at {args.at!r}: {e}")
        return 2
    if (ep.dir / "end.json").exists():       # a paused run may be given its next stop: it is made after the continue
        _say(f"{ep.name} has ended")
        return 1
    end = ep.experiment.clock.end
    if end is not None and at > end:        # the run ends before it: no runner would ever carry it out
        _say(f"--at {format_time(at)} lies after the window end, {format_time(end)}; `rgym continue {ep.name} "
             "--at-end pause` pauses the run at its end")
        return 2
    pid = runner_pid(ep.dir)
    if pid is None:
        _say(f"no runner follows {ep.name}: a pause at a set time is the runner's (`rgym resume {ep.name}` "
             "attaches one)")
        return 1
    req = {"at_iso": format_time(at), "by": args.by, "checkpoint": not args.no_checkpoint,
           "requested_wall_iso": _wall_iso()}
    tmp = ep.dir / (PAUSE_REQUEST + ".tmp")
    tmp.write_text(json.dumps(req) + "\n")
    os.replace(tmp, ep.dir / PAUSE_REQUEST)
    print(json.dumps({"run": ep.name, "requested": True, "runner_pid": pid, **req}, indent=2))
    return 0


def _cmd_continue(args: argparse.Namespace) -> int:
    """`rgym continue`: let a paused run go on (Episode.cont); `--end` moves the window end first."""
    from datetime import datetime, timedelta, timezone
    from rgym.driver.episode import check_end
    from rgym.driver.run import runner_pid
    ep = _open(args)
    if not (ep.dir / "end.json").exists():
        ep.check_up()                   # stopped containers: no clock to ask, nothing to let go

    def now():
        # a run paused at its window end stands a few seconds past it (the clock's slack): count from the
        # end itself, so `--end +30d` is 30 days of window, to the second
        rec = ep.pause_record() or {}
        if rec.get("at_end") and ep.experiment.clock.end is not None:
            return ep.experiment.clock.end
        ns = ep.clock.state()["v_realtime_ns"]
        return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=ns // 1000)
    try:
        end = _end_arg(args.end, now)
    except ValueError as e:
        _say(e)
        return 2
    if end is not None:                 # an end outside an environment's span, or one that the data the run was
        check_end(ep.name, ep.experiment, ep.data, end)     # given does not reach: refused before anything is asked
    pid = runner_pid(ep.dir)
    if pid is None:                     # nobody follows the run: let it go from here
        print(json.dumps(ep.cont(end=end, at_end=args.at_end, by=args.by), indent=2))
        return 0
    # A runner is attached: it carries the continue out, because it must give the clock its next stop (a
    # checkpoint, a requested pause) before time is let go (run.py `_continue`). The request, then its answer.
    import time
    from rgym.driver.run import CONTINUE_REQUEST, CONTINUE_RESULT, _wall_iso
    from rgym.manifest import format_time
    if (ep.dir / "end.json").exists():
        _say(f"{ep.name} has ended: an ended run goes on as a fork (`rgym fork {ep.name}`)")
        return 1
    answer = ep.dir / CONTINUE_RESULT
    answer.unlink(missing_ok=True)
    req = {"end_iso": None if end is None else format_time(end), "at_end": args.at_end, "by": args.by,
           "requested_wall_iso": _wall_iso()}
    tmp = ep.dir / (CONTINUE_REQUEST + ".tmp")
    tmp.write_text(json.dumps(req) + "\n")
    os.replace(tmp, ep.dir / CONTINUE_REQUEST)
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        if answer.is_file():
            try:
                res = json.loads(answer.read_text())
            except ValueError:
                res = {}
            if isinstance(res, dict) and res.get("request") == req:
                res.pop("request", None)
                if res.get("ok"):
                    res.pop("ok")
                    print(json.dumps(res, indent=2))
                    return 0
                _say(res.get("error"))
                return 1
        time.sleep(0.2)
    _say(f"the runner (pid {pid}) has not answered within {args.timeout:.0f} s; the request stays "
         f"in {ep.dir / CONTINUE_REQUEST} and is carried out at the runner's next pass")
    return 1


def _cmd_fork(args: argparse.Namespace) -> int:
    """`rgym fork`: a new run from a checkpoint of another (src/rgym/driver/fork.py), then its runner, as
    `rgym run`."""
    from datetime import datetime, timedelta, timezone
    from rgym.driver import fork as fork_mod
    from rgym.driver.run import Runner, RunError, check_name
    runs_dir = Path(args.runs_dir)
    source = _run_dir(args)
    if not (source / "episode.json").is_file():
        return _not_a_run(args)
    try:                                # a name in use is refused before any data is listed, fetched or built
        check_name(runs_dir, args.name)
    except RunError as e:
        _say(e)
        return e.code
    budgets = None
    if args.budgets is not None:
        try:
            budgets = json.loads(args.budgets)
            if not isinstance(budgets, dict):
                raise ValueError("not a JSON object")
        except ValueError as e:
            _say(f"--budgets: {e}; give the run config's `budgets` form, such as "
                 '{"openai": {"budget_usd": 40}}')
            return 2

    def at_time():
        from rgym.driver.episode import Episode, EpisodeError
        from rgym.manifest import ManifestError, parse_time
        rec = fork_mod.pick(source, args.at)
        if rec.get("kind") == "final" and rec.get("sched_iso"):     # taken a few seconds past the window end (the
            return parse_time(rec["sched_iso"])                     # clock's slack): count from the end itself
        t = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=int(rec["t"]) // 1000)
        try:                            # a pause at the window end stands a few seconds past it too
            end = Episode.open(source, runs_dir=runs_dir).experiment.clock.end
        except (EpisodeError, ManifestError):
            end = None                  # the fork's own load says why
        return end if end is not None and t > end else t
    try:
        end = _end_arg(args.end, at_time)
    except ValueError as e:
        _say(e)
        return 2
    # The fork checked and its run loaded, nothing made; then, as `rgym run` does, whether Docker answers (with
    # Docker down every image looks missing); then whether the parent's image is still here, by the id the parent
    # pinned: the agent's image of a fork is its parent's, never built for it, and a fork without it is refused
    # before anything is fetched or built. Then the list of the new run's data and images, the question, the
    # fetch and the build (needs.prepare), with the parent's data record: a local build the parent ran on is
    # bound, not chosen. The other images are taken by their tags, as for any run, and built when missing.
    from rgym.driver import episode, needs
    planned = fork_mod.child_experiment(source, at=args.at, episode=args.name, end=end, at_end=args.at_end,
                                        budgets=budgets, limits=args.limits, wake=args.wake, runs_dir=runs_dir)
    refused = episode.docker_problem() or episode.pin_missing(planned.image_ids)
    if refused:
        _say(refused)
        return 1
    image_needs = needs.image_rows(planned.experiment, grade=not args.no_grade,
                                   pinned=(planned.experiment.agent.image,))
    ready = needs.prepare(planned.experiment, grade=not args.no_grade, yes=args.yes, bind=planned.parent.data,
                          run_name=planned.parent.name, image_needs=image_needs, again=_again(args))
    if ready.code is not None:
        return ready.code
    for line in needs.key_lines(planned.experiment):    # before the new run's gate holds any key
        _say(line)
    child = fork_mod.fork(source, at=args.at, episode=args.name, end=end, at_end=args.at_end, budgets=budgets,
                          limits=args.limits, wake=args.wake, runs_dir=runs_dir, timeout_s=args.timeout,
                          child=planned, data_consent=ready.consent)
    p = child.parent or {}
    _say(f"{child.name} is up, held at {p.get('t_iso')} (checkpoint {p.get('checkpoint')} of {p.get('episode')})")
    print(child.name, flush=True)
    if args.hold:
        _say(f"`rgym resume {child.name}` starts it")
        return 0
    try:
        r = Runner.start(child.name, runs_dir=runs_dir, timeout_s=args.timeout, grace_s=args.grace, poll_s=args.poll,
                         no_grade=args.no_grade)
    except RunError as e:
        _say(e)
        return e.code
    return 0 if r is None else r.run()


def _cmd_checkpoint(args: argparse.Namespace) -> int:
    from rgym.driver.checkpoint import CheckpointError
    try:
        rec = _open(args).checkpoint(None, "manual")
    except CheckpointError as e:
        _say(e)
        return 1
    print(json.dumps(rec, indent=2))
    return 0 if rec["ok"] else 1


def _cmd_checkout(args: argparse.Namespace) -> int:
    from rgym.driver.checkpoint import CheckpointError, checkout
    ep = _open(args)
    try:
        commit = checkout(ep.dir, args.checkpoint, args.root, Path(args.dest))
    except CheckpointError as e:
        _say(e)
        return 1
    print(f"{args.dest}: {args.root} at {args.checkpoint} ({commit[:12]})")
    return 0


def _cmd_grade(args: argparse.Namespace) -> int:
    from rgym.driver.grade import GradeError, grade
    ep = _open(args)
    try:
        reward = grade(ep, args.checkpoint, build=not args.no_build,
                       keep_artifacts=args.keep_artifacts, yes=args.yes, again=_again(args))
    except GradeError as e:
        _say(e)
        return e.exit_code
    print(json.dumps(reward, indent=2))
    return 0


def _emit(res) -> int:
    sys.stdout.write(res.stdout)
    sys.stdout.flush()
    sys.stderr.write(res.stderr)
    sys.stderr.flush()
    return res.exit_code if 0 <= res.exit_code <= 255 else 1


def _cmd_exec(args: argparse.Namespace) -> int:
    cmd = list(args.cmd)
    if not cmd:
        _say("no command given (use: rgym debug exec RUN -- CMD...)")
        return 2
    # one argument is a shell line (`bash -c`), several are an argv
    res = _open(args).exec(cmd[0] if len(cmd) == 1 else cmd, user=args.user, hold=not args.no_hold,
                           timeout_s=args.timeout)
    return _emit(res)


def _cmd_run_harness(args: argparse.Namespace) -> int:
    prompt = sys.stdin.read() if args.prompt == "-" else args.prompt
    res = _open(args).run_cli(prompt, model=args.model, resume=args.resume, timeout_s=args.timeout)
    return _emit(res)


def _seconds(text: str) -> float:
    """A flag's wall seconds that must pass before anything happens (`--poll`, `--timeout`): a number > 0."""
    try:
        v = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of seconds") from None
    if not 0 < v < float("inf"):
        raise argparse.ArgumentTypeError(f"{text} must be a number of seconds > 0")
    return v


def _grace(text: str) -> float:
    """`--grace`: wall seconds the agent's processes get at the end, a number >= 0 (0: none)."""
    try:
        v = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of seconds") from None
    if not 0 <= v < float("inf"):
        raise argparse.ArgumentTypeError(f"{text} must be a number of seconds >= 0")
    return v


def _limits(text: str) -> dict:
    """`--limits cpus=2,memory=4g,pids=4096`: the agent container's limits, as the run records them."""
    from rgym.driver import compose
    try:
        return compose.parse_limits(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


WAKE_HELP = ("the wake to start once after the agent's computer has been started again, in place of the "
             "schedule's restart_wake; \"\" for none. Refused for a run whose schedule has no wakes: what such a "
             "run starts again is its agent.schedule.restart")
LIMITS_HELP = ("cpus=N,memory=<n>k|m|g,pids=N, each optional: the limits of the agent's container (the "
               "environments' are not limited); kept with the run")


def _harness_list(text: str) -> list[str]:
    """`--harness NAME`: a harness whose image `rgym build` makes, or `command`, the task's layer on the agent
    base; `NAME@VERSION` for a harness that can be built at another release (images.split_version). Several may be
    given at once, separated by commas."""
    from rgym import harness as profiles
    names = [n.strip() for n in text.split(",") if n.strip()]
    if not names or any(n.partition("@")[0] not in profiles.NAMES for n in names):
        raise argparse.ArgumentTypeError(f"{text!r}: choose from {', '.join(profiles.NAMES)}")
    try:
        for n in names:
            images.split_version(n)
    except images.BuildError as e:
        raise argparse.ArgumentTypeError(str(e)) from None
    return names


def _cmd_state(args: argparse.Namespace) -> int:
    print(json.dumps(_open(args).clock.state(), indent=2))
    return 0


def _cmd_collect(args: argparse.Namespace) -> int:
    """`rgym debug collect`: the record is in the run's volumes, so Docker is asked first whether it answers.
    When it does not, nothing is written: an artifacts/ folder that holds only the list of what failed would
    pass for the run's record (`rgym watch` serves that folder)."""
    from rgym.driver.episode import docker_problem
    ep = _open(args)
    down = docker_problem()
    if down:
        _say(f"{down}; nothing was collected")
        return 1
    print(ep.collect())
    return 0


def _cmd_end(args: argparse.Namespace) -> int:
    print(json.dumps(_open(args).end(grace_s=args.grace, wait=args.wait), indent=2))
    return 0


def _cmd_stop(args: argparse.Namespace) -> int:
    """`rgym stop`: end the run now and grade it. The request goes into the run directory (run.py STOP_REQUEST).
    A runner that follows the run reads it at its next pass, at most its `--poll` later, and runs the window-end
    procedure at the current time: the command then returns at once. With no runner, the command attaches one
    itself (Runner.start, Runner.run): a stack that is stopped is brought back, which asks for the run's keys as
    a resume does, and the runner starts nothing for a run with a stop request, so no wake and no restart
    command is started before the end. When the run cannot be brought back, the request is withdrawn: left in
    place, it would make the next `rgym resume` end the run. The request is printed (standard output, JSON) once
    it stands: at once when a runner follows the run, else when the run is back; a request that is withdrawn is
    not printed. A folder that does not open as a run is refused before anything is written."""
    from rgym.driver import grade as grade_mod
    from rgym.driver.run import STOP_REQUEST, Runner, RunError, _wall_iso, runner_pid
    d = _run_dir(args)
    if not (d / "episode.json").is_file():
        return _not_a_run(args)
    if (d / "end.json").exists():
        print(json.dumps({"run": d.name, "ended": True, "requested": False}, indent=2))
        return 0
    ep = _open(args)                    # a run directory that does not read is said so here (exit code 2)
    try:                                # a world's run, or a task's with no grader, is ended and not graded
        ends = "ends it and grades it" if grade_mod.has_grader(ep.experiment) else "ends it"
    except Exception:                   # noqa: BLE001 -- it only words a line: a run that does not load is still
        ends = "ends it"                # stopped, and the runner says why it is not graded
    req = {"requested_wall_iso": _wall_iso(), "by": args.by}
    tmp = d / (STOP_REQUEST + ".tmp")
    tmp.write_text(json.dumps(req) + "\n")
    os.replace(tmp, d / STOP_REQUEST)
    pid = runner_pid(d)

    def requested() -> None:
        print(json.dumps({"run": d.name, "ended": False, "requested": True, "runner_pid": pid, **req}, indent=2),
              flush=True)
    if pid is not None:
        requested()
        _say(f"the runner that follows {d.name}" + (f" (pid {pid})" if pid > 0 else "") + f" {ends}")
        return 0
    _say(f"no runner follows {d.name}: " + ("ending it and grading it here" if ends.endswith("grades it") else
                                            "ending it here"))
    try:
        r = Runner.start(args.run, runs_dir=Path(args.runs_dir))
    except RunError as e:               # a runner attached in between: the request is its to carry out
        requested()
        _say(e)
        return 0
    except BaseException:               # main() prints why
        (d / STOP_REQUEST).unlink(missing_ok=True)
        _say(f"{d.name} could not be brought back, so it is not stopped and the stop request is withdrawn:")
        raise
    requested()
    return 0 if r is None else r.run()


def _cmd_down(args: argparse.Namespace) -> int:
    if args.force and not (args.purge or args.volumes):
        _say("--force goes with --volumes or --purge")
        return 2
    _open(args).down(purge=args.purge, force=args.force, **({"volumes": True} if args.volumes else {}))
    return 0


class _WatchError(Exception):
    pass


def _watch_dir(args: argparse.Namespace) -> tuple[Path, str]:
    """The run directory and compose project of `RUN`, resolved as Episode.open does (the run
    directory need not have a compose file: a pulled or trimmed record is enough)."""
    from rgym.driver.episode import not_a_run
    d = _run_dir(args)
    if not (d / "episode.json").is_file():
        raise _WatchError(not_a_run(args.run, Path(args.runs_dir)))
    try:
        return d, json.loads((d / "episode.json").read_text())["project"]
    except (OSError, ValueError, KeyError) as e:
        raise _WatchError(f"{d} is not a run directory: {e}") from e



def _cmd_watch(args: argparse.Namespace) -> int:
    from rgym.driver import viewer
    if not 0 < args.port < 65536:
        _say(f"not a port: {args.port}")
        return 2
    try:
        d, project = _watch_dir(args)
    except _WatchError as e:
        _say(e)
        return 2
    if args.stop:
        found = viewer.containers(project)
        viewer.stop(project)
        print(f"{viewer.container_name(project)}: removed" if found else f"no viewer of {d.name} is running")
        return 0
    url = f"http://127.0.0.1:{args.port}/"
    from rgym import runarchive
    st = runarchive.state(d)
    if st == "incomplete":
        _say(f"{d}: an archive is there but not a whole one (an archive under way, or a broken one); "
             f"see {d / runarchive.NOTE}, the archive's own note")
        return 1
    if st == "archived":
        return _watch_archived(d, args.port, url)
    ended = (d / "end.json").exists()
    vols = [] if ended else viewer.existing_volumes(project)
    if not vols:                            # host mode: the frozen record, in process
        if not (d / "artifacts").is_dir():
            why = "end.json but no artifacts/" if ended else f"no artifacts/ and no volume of project {project}"
            _say(f"{d}: no record ({why})")
            return 1
        from rgym.viewer.server import serve
        print(url, flush=True)
        try:
            serve(d, bind="127.0.0.1", port=args.port, follow=False)
        except KeyboardInterrupt:
            pass
        return 0
    return _watch_container(viewer, d, project, vols, args.port, url, follow=not args.no_follow)


def _watch_archived(d: Path, port: int, url: str) -> int:
    """An archived run (src/rgym/runarchive.py): serve a checked view of it from the view cache,
    in process, as a finished run; the view goes when the viewer stops. The run directory is not touched."""
    import signal
    import threading
    import time
    from rgym import runarchive
    from rgym.viewer.server import serve
    _say(f"{d.name} is archived; checking {runarchive.ARCHIVE} and unpacking "
         f"{', '.join(runarchive.VIEW_FOLDERS)} into {runarchive.views_root()} (removed on exit) ...")

    def interrupt(signum, frame):           # a closed ssh session ends it as Ctrl-C does, so the view goes
        raise KeyboardInterrupt
    old = signal.signal(signal.SIGHUP, interrupt) if threading.current_thread() is threading.main_thread() else None
    t0 = time.monotonic()
    try:
        with runarchive.view(d) as vd:
            _say(f"view ready in {time.monotonic() - t0:.1f} s: {vd}")
            print(url, flush=True)
            try:
                serve(vd, bind="127.0.0.1", port=port, follow=False)
            except KeyboardInterrupt:
                pass
    except KeyboardInterrupt:
        return 0
    except (runarchive.ArchiveError, OSError) as e:
        _say(e)
        return 1
    finally:
        if old is not None:
            signal.signal(signal.SIGHUP, old)
    return 0


def _watch_container(viewer, d: Path, project: str, vols: list[str], port: int, url: str, *, follow: bool) -> int:
    """Container mode (a viewer container on the run's live volumes) in the foreground; whichever way it ends,
    its container is gone after."""
    import signal
    import subprocess
    import threading
    if not viewer.has_viewer(images.CORE_IMAGE):
        _say(f"{images.CORE_IMAGE} has no viewer (python -m rgym.viewer); rebuild it with "
             "`rgym build --only core` (safe while runs are under way: they use their pin tags)")
        return 1
    if viewer.containers(project):
        _say(f"a viewer of {d.name} is already running ({viewer.container_name(project)}); "
             f"remove it with `rgym watch --stop {d.name}`")
        return 1
    cmd = viewer.argv(project, d, port, vols, images.CORE_IMAGE, follow=follow)
    print(url, flush=True)
    _say(f"live, {viewer.container_name(project)} reading {', '.join(vols)}; Ctrl-C stops it")

    def interrupt(signum, frame):           # a closed ssh session (SIGHUP) or a kill ends it as Ctrl-C does
        raise KeyboardInterrupt
    on_main = threading.current_thread() is threading.main_thread()
    old = {s: signal.signal(s, interrupt) for s in (signal.SIGHUP, signal.SIGTERM)} if on_main else {}
    proc = None
    try:
        proc = subprocess.Popen(cmd)
        rc = proc.wait()
        return 0 if rc in (0, 130, 143) else rc
    except KeyboardInterrupt:
        return 0
    finally:
        viewer.stop(project)
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=10)
            except (subprocess.TimeoutExpired, KeyboardInterrupt):
                proc.kill()
        for s, h in old.items():
            signal.signal(s, h)


def _cmd_probe(args: argparse.Namespace) -> int:
    from rgym.driver import probe
    # the probe's two run directories go where every other command's do (`rgym --runs-dir …`)
    return probe.main(["--runs-dir", str(args.runs_dir), args.real, args.sim])


def _cmd_data_pack(args: argparse.Namespace) -> int:
    from rgym.driver import artifacts
    try:
        m = artifacts.pack_to(args.dir, args.out, note=args.note)
    except (artifacts.ArtifactError, OSError) as e:
        _say(e)
        return 1
    print(f"{m['count']} files, {m['bytes']} bytes, digest {m['digest']}")
    return 0


def _cmd_data_build(args: argparse.Namespace) -> int:
    from rgym.driver import recipes
    return recipes.command(args.name, window=args.window, clean=args.clean, yes=args.yes)


def _cmd_data_verify(args: argparse.Namespace) -> int:
    from rgym.driver import datacommands
    return datacommands.verify_command(args.what, args.manifest)


def _cmd_data_link(args: argparse.Namespace) -> int:
    from rgym.driver import datacommands
    return datacommands.link_command(args.name, args.dir, args.manifest)


def _cmd_data_unlink(args: argparse.Namespace) -> int:
    from rgym.driver import datacommands
    return datacommands.unlink_command(args.name)


def _cmd_data_fetch(args: argparse.Namespace) -> int:
    """`rgym data fetch NAME`, one artifact, or `rgym data fetch --task TASK`, what one run of a task is given."""
    from rgym.driver import datafetch
    if args.task is not None:
        if args.name is not None or args.days is not None or args.manifest is not None:
            _say("--task names a task: an artifact's NAME, --days and --manifest go without it")
            return 2
        return datafetch.task_command(args.task, variant=args.variant, config=args.config, truth=args.truth,
                                      yes=args.yes, jobs=args.jobs)
    if args.name is None:
        _say("name an artifact (rgym data fetch NAME) or a task (rgym data fetch --task TASK)")
        return 2
    if args.variant is not None or args.config is not None or args.truth:
        _say("--variant, --config and --truth go with --task TASK")
        return 2
    return datafetch.command(args.name, days=args.days, manifest=Path(args.manifest) if args.manifest else None,
                             yes=args.yes, jobs=args.jobs)


def _cmd_data_push(args: argparse.Namespace) -> int:
    import yaml
    from rgym.driver import artifacts, registry
    if not registry.RE_NAME.fullmatch(args.name):       # the input is wrong: nothing is hashed for it
        _say(f"--name: {args.name!r} is not an artifact name (<family>-<content>-<version>, lower case)")
        return 2
    try:
        m, entry = artifacts.push(args.dir, args.name, out=args.out, note=args.note, manifest=args.manifest)
    except (artifacts.ArtifactError, OSError) as e:
        _say(e)
        return 1
    print(f"{m['count']} files, {m['bytes']} bytes, digest {m['digest']}; manifest {args.out}; nothing was uploaded")
    print("# paste into datasets/registry.yaml (fill licence, sources and build):")
    print(yaml.safe_dump([entry], sort_keys=False, allow_unicode=True), end="")
    return 0


def _cmd_data_status(args: argparse.Namespace) -> int:
    from rgym.driver import datacommands
    return datacommands.status_command(args.name, variant=args.variant, config=args.config, as_json=args.json)


def _cmd_data_gc(args: argparse.Namespace) -> int:
    from rgym.driver import artifacts
    root = artifacts.data_root()
    try:
        orphans = artifacts.gc(root=root, runs_dir=Path(args.runs_dir))
    except artifacts.ArtifactError as e:
        _say(e)
        return 1
    if not orphans:
        print(f"nothing under {root} is unreferenced")
        return 0
    for p in orphans:
        print(f"{'would remove' if args.dry_run else 'removing'} {p}" + (" (a link; its target stays)" if p.is_symlink() else ""))
    if args.yes:
        try:
            artifacts.remove(orphans)
        except OSError as e:
            _say(e)
            return 1
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    """`rgym tasks | envs | harnesses list`."""
    from rgym.driver import listing
    return {"tasks": listing.tasks_list, "envs": listing.envs_list, "harnesses": listing.harnesses_list}[args.verb]()


def _cmd_show(args: argparse.Namespace) -> int:
    """`rgym tasks | envs | harnesses show NAME [--json]`."""
    from rgym.driver import listing
    show = {"tasks": listing.tasks_show, "envs": listing.envs_show, "harnesses": listing.harnesses_show}[args.verb]
    return show(args.name, as_json=args.json)


def _world_call(fn, *a) -> tuple[object, int | None]:
    """Run a worldinfo call; (value, None), or (None, exit code) after printing why it failed."""
    from rgym.driver import artifacts, worldinfo
    from rgym.manifest import ManifestError
    try:
        return fn(*a), None
    except ManifestError as e:
        _say(e)
        return None, 2
    except (worldinfo.WorldInfoError, artifacts.ArtifactError, OSError) as e:
        _say(e)
        return None, 1


def _cmd_lock(args: argparse.Namespace) -> int:
    from rgym.driver import worldinfo
    world, code = _world_call(_task_file, args.task)
    if code is not None:
        return code
    out = Path(args.out) if args.out else worldinfo.default_lock_path(world)
    named = not args.task.startswith(("./", "../", "/")) and not args.task.endswith((".yaml", ".yml"))
    if named and not args.out and not args.check and not out.resolve().is_relative_to(Path.cwd().resolve()):
        # a name may find its task in an installed package or in rgym's own content: no file is written there
        _say(f"{args.task} is found in {out.parent}, outside the current folder, and no lock file is written "
             "there: say where it goes with --out PATH")
        return 2
    if args.check:
        diffs, code = _world_call(worldinfo.check_lock, world, out)
        if code is not None:
            return code
        for line in diffs:
            print(line)
        if not diffs:
            print("ok")
        return 1 if diffs else 0
    new, code = _world_call(worldinfo.lock, world)
    if code is not None:
        return code
    changed: list[str] = []
    if out.exists():
        try:
            changed = worldinfo.diff(worldinfo.read_lock(out), new)
        except worldinfo.WorldInfoError:
            changed = ["(the old file was not a readable lock)"]
    _, code = _world_call(worldinfo.write_lock, out, new)
    if code is not None:
        return code
    for line in changed:
        print(f"changed: {line}")
    print(f"wrote {out} ({new['digest']})")
    return 0


def _add_debug_data(dsub) -> None:
    """`rgym debug data link | unlink | gc`."""
    dl = dsub.add_parser("link", help="check DIR against the registered manifest of NAME, then symlink "
                                      "$RGYM_DATA_ROOT/<name>-<digest12> to it (the bytes are already on this host); "
                                      "rgym never writes into or stamps a linked folder")
    dl.add_argument("name", metavar="NAME", help="the artifact's registered name")
    dl.add_argument("dir", metavar="DIR", help="the folder on this machine that holds its files")
    dl.add_argument("--manifest", default=None, help="the manifest file (default: NAME.rgym-artifact.json under "
                                                     "the folder that holds the registry's datasets/)")
    dl.set_defaults(func=_cmd_data_link)
    du = dsub.add_parser("unlink", help="remove the link that `link` laid for NAME; the folder it points to stays")
    du.add_argument("name", metavar="NAME", help="the artifact's registered name")
    du.set_defaults(func=_cmd_data_unlink)
    dg = dsub.add_parser("gc", help="artifact folders (<name>-<digest12>) under $RGYM_DATA_ROOT that no environment, "
                                    "task or grader rgym finds declares (those of the current folder, of the "
                                    "installed content packages and of rgym itself) and no unfinished run under "
                                    "--runs-dir recorded; nothing is listed while a content file does not load or an "
                                    "installed content package is not loaded")
    dgx = dg.add_mutually_exclusive_group(required=True)
    dgx.add_argument("--dry-run", action="store_true", help="list them")
    dgx.add_argument("--yes", action="store_true", help="remove them (a link is unlinked, its target stays)")
    dg.set_defaults(func=_cmd_data_gc)


class _Version(argparse.Action):
    """`--version`: the installed version, read only when it is asked for."""

    def __init__(self, option_strings, dest, **kw):
        super().__init__(option_strings, dest, nargs=0, default=argparse.SUPPRESS, **kw)

    def __call__(self, parser, namespace, values, option_string=None):
        from rgym.manifest import rgym_version
        print(f"rgym {rgym_version()}")
        parser.exit()


def _add_run_flags(p: argparse.ArgumentParser) -> None:
    """The argument and the flags that declare a run, for `rgym run` and `rgym debug up`."""
    p.add_argument("target", metavar="TASK|RUN.yaml",
                   help="a task's name (relivegym/price-check), a task's folder as a path that starts with ./, ../ "
                        "or /, or a run config's file (a name that ends in .yaml or .yml)")
    p.add_argument("--config", default=None, metavar="NAME",
                   help="one of the task's shipped run configs: configs/NAME.yaml or configs/NAME/run.yaml "
                        "(default, with no --harness: the task's defaults.run_config); the other flags lie over it")
    p.add_argument("--harness", default=None, metavar="H",
                   help="the harness: codex, claude-code, opencode, hermes or command")
    p.add_argument("--model", default=None, metavar="M", help="the model, as its provider spells it")
    p.add_argument("--effort", default=None, metavar="E", help="the reasoning effort, as the harness takes it")
    p.add_argument("--provider", default=None, metavar="NAME",
                   help="the provider, when several price the model, or a provider of your own")
    p.add_argument("--budget", default=None, type=float, metavar="USD",
                   help="the total and the per-day budget of every provider the run keeps")
    p.add_argument("--variant", default=None, metavar="V", help="the task's variant (default: its defaults.variant)")
    p.add_argument("--preset", default=None, metavar="PRESET",
                   help="the clock preset: skip-idle, instant-model-call or frozen (scaled needs clock.k, in a run "
                        "config)")
    p.add_argument("--name", default=None, metavar="NAME",
                   help="the run's whole name (default: <stem>-<YYYYMMDD>-<HHMM> in UTC; the run config's `name` "
                        "is the stem)")
    p.add_argument("--at-end", default=None, choices=("end", "pause"),
                   help="at the window end: end and grade the run, or hold it paused for `rgym continue --end`")
    p.add_argument("--limits", type=_limits, default=None, metavar="KEY=VALUE[,…]", help=LIMITS_HELP)


def _add_runner_flags(p: argparse.ArgumentParser, *, timeout: bool = True) -> None:
    """The flags of the runner that follows a run: `rgym run`, `rgym resume`, `rgym fork`."""
    p.add_argument("--grace", type=_grace, default=600.0, metavar="S",
                   help="wall seconds the agent's processes get after the schedule stops at the end (default 600)")
    p.add_argument("--poll", type=_seconds, default=30.0, metavar="S",
                   help="wall seconds between the runner's checks (default 30)")
    if timeout:
        p.add_argument("--timeout", type=_seconds, default=180, metavar="S",
                       help="wall seconds to wait for the run's containers (default 180)")
    p.add_argument("--no-grade", action="store_true",
                   help="do not grade the final checkpoint at the window end (`rgym resume` grades a run that "
                        "ended ungraded)")


def _run_arg(p: argparse.ArgumentParser, text: str = "a run's name under --runs-dir, or its run directory") -> None:
    p.add_argument("run", metavar="RUN", help=text)


def _add_debug(sub) -> None:
    """`rgym debug ...`: the steps of a run by hand, and what else is for people working on the framework."""
    u = sub.add_parser("up", help="create a run and start its containers only: no schedule, no runner; prints "
                                  "the run's name")
    _add_run_flags(u)
    u.add_argument("--timeout", type=_seconds, default=180, metavar="S",
                   help="wall seconds to wait for the run's containers (default 180)")
    u.set_defaults(func=_cmd_up)

    rs = sub.add_parser("resume", help="bring a stopped run's containers back with its volumes (for the agent, a "
                                       "reboot) and attach no runner; `rgym resume` then follows it")
    _run_arg(rs)
    rs.add_argument("--timeout", type=_seconds, default=180, metavar="S",
                    help="wall seconds to wait for the run's containers (default 180)")
    rs.add_argument("--wake", default=None, metavar="ID", help=WAKE_HELP)
    rs.set_defaults(func=_cmd_debug_resume)

    e = sub.add_parser("exec", usage="rgym debug exec [-h] [-u USER] [--no-hold] [--timeout S] RUN -- CMD...",
                       help="run a command in the agent's container: rgym debug exec RUN [-u USER] "
                            "[--no-hold] -- CMD...; the run's clock is held while it runs",
                       epilog="CMD... is everything after `--`: one argument is a shell line (run with bash -c), "
                              "several are a command and its arguments. The exit code is the command's.")
    _run_arg(e)
    e.add_argument("-u", "--user", default="agent", metavar="USER",
                   help="the user in the container that runs the command (default: agent)")
    e.add_argument("--no-hold", action="store_true", help="do not touch the clock's holds")
    e.add_argument("--timeout", type=_seconds, default=None, metavar="S",
                   help="wall seconds the command gets before it is stopped (default: no limit)")
    e.set_defaults(cmd=[])               # everything after `--`, split off in main()
    e.set_defaults(func=_cmd_exec)

    c = sub.add_parser("run-harness", help="run the run's harness once in the agent's container; the prompt `-` "
                                           "reads this command's standard input")
    _run_arg(c)
    c.add_argument("-m", "--model", required=True, help="the model, as the harness's own -m takes it")
    c.add_argument("--resume", metavar="ID", default=None, help="the harness's thread or session to continue")
    c.add_argument("--timeout", type=_seconds, default=None, metavar="S",
                   help="wall seconds the harness gets before it is stopped (default: no limit)")
    c.add_argument("prompt", metavar="PROMPT", help="the prompt, or - to read it from standard input")
    c.set_defaults(func=_cmd_run_harness)

    ck = sub.add_parser("checkpoint", help="take a checkpoint now")
    _run_arg(ck)
    ck.set_defaults(func=_cmd_checkpoint)

    co = sub.add_parser("checkout", help="rebuild the agent's files at a checkpoint into DEST")
    _run_arg(co)
    co.add_argument("checkpoint", metavar="CHECKPOINT", help="the checkpoint's id, as `rgym status` and "
                                                            "checkpoints.jsonl give it")
    co.add_argument("dest", metavar="DEST", help="the folder the files are written into")
    co.add_argument("--root", default="workspace", choices=("workspace", "home", "cron"),
                    help="which of the agent's file trees: its workspace, its home folder or its crontabs "
                         "(default: workspace)")
    co.set_defaults(func=_cmd_checkout)

    en = sub.add_parser("end", help="the window-end procedure now, with no grade: stop cron, grace, final "
                                    "checkpoint, collect, stop the containers (the volumes stay)")
    _run_arg(en)
    en.add_argument("--wait", action="store_true", help="first wait until the clock reports the window end")
    en.add_argument("--grace", type=_grace, default=600.0, metavar="S",
                    help="wall seconds the agent's processes get after cron stops (default 600)")
    en.set_defaults(func=_cmd_end)

    dn = sub.add_parser("down", help="remove the run's containers; the volumes stay unless --volumes or --purge")
    _run_arg(dn)
    dn.add_argument("--volumes", action="store_true",
                    help="also delete the volumes and keep the image pins, as `rgym run` does after the end and "
                         "the grade (a fork of the run needs the pins)")
    dn.add_argument("--purge", action="store_true", help="also delete the volumes and the image pins")
    dn.add_argument("--force", action="store_true", help="with --volumes or --purge: even if the run has not ended")
    dn.set_defaults(func=_cmd_down)

    sm = sub.add_parser("summary", help="the run report from the run directory: firings and their exits, refusals, "
                                        "requests per host, real-time waits, checkpoints, spend, the reward")
    _run_arg(sm)
    sm.add_argument("--json", action="store_true", help="the report as JSON")
    sm.set_defaults(func=_cmd_summary)

    pk = sub.add_parser("pack-record", help="rewrite a collected run directory into the packed record layout "
                                            "(record.json and parts/), checking every file before any is removed")
    _run_arg(pk)
    pk.add_argument("--unpack", action="store_true", help="restore the directory layout instead")
    pk.set_defaults(func=_cmd_pack_record)

    for name, func, text in (("state", _cmd_state, "the state of the run's clock as JSON"),
                             ("collect", _cmd_collect, "copy the run's record out of its volumes into the run "
                                                       "directory")):
        s = sub.add_parser(name, help=text)
        _run_arg(s)
        s.set_defaults(func=func)

    task_help = ("a task's name, a task's folder as a path that starts with ./, ../ or /, or the file that declares "
                 "it (a task.yaml, or a world file); or a world's name or folder, such as examples/garden")
    wl = sub.add_parser("lock", help="write the lock file of a task (what a run can see or reach, by sha256), or "
                                     "--check it")
    wl.add_argument("task", metavar="TASK|WORLD", help=task_help)
    wl.add_argument("--out", default=None, metavar="PATH",
                    help="the lock file (default: beside the task's file, .yaml -> .lock.json; required to write "
                         "the lock of a task that its name finds outside the current folder)")
    wl.add_argument("--check", action="store_true",
                    help="compare the lock on disk with a fresh one: ok and exit 0, else each differing item path "
                         "and exit 1")
    wl.set_defaults(func=_cmd_lock)

    pr = sub.add_parser("probe", help="the differential probe: one run in real mode and one in sim mode, compared")
    pr.add_argument("real", metavar="REAL.yaml", help="the run file of the run in real mode")
    pr.add_argument("sim", metavar="SIM.yaml", help="the run file of the run in sim mode")
    pr.set_defaults(func=_cmd_probe)

    dbd = sub.add_parser("data", help="put a folder already on this machine in place or take it away again, or "
                                      "list and remove the folders nothing uses")
    _add_debug_data(dbd.add_subparsers(dest="data_verb", required=True, metavar="<link|unlink|gc>"))


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="rgym")
    p.add_argument("--runs-dir", default="runs", metavar="DIR", help="where run directories live (default: runs)")
    p.add_argument("--version", action=_Version, help="print the version and exit")
    sub = p.add_subparsers(dest="verb", required=True, metavar="<command>")

    r = sub.add_parser("run", help="start a run of a task, or of a run config, and follow it to its end and its "
                                   "grade")
    _add_run_flags(r)
    r.add_argument("--yes", action="store_true",
                   help="answer yes to the question before a run: fetch the data the run lacks, build the data "
                        "that only a recipe gives, and build the images the run lacks, without asking. With no "
                        "terminal to ask at, a run that lacks data or images is refused without it. Data that "
                        "cannot be had still refuses the run, and so does a missing harness image: a run never "
                        "builds one (`rgym build --harness NAME` does)")
    r.add_argument("--dry-run", action="store_true",
                   help="print the effective run config and the resolved schedule (standard output, two YAML "
                        "documents) and what the run uses (standard error), and start nothing; no Docker, and a "
                        "key that is not set is a warning. A name in use and a window outside an environment's "
                        "span are refused as at a run")
    r.add_argument("--keep-volumes", action="store_true",
                   help="keep the run's volumes after the end and the grade (default: they are removed, and the "
                        "run directory and the image pins stay)")
    _add_runner_flags(r)
    r.set_defaults(func=_cmd_run)

    bs = sub.add_parser("bash", help="open an interactive shell in the agent's container of a new run: in a "
                                     "world with no task, or in a run of a task that you drive by hand",
                        description="The shell is the user `agent` in /workspace. Nothing else is started in the "
                                    "run: no harness, no schedule and, unless --cron, no cron service. With "
                                    "--world the run is removed when the shell exits (--keep keeps its record); "
                                    "with --task it is ended and graded then, as `rgym stop` ends a run. The "
                                    "runner's lines go to runner.log in the run directory while the shell is open.")
    which = bs.add_mutually_exclusive_group(required=True)
    which.add_argument("--world", default=None, metavar="W",
                       help="a world with no task: a world.yaml or a folder that holds one (a path that starts "
                            "with ./, ../ or /), or an example's name (examples/garden)")
    which.add_argument("--task", default=None, metavar="TASK",
                       help="a task: its name (relivegym/price-check), or its folder as a path that starts with "
                            "./, ../ or /; the run is `rgym run TASK`'s, with the instruction and the starting "
                            "files in place and nothing started")
    bs.add_argument("--at", default=None, metavar="TIME",
                    help="--world: where the run's clock starts (RFC 3339; default: the latest start among the "
                         "spans of the world's environments, else the current minute)")
    bs.add_argument("--end", default=None, metavar="TIME|+DURATION",
                    help="--world: where the run's clock stops: RFC 3339, or +<n>m|h|d from the start (default: "
                         "the earliest end among the spans, else none); needed for a world whose data is fetched "
                         "by day")
    bs.add_argument("--variant", default=None, metavar="V",
                    help="--task: the task's variant (default: its defaults.variant)")
    bs.add_argument("--preset", default=None, metavar="PRESET",
                    help="the clock preset: skip-idle, instant-model-call or frozen (default: skip-idle for a "
                         "world, the task's own for a task)")
    bs.add_argument("--cron", action="store_true",
                    help="run the cron service in the agent's container. Cron's wait for the next minute is a "
                         "time the clock jumps to, also while the shell sits at its prompt")
    bs.add_argument("--budget", default=None, type=float, metavar="USD",
                    help="the total and the per-day budget of every provider the run keeps; a world that lists "
                         "models needs it")
    bs.add_argument("--provider", default=None, metavar="NAME",
                    help="keep only this provider (default: every provider whose key is set)")
    bs.add_argument("--name", default=None, metavar="NAME",
                    help="the run's whole name (default: <stem>-<YYYYMMDD>-<HHMM> in UTC; the stem is the "
                         "task's name, or the name of the folder that holds the world file)")
    bs.add_argument("--keep", action="store_true",
                    help="--world: when the shell exits, collect the run's record and keep its run directory, for "
                         "`rgym status` and `rgym watch` (default: the run directory is removed)")
    bs.add_argument("--yes", action="store_true",
                    help="answer yes to the question before the run: fetch and build the data and build the "
                         "images it lacks")
    bs.add_argument("--no-grade", action="store_true", help="--task: do not grade the run when it ends")
    bs.add_argument("--keep-volumes", action="store_true",
                    help="--task: keep the run's volumes after the end and the grade")
    bs.add_argument("--grace", type=float, default=None, metavar="S",
                    help="--task: wall seconds the processes you left running get at the end (default 600)")
    bs.add_argument("--timeout", type=float, default=180, metavar="S",
                    help="wall seconds to wait for the run's containers (default 180)")
    bs.set_defaults(func=_cmd_bash)

    st = sub.add_parser("status", help="a run's state, its time and window end, spend against budgets, "
                                       "checkpoints and containers")
    _run_arg(st)
    st.add_argument("--json", action="store_true",
                    help="the runner's status as JSON, with the keys run, time_iso, window_end_iso and "
                         "label_mismatches")
    st.set_defaults(func=_cmd_status)

    so = sub.add_parser("stop", help="end a run now, at the current time on its clock, and grade it; with no "
                                     "runner following the run, this command ends it itself")
    _run_arg(so)
    so.add_argument("--by", default=None, metavar="TEXT",
                    help="who asks (kept in the request and in the run's end record)")
    so.set_defaults(func=_cmd_stop)

    rs = sub.add_parser("resume", help="come back to a run and follow it as `rgym run` does: its containers are "
                                       "started again when they are stopped (for the agent, a reboot)")
    _run_arg(rs)
    rs.add_argument("--wake", default=None, metavar="ID", help=WAKE_HELP)
    _add_runner_flags(rs)
    rs.set_defaults(func=_cmd_resume)

    pa = sub.add_parser("pause", help="hold a run in place with nothing lost: time held, model calls drained, "
                                      "the agent's container frozen, a checkpoint taken")
    _run_arg(pa)
    pa.add_argument("--at", default=None, metavar="TIME",
                    help="pause exactly at this time (RFC 3339) instead of now: a request the attached runner "
                         "carries out")
    pa.add_argument("--no-checkpoint", action="store_true", help="do not take a checkpoint at the pause")
    pa.add_argument("--drain-timeout", type=float, default=900.0, metavar="S",
                    help="wall seconds to wait for model calls under way before freezing anyway (default 900)")
    pa.add_argument("--by", default=None, metavar="TEXT", help="who asks (recorded)")
    pa.set_defaults(func=_cmd_pause)

    cn = sub.add_parser("continue", help="let a paused run go on; --end moves the window end first")
    _run_arg(cn)
    cn.add_argument("--end", default=None, metavar="TIME|+DURATION",
                    help="the new window end: RFC 3339, or +<n>m|h|d from the run's current time; checked against "
                         "the environments' spans and against the data the run was given (an end that needs days "
                         "the run does not have is refused: a longer run is a fork)")
    cn.add_argument("--at-end", default=None, choices=("end", "pause"),
                    help="what happens at the (new) window end from here on")
    cn.add_argument("--by", default=None, metavar="TEXT", help="who asks (recorded)")
    cn.add_argument("--timeout", type=_seconds, default=120.0, metavar="S",
                    help="with a runner attached, which carries the continue out: wall seconds to wait for its "
                         "answer (default 120; the runner of a running run looks at most every --poll of its own)")
    cn.set_defaults(func=_cmd_continue)

    fk = sub.add_parser("fork", help="start a new run from a checkpoint of another (which may have ended), then "
                                     "follow it as `rgym run` does")
    _run_arg(fk, "the parent: a run's name under --runs-dir, or its run directory")
    fk.add_argument("--at", default=None, metavar="CHECKPOINT|TIME",
                    help="the checkpoint to start from: its id, or a time (the latest checkpoint at or before "
                         "it); default the latest")
    fk.add_argument("--name", default=None, metavar="NAME", help="the new run's whole name (default <parent>-f<n>)")
    fk.add_argument("--end", default=None, metavar="TIME|+DURATION",
                    help="the new window end: RFC 3339, or +<n>m|h|d from the checkpoint; required when the "
                         "parent's end has been reached; checked against the environments' spans, and against "
                         "the window of a local build the parent ran on")
    fk.add_argument("--at-end", default=None, choices=("end", "pause"), help="in place of the parent's clock.at_end")
    fk.add_argument("--budgets", default=None, metavar="JSON",
                    help="budgets laid over the parent's, in a run config's form: {\"<provider>\": {\"budget_usd\": "
                         "40}}; spend goes on from the parent's")
    fk.add_argument("--limits", type=_limits, default=None, metavar="KEY=VALUE[,…]", help=LIMITS_HELP)
    fk.add_argument("--wake", default=None, metavar="ID", help=WAKE_HELP)
    fk.add_argument("--hold", action="store_true",
                    help="stop with the new run up and held at the checkpoint's time; `rgym resume` starts it")
    fk.add_argument("--yes", action="store_true",
                    help="answer yes to the question before the new run: fetch the data its window lacks and build "
                         "the images it lacks (never the agent's, which is the parent's) without asking")
    _add_runner_flags(fk)
    fk.set_defaults(func=_cmd_fork)

    w = sub.add_parser("watch", help="the viewer of a run on http://127.0.0.1:PORT/: live in a container while "
                                     "the run's volumes exist, else the run directory's record; read-only",
                       description=f"Live mode needs {images.CORE_IMAGE} with the viewer (`rgym build --only "
                                   "core`; rebuilding it while a run is under way is safe: runs use their "
                                   "pin tags). Ctrl-C stops the viewer, never the run.")
    _run_arg(w)
    w.add_argument("--port", type=int, default=7070, help="port on 127.0.0.1 (default 7070)")
    w.add_argument("--no-follow", action="store_true", help="live mode: read the volumes once, do not follow")
    w.add_argument("--stop", action="store_true", help="remove the run's viewer container")
    w.set_defaults(func=_cmd_watch)

    g = sub.add_parser("grade", help="run the task's grader on a checkpoint's artifacts; prints the grader's "
                                     "reward.json, appends scores.jsonl")
    _run_arg(g)
    g.add_argument("--checkpoint", default=None, metavar="ID",
                   help="the checkpoint to grade (default: the final one, else the latest)")
    g.add_argument("--no-build", action="store_true", help="do not rebuild the grader image")
    g.add_argument("--keep-artifacts", action="store_true",
                   help="keep the assembled copies of state, workspace, journal and clock under grades/<ck>/artifacts/")
    g.add_argument("--yes", action="store_true",
                   help="fetch the grader's truth data that is missing and has a published copy without asking "
                        "(the grade that `rgym run` makes at the window end does not ask when the list agreed to "
                        "before the run held that truth)")
    g.set_defaults(func=_cmd_grade)

    dr = sub.add_parser("doctor", help="check this machine for rgym: Docker Engine on this machine, BuildKit, "
                                       "Compose, the architecture, memory, free disk, the data root, file dates "
                                       "past 2126, which provider keys are set (by name), the hf extra, and the "
                                       "images of this rgym version; one line per check (ok, warn or FAIL), exit "
                                       "1 if a check fails")
    dr.add_argument("--json", action="store_true", help="the checks as one JSON object on standard output")
    dr.set_defaults(func=_cmd_doctor)

    b = sub.add_parser("build", help=f"build images on this machine: with no flag, {images.CORE_IMAGE} and "
                                     f"{images.AGENT_BASE_IMAGE}; prints one tag per line")
    b.add_argument("--harness", action="extend", type=_harness_list, metavar="NAME[@VERSION]",
                   help="also build this harness's image ("
                        + ", ".join(f"{c}: {images.cli_build(c).tag}" for c in images.cli_names())
                        + "), and with --task the task's agent layer on it; `command` is that layer on "
                          f"{images.AGENT_BASE_IMAGE}; codex@VERSION installs another Codex than "
                          f"{images.tested_version('codex')}, which rgym is tested with (repeatable)")
    b.add_argument("--task", action="append", metavar="TASK",
                   help="also build the task's environment images, its agent layer for each --harness (without "
                        "--harness: for the harnesses its own files name) and its grader; a task's name, or its "
                        "folder as a path that starts with ./, ../ or / (repeatable)")
    b.add_argument("--only", action="append", choices=[x.key for x in images.BUILDS], metavar="KEY",
                   help="build just this image: " + ", ".join(x.key for x in images.BUILDS)
                        + " (repeatable; --task still builds the task's images)")
    b.set_defaults(func=_cmd_build)

    path_or_name = "or a path to its folder that starts with ./, ../ or /"
    came_from = "where it comes from (this folder, an installed content package with its version, or rgym itself)"
    for group, one, many, listed, named, shown in (
            ("tasks", "task", "tasks",
             f"its name, {came_from}, and, of the run `rgym run TASK` makes, the length of its window and the "
             "state of the data it needs",
             f"a task's name (relivegym/price-check), {path_or_name}",
             "its summary, its variants with their windows, its shipped configs with the command that runs each, "
             "its environments with their hosts, modes, spans and data, its providers, assets, commitments and "
             "defaults, its grader, and where the data of a run stands on this machine"),
            ("envs", "environment", "environments",
             f"its name and {came_from}; a task's own environments have no name and are not listed",
             f"an environment's name (web, relivegym/exchanges), {path_or_name}",
             "where it comes from, its hosts, modes, span and data, with where each data artifact stands on this "
             "machine, and its env.yaml as loaded, every default filled in"),
            ("harnesses", "harness", "harnesses",
             "its name and what it runs",
             "a harness's name",
             "what it runs, the providers it can call, its features, its instruction file, its run command, and "
             "its image with whether that image is on this machine (Docker is asked only when it answers)")):
        lg = sub.add_parser(group, help=f"the {many} rgym finds by name, and one {one} as rgym loads it")
        lsub = lg.add_subparsers(dest="list_verb", required=True, metavar="<list|show>")
        ll = lsub.add_parser("list", help=f"one line for each {one} rgym finds: {listed}")
        ll.set_defaults(func=_cmd_list)
        ls = lsub.add_parser("show", help=f"one {one}: {shown}")
        ls.add_argument("name", metavar="NAME", help=named)
        ls.add_argument("--json", action="store_true", help="one JSON object")
        ls.set_defaults(func=_cmd_show)

    dt = sub.add_parser("data", help="data artifacts: the manifest an environment's env.yaml `data:` entry pins, "
                                     "the registry (datasets/registry.yaml) and the bytes under RGYM_DATA_ROOT")
    dsub = dt.add_subparsers(dest="data_verb", required=True,
                             metavar="<pack|build|verify|fetch|push|status>")
    dp = dsub.add_parser("pack", help="hash every file of DIR into a manifest; prints count, bytes and digest")
    dp.add_argument("dir", metavar="DIR", help="the folder that holds the artifact's files")
    dp.add_argument("--out", required=True, metavar="MANIFEST", help="where to write <name>.rgym-artifact.json")
    dp.add_argument("--note", default="", help="free text kept in the manifest")
    dp.set_defaults(func=_cmd_data_pack)
    db = dsub.add_parser("build", help="build NAME from its public source on this machine, with the recipe its "
                                       "registry entry names; what is built stands "
                                       "under $RGYM_DATA_ROOT as the registered artifact when the bytes are the "
                                       "same, else as a local build with a digest of its own")
    db.add_argument("name", metavar="NAME", help="an artifact's registered name (`rgym data status` lists them)")
    db.add_argument("--window", nargs=2, metavar=("START", "END"), default=None,
                    help="build only the UTC days that cover these two instants (each with an offset, END "
                         "exclusive); for a recipe that can build a part of its span")
    db.add_argument("--clean", action="store_true", help="empty the recipe's work folder first: fetch everything again")
    db.add_argument("--yes", action="store_true", help="do not ask before building")
    db.set_defaults(func=_cmd_data_build)
    dv = dsub.add_parser("verify", help="hash every file that is there of the registered artifact NAME in "
                                        "$RGYM_DATA_ROOT, or of the folder DIR against MANIFEST; prints ok and stamps "
                                        "the folder (a run made on it records it as verified), "
                                        "or lists the problems and exits 1; a file that is wrong removes the stamp, "
                                        "files that are only absent do not")
    dv.add_argument("what", metavar="NAME|DIR", help="an artifact's registered name, or with MANIFEST a folder")
    dv.add_argument("manifest", nargs="?", default=None, metavar="MANIFEST",
                    help="the manifest file (<name>.rgym-artifact.json) the folder DIR is checked against")
    dv.set_defaults(func=_cmd_data_verify)
    df = dsub.add_parser("fetch", help="the registered artifact NAME into $RGYM_DATA_ROOT/<name>-<digest12>, from "
                                       "the first of its registry entry's remotes that holds the files; "
                                       "every file is hashed against the manifest "
                                       "before it enters the folder, and a fetch that was stopped resumes. With "
                                       "--task in place of NAME: what one run of that task is given")
    df.add_argument("name", metavar="NAME", nargs="?", default=None,
                    help="an artifact's registered name (`rgym data status` lists them); left out with --task")
    df.add_argument("--task", default=None, metavar="TASK",
                    help="in place of NAME: fetch what one run of this task is given, entry by entry: each data "
                         "artifact of its environments that has a published copy, whole, or the files every run "
                         "needs and the days of the run's window for an entry that is kept by day. Nothing is "
                         "built. A task's name, or a path to its folder that starts with ./, ../ or /")
    df.add_argument("--variant", default=None, metavar="V",
                    help="with --task: the task's variant, whose window is the run's (default: the config's, "
                         "else the task's defaults.variant)")
    df.add_argument("--config", default=None, metavar="NAME",
                    help="with --task: one of the task's shipped run configs, which may leave an optional entry "
                         "out or switch a part on (default: the task's defaults.run_config; with none, every "
                         "entry the task declares)")
    df.add_argument("--truth", action="store_true", help="with --task: also the grader's truth data")
    df.add_argument("--days", nargs=2, metavar=("FIRST", "LAST"), default=None,
                    help="for an artifact kept as one file per stream and day: only the files every use needs and "
                         "the days from FIRST to LAST (YYYY-MM-DD, both included) of every stream")
    df.add_argument("--manifest", default=None, help="the manifest file (default: NAME.rgym-artifact.json under "
                                                     "the folder that holds the registry's datasets/)")
    df.add_argument("--yes", action="store_true", help="do not ask before downloading")
    df.add_argument("--jobs", type=int, default=None, metavar="N", help="files fetched at a time (default 8)")
    df.set_defaults(func=_cmd_data_fetch)
    dpu = dsub.add_parser("push", help="pack DIR into --out, refuse a NAME the registry holds under other bytes, and "
                                       "print the entry to paste; nothing is uploaded")
    dpu.add_argument("dir", metavar="DIR", help="the folder that holds the artifact's files")
    dpu.add_argument("--name", required=True, metavar="NAME", help="<family>-<content>-<version>, lower case")
    dpu.add_argument("--out", required=True, metavar="MANIFEST", help="where to write <name>.rgym-artifact.json")
    dpu.add_argument("--note", default="", help="free text kept in the manifest and the entry")
    dpu.add_argument("--manifest", default=None, metavar="PATH",
                     help="DIR's manifest from `rgym data pack`, used in place of hashing DIR again: DIR must match it "
                          "(sizes, no other file) and a file whose ctime is at or after PATH's mtime (the pack's start) "
                          "is hashed and must match")
    dpu.set_defaults(func=_cmd_data_push)
    ds = dsub.add_parser("status", help="the registered artifact NAME, or the data one run of TASK is given, or "
                                        "every artifact that the environments, "
                                        "tasks and graders rgym finds declare (those of the current folder, of the "
                                        "installed content packages and of rgym itself; a grader's truth too): its "
                                        "state on this host (verified, present, partly present, local build, "
                                        "missing, mismatch, manifest error, not available), the bytes present of "
                                        "the total, and the days present of an artifact kept by day; for a task, "
                                        "also what the run is given of each entry and how much of it is not here")
    ds.add_argument("name", metavar="TASK|NAME", nargs="?", default=None,
                    help="an artifact's registered name, or a task: its name, or a path to its folder that starts "
                         "with ./, ../ or /. The argument is tried as an artifact's name first")
    ds.add_argument("--variant", default=None, metavar="V",
                    help="for a task: its variant, whose window is the run's (default: the config's, else the "
                         "task's defaults.variant)")
    ds.add_argument("--config", default=None, metavar="NAME",
                    help="for a task: one of its shipped run configs, which may leave an optional entry out or "
                         "switch a part on (default: the task's defaults.run_config; with none, every entry the "
                         "task declares)")
    ds.add_argument("--json", action="store_true", help="the rows as JSON")
    ds.set_defaults(func=_cmd_data_status)
    dbg = sub.add_parser("debug", help="commands for people working on the framework: each step of a run by "
                                       "hand, the run report, a task's lock file, a data folder kept by hand")
    _add_debug(dbg.add_subparsers(dest="debug_verb", required=True, metavar="<command>"))
    return p


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    tail: list[str] = []
    if "--" in argv:                     # rgym debug exec RUN [options] -- CMD...
        i = argv.index("--")
        argv, tail = argv[:i], argv[i + 1:]
    args = _parser().parse_args(argv)
    args.argv = list(argv)               # as it was typed: a refusal names the command to run again
    dotenv.load()                        # `.env` of the current folder: rgym's own variables, and the keys by name
    _log_as_messages()
    loaded = sys.modules.get("rgym.manifest")
    if loaded is not None:               # a command before this one in the same process: its notes are said again
        loaded.forget_said()
    if tail:
        if getattr(args, "debug_verb", None) != "exec":
            _say("unexpected arguments after `--` (only `rgym debug exec RUN -- CMD...` takes them)")
            return 2
        args.cmd = tail
    from rgym.driver.clockclient import ClockError
    from rgym.driver.episode import NO_DOCKER, EpisodeError
    from rgym.manifest import ManifestError
    try:
        return args.func(args)
    except ManifestError as e:          # a file that does not load, a name that is not found: every problem
        _say(e)
        return 2
    except EpisodeError as e:           # 1, it could not be done; 2 for an error that says the input is wrong
        _say(e)
        return e.code
    except ClockError as e:
        _say(e)
        return 1
    except FileNotFoundError as e:      # a command that asks Docker, on a machine with no docker command
        if e.filename != "docker":
            raise
        _say(NO_DOCKER)
        return 1


if __name__ == "__main__":
    sys.exit(main())
