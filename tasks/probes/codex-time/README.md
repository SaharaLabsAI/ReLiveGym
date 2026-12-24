# probes/codex-time: Codex's own timers

A probe, not a benchmark task. Codex gets one prompt: read the date and time on its machine, sleep for a number of
minutes, read the time again, and report both times and how much time passed. The probe then prints how far the run's
clock moved while Codex worked, next to the sleep it was asked for. It checks that the sleeps Codex itself starts
follow the run's clock.

## What it checks

The probe is not graded: the task has no grader (`grader: null`) and keeps no score. It prints:

- the run's time before and after the Codex call, and the time that passed on the run's clock, next to the sleep the
  prompt asked for;
- the wall time the Codex call took;
- the model calls the gate metered: their number, input and output tokens, and their cost at the provider's prices;
- the number of clock jumps;
- up to five requests the gate refused or that failed;
- what Codex did, one line per completed step: each message and each shell command with its exit code and the start
  of its output.

You read the result by comparing the time that passed on the run's clock with the sleep that was asked for, and the
times Codex reports with the ones the probe prints. In `sim` mode, under the task's default clock
(`instant-model-call`), a model call barely moves the run's clock and time in which nothing runs is skipped, so a long
sleep does not take its length in wall time.

## The world

| environment | what it serves |
|---|---|
| `web` | the default environment: every host nothing else claims. In `sim` mode it refuses every request; in `real` mode it passes requests through |

The agent can call one provider, `openai` (`api.openai.com`), through the gate, which adds the key, meters every call
and refuses further calls once the budget is spent. A model the provider's price table does not list is refused.
There is no instruction file: the prompt is the probe's.

## Data

None. The task fetches nothing and mounts nothing.

## Variants

| variant | window |
|---|---|
| `default` | from 2026-04-01 09:00 UTC, one day |

## How to run it

The probe starts the run with nothing scheduled and gives Codex its prompt itself, so it does not run through
`rgym run`: its driver, `run.py` beside this file, runs it from the root of a checkout of the repository (below).
This release has no `rgym` command that runs a probe.

| config | harness, model | variant, budget | run by us |
|---|---|---|---|
| `codex` | Codex, gpt-5.6-luna | `default`, $1 | no |

The config states the run the probe builds: Codex, no schedule, no cron service in the agent's container, the
`instant-model-call` clock and a budget of $1. `rgym run probes/codex-time --config codex` starts the world with this
config but sends no prompt, so nothing runs in the agent's container. `rgym run probes/codex-time --harness codex` is
refused: the task has no instruction.

There is no config for Claude Code, OpenCode or Hermes: this probe is about Codex. `probes/time` checks the waits of
a harness against the run's clock and has a config for each of the four built-in harnesses.

`run.py`, beside this file, is the probe's driver: the prompt and the printing are in it. It starts a run of
`configs/codex.yaml` with its own flags laid over it (`--model`, `--minutes`, `--budget`, `--mode`, `--start`,
`--preset`), prints the time on the run's clock, runs Codex once with the prompt, prints the time again with the
model calls and their cost, collects the run's record, and leaves the run up for you to look at, with the commands
that end it. Run it from the root of a checkout, with rgym installed there:

```
export OPENAI_API_KEY=<your key>
.venv/bin/python tasks/probes/codex-time/run.py --minutes 5 --model gpt-5.6-luna
```

We have not run it with this release.

## What a run cost us

Every run makes paid OpenAI calls, and the gate stops at the budget ($1). The config has not been run by us, and our
notes hold no figure for an earlier run of this probe, so none is given here.

## Known limits

- One prompt, one Codex session: a check of the timers, not a measure of an agent's work.
- Codex decides how to sleep. A sleep it splits, shortens or refuses shows in its steps and in the time that passed.
- In `sim` mode the agent cannot reach any website: the default environment refuses every request.
- In `sim` mode the window's start is fixed by the variant, so the date Codex reads is that start, not today's.
- It runs from a checkout only, by its driver script (see How to run it).
