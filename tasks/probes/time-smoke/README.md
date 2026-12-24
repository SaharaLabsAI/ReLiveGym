# probes/time-smoke: a scripted model and one sleep

A harness probe, not a benchmark task. A scripted mock model answers every model call of the harness, and its default
script has the harness run one shell command: read the time, sleep for an hour, and read the time again. The check reads
the two times back. They should be one hour apart on the run's clock, while the hour passes in far less wall time. The
framework's own tests use this task too.

The task is not graded (`grader: null`) and has no score. Nothing in it depends on a model's skill: the mock's answers
are fixed by the script.

## What it checks

The check is the framework's stack test for this probe. Its default script is `scripts/sleep_date.json`:

```
date -u +%s; sleep 3600; date -u +%s      then the reply "done"
```

The test requires the two readings to be 3600 to 3601 seconds apart, the first one within five minutes of the window's
start, and the whole hour of waiting to take at most three minutes of wall time. It also checks the gate's accounting of
each model call. These are the test's thresholds, not measurements.

The other three scripts are used by the framework's stack tests in place of the default:

| script | what the mock asks the harness to do | what the test checks |
|---|---|---|
| `scripts/three_steps.json` | read the date three times, then reply "done" | with a budget of $0.0003 the third call is refused |
| `scripts/busy_yes.json` | run `yes > /dev/null` with a 10-second yield, without waiting on it | the harness gets its answer back after the 10-second yield while the command keeps the CPU busy, and no `yes` process is left at the end |
| `scripts/say_ok.json` | reply "ok" | Codex accepts the configuration the framework writes for it under `--strict-config`; the pause and fork tests use it as a minimal run |

## The world

| part | what it is |
|---|---|
| `echo` (`envs/echo/`) | the task's own environment, at `echo.example` and `*.echo.example`. `GET /now` returns the time of the request on the run's clock, `GET /headers` the request's headers, `GET /health` a short answer; anything else is a 404. It answers the same in both modes, and treats every request as a read |
| `web` | the default environment |
| `mockllm` | a service of the task: the scripted model. It follows the script for the model name `rgym-mock` only |
| `mock` | the task's one provider. It answers `api.openai.com` on `POST /v1/responses` and forwards to `mockllm`, with no key |

**No real model is called, and a run costs no money.** The provider has prices so that budgets and the cost ledger can
be tested: $1.00 per million input tokens, $0.10 cached, $10.00 output, for `rgym-mock`. The mock counts every reply as
100 input and 10 output tokens, so one call is $0.0002 on the ledger. The task's default budget is $5 of that pretend
money.

## Data

None. The task fetches nothing. Its only files besides code are the four scripts above, which are part of the task.

## Variants

| variant | window |
|---|---|
| `default` | 2026-04-01 09:00 to 12:00 UTC (three hours) |

The clock preset is `instant-model-call`: a model call takes almost no time on the run's clock, programs and tools take
their real duration, and idle time is skipped.

## How to run it

A harness run of this probe is built in code, one per harness, by the framework's stack tests: `test_codex.py` and
`test_opencode_stack.py` under `tests/integration/` of a checkout, run with `pytest -m docker` (the repository's
contributing guide says how). This release has no command that builds such a run. The tests load this task, and for
the harness set the harness and its image, the clock preset and the mock's script. For OpenCode they also add, in
memory, a second provider that answers `openrouter.ai` and points at the same mock, and make the mock answer with
OpenCode's tools. No file of the task carries this.

| harness | with this probe |
|---|---|
| `codex` | the mock answers with Codex's tools (its default). The framework's stack tests drive Codex against this mock |
| `opencode` | through the stack tests only, which add the second provider |
| `claude-code` | not possible: Claude Code calls `api.anthropic.com`, and the mock provider answers `api.openai.com` |
| `hermes` | not possible: the mock has no tool table for Hermes |

The task ships no run configs of its own (no `configs/` folder): a config of a built-in harness would need a mock that
differs per harness, which no file can say. So

```
rgym run probes/time-smoke --harness codex --model rgym-mock
```

is refused, because the task has no instruction for a harness, and `--config` has nothing to choose from. The
refusal, and the configs section of `rgym tasks show probes/time-smoke`, name the two test configs instead.

The two test configs, `tests/configs/sim.yaml` and `tests/configs/real.yaml`, run the world under the `command` harness
with nothing scheduled: they start the environments and the mock and leave the agent's container idle, which the
framework's tests build on. `real.yaml` runs in `real` mode with no end, until `rgym stop`; `real` mode is experimental.

```
rgym run tasks/probes/time-smoke/tests/configs/sim.yaml
```

That path is the one in a checkout of the repository, run from its root. With rgym installed by pip, give the path
that `rgym tasks show probes/time-smoke` prints for the test configs.

`rgym run` on `tests/configs/sim.yaml`, and `rgym debug probe` on the two test configs (which reported `equal`),
were run on 2026-12-06 with a development version just before the release, on an AWS m7i.4xlarge (amd64) and an
m7g.4xlarge (arm64).

## What a run cost us

Nothing: no real model is called. Wall time, measured on the same two machines on 2026-12-06: a run of the default
script under Codex, built as the stack tests build it and started by `rgym run`, ran its three-hour window in 32 s
(amd64) and 34 s (arm64); one wake of Codex that sleeps an hour on the run's clock, started with `rgym debug
run-harness`, took 16 s and 18 s in all: Codex's start, the mock model's calls, the two readings and the sleep.

## Known limits

- Two of the four built-in harnesses cannot be probed with this task (table above). `probes/time` checks a real
  harness's waits against the clock.
- The mock keeps no conversation state: it reads the step to answer from the request's history, so it follows its script
  whatever the harness sends.
