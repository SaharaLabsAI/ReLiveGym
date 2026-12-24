# Time

This page explains how the run's clock moves, how to choose a clock preset, and which limits of the clock you will
meet. Read [Concepts](concepts.md) first for the words clock, now, jump and preset.

A run has one of two modes. In `sim` the clock moves while the agent's container works and jumps over idle time; in
`real` the clock is the wall clock. `real` mode is experimental ([sim and real](#sim-and-real)).

Every program in the agent's container reads time from the run's clock: `date`, the shell's `sleep`, Python's
`time.sleep`, a socket timeout. The time library, loaded into every process of the agent's container, makes them do
so. That is why `sleep 3d` returns without waiting three days of wall time, and why `date` then prints a time three
days later. Programs it cannot reach are listed under [Limits you will meet](#limits-you-will-meet).

## What moves the clock

In `sim`, time on the run's clock flows while the agent's container works, at the rates of the run's
[preset](#presets). When everything is **idle**, meaning that no process of the agent's container is working and no
request is in flight, the clock makes a jump: it moves at once to the earliest due time. A due time is an instant
something waits for. There are three kinds:

| due time | set by | example |
|---|---|---|
| a wait in the agent's container | any process there, through the time library | `sleep 3600`, cron's wait for the next minute, a socket timeout |
| a runner deadline | the runner | a checkpoint at 00:00Z, the window end |
| an environment event | an environment, through its timers | the next item on a feed that someone listens to |

The clock always goes to the earliest of all due times, of all three kinds. The detector decides when everything is
idle: it watches the agent's processes from outside the agent's container. An environment event can be withdrawn or
moved when the environment's state changes, for instance when the agent acts first.

Under every preset the clock runs at wall speed in two cases: near a wait shorter than `short_wait_ms` (100 ms by
default), and during a wait the time library cannot see, such as one of a static binary.

Example 1 of the [quick start](quickstart.md#example-1-a-shell-in-a-world) shows these movements in the garden
world, a toy environment with made-up rules and no data. Between commands the seconds advance as you type, because a
shell at its prompt has no due time to jump to. `sleep 3d` jumps three days. A listener on the garden's feed gets its
notice at once in wall time, because the clock jumps to the environment's next event.

The environment hooks `next_due` and `on_due`, for acting at a due time, are not in this release. An environment acts
at a time of its own through timers; see [Feeds](environments.md#feeds).

## Presets

A preset names a pair of rates: how fast the run's clock moves while the agent's programs work, and while a model call
of the agent is in flight. A rate is `[numerator, denominator]`: seconds on the run's clock per second of wall time.
Idle time is skipped under every preset.

| preset | programs and tools | the agent's model calls | rates (tools, model) |
|---|---|---|---|
| `skip-idle` (the default) | real duration | real duration | `[1, 1]`, `[1, 1]` |
| `instant-model-call` | real duration | almost none | `[1, 1]`, `[1, 1000000]` |
| `frozen` | almost none | almost none | `[1, 1000000]`, `[1, 1000000]` |
| `scaled` with `k: [n, d]` | n/d times real | n/d times real | `k`, `k` |

When to use each:

- **`skip-idle`** when the world should move while the model thinks, as it would in a live deployment.
- **`instant-model-call`** when the model's latency should not count. The shipped ReLiveGym tasks and the probe tasks
  set it in their defaults.
- **`frozen`** for a program whose own computing time should not count.
- **`scaled`** for one uniform factor, with `k`.

Set it in a run config with `clock.preset`, on the command line with `--preset` on `rgym run` and `rgym bash`, or in
a task's `defaults.clock`. `--preset` takes `skip-idle`, `instant-model-call` or `frozen`; `scaled` needs `k` and is
set in a run config:

```yaml
schema: rgym/run/v1
task: relivegym/price-check
agent: {harness: codex, model: gpt-5.6-luna}
clock: {preset: scaled, k: [1, 2]}       # the clock moves half a second per wall second while the agent works
```

Explicit rates replace the preset's. Here model calls move the clock at half speed and programs at full speed:

```yaml
schema: rgym/run/v1
task: relivegym/price-check
agent: {harness: codex, model: gpt-5.6-luna}
clock: {rate_tools: [1, 1], rate_model: [1, 2]}
```

The layers combine key by key, highest first: a flag, the run config, the variant's `defaults`, the task's
`defaults`, the framework's default. A layer that sets `preset` discards `k`, `rate_tools` and `rate_model` of the
layers below it. Where each run's preset comes from:

| run | preset | set where |
|---|---|---|
| a run that says nothing | `skip-idle` | the framework's default |
| the eight ReLiveGym tasks, started by name | `instant-model-call` | each task's `defaults.clock` |
| the run configs shipped with the eight tasks | `instant-model-call` | written in each config as well |
| `examples/garden`, `rgym bash --world` | `skip-idle` | nothing set |
| the probe tasks | `instant-model-call` | their own `defaults.clock` |

### What the default preset changes

Under `skip-idle` a model call takes its real duration on the run's clock. So two runs of one run config differ in
their timing by the provider's latency, and a harness's time limit counts model time, as it would live. The wall time
of a run should be about the same under `skip-idle` and `instant-model-call`, because model calls take their wall time
under both; we have not measured this.

### The other clock keys

| key | type | default | meaning |
|---|---|---|---|
| `short_wait_ms` | 0 to 1000 | `100` | the clock runs at wall speed near a wait shorter than this |
| `coalesce_short_ms` | 0 to 60000 | `0` | a jump to a short wait lands this many milliseconds past it, waking every wait due by then |
| `at_end` | `end` or `pause` | `end` | at the window end: seal the run, or hold it for `rgym continue` |

Coalescing helps a harness whose timers wake many times a second while anything is pending: each wake costs the clock
a step. Claude Code is such a harness ([Wall time per hour on the clock](#wall-time-per-hour-on-the-clock) has the
figures). The price is that short timers fire up to 5 s late on the run's clock; long waits stay exact. The eight
ReLiveGym tasks set `coalesce_short_ms: 5000` in their defaults.

## Time limits of a harness

A wake's `limit` is how long one start may run on the run's clock before it is interrupted. Without `limit`, a wake
with `cron` gets the period minus five minutes; a wake without `cron` must give one. `limit: window` means the length
of the run's window, and is allowed only for a wake without `cron`. Beside `cron` a limit may not exceed 24 hours.

```yaml
schema: rgym/run/v1
task: relivegym/price-check
agent:
  harness: codex
  model: gpt-5.6-luna
  schedule:
    first_run: start
    wakes:
      - {id: start, limit: 3h}                           # once at the window's start, interrupted after 3 hours
      - {id: hourly, cron: "5 * * * *", message: null}   # every hour at :05; no limit given, so 55 minutes
```

What the limit counts depends on the preset. Under `skip-idle` the limit counts model time as well as tool time; under
`instant-model-call` a model call takes almost no time on the run's clock, so the limit counts tool time. The same
holds for an overlap with the next cron time: a cron start that finds the previous start still running does not run,
because the resolved command takes a lock, and whether the previous start is still running depends on which time
counts.

The base form of a schedule (`start`, `crontab` and `restart` lines) adds no limit and no lock. If you want one, write
`timeout` or `flock` into the line yourself:

```yaml
schema: rgym/run/v1
task: relivegym/price-check
agent:
  harness: command
  assets: {files: [./my_agent]}                          # your program at my_agent/workspace/program/run
  schedule:
    crontab:
      - '0 * * * * cd /workspace && timeout 50m program'   # timeout is your own command; rgym adds none
```

The schedule's keys are in [Schedule](reference/run-config.md#schedule); how each harness is started is in
[Harnesses](harnesses.md#schedules).

## Checkpoints and the window end

Checkpoints are runner deadlines. `checkpoints: {every: 1d, at: "00:00Z"}` takes one every day at 00:00Z, which is
what `relivegym/price-check` does by default; without `at` they count from the window's start. A final checkpoint is
always taken at the window end.

At the window end, `clock.at_end` decides what happens. With `end` (the default) the run is sealed and graded. With
`pause` it is held, and `rgym continue RUN` lets it go on; `rgym continue RUN --end TIME` or `--end +DURATION` moves
the end first, and the new end is checked against the data's time range and against the data the run was given: an end past the
window of a [local build](data.md#local-builds) the run uses is refused, and a new run is the way to a longer window.
`rgym run --at-end pause` sets it for one run. The flags are in [The life of a run](reference/cli.md#the-life-of-a-run).

## Limits you will meet

- **Static binaries see wall time.** The time library covers programs dynamically linked against glibc. A static, musl
  or Go binary sees real time, and while such a program waits, the clock runs at real speed instead of jumping. This is
  why each harness is a glibc build and why a custom agent's image starts from the agent base image; see
  [Your own agent](your-own-agent.md).
- **A shell at its prompt gives the clock nothing to jump to.** It waits without a timeout. In `rgym bash`, time passes
  at wall speed until some program waits with a timeout (under `frozen`, almost no time passes). A due time that is
  not your foreground command's is still jumped to while you sit at the prompt: a background job that sleeps, or a
  feed someone listens on. [The command line reference](reference/cli.md#how-the-clock-treats-the-shell) gives
  each preset.
- **`rgym bash` runs without cron,** and its run takes no scheduled checkpoint. Cron waits for the next minute,
  which is a due time; with cron off, a long `sleep` jumps in one step. `--cron` turns it on.
- **Model calls under OpenCode move the clock.** Under `instant-model-call` a model call of OpenCode moved the run's
  clock by about its wall time: 33.7 s on the run's clock inside 30 calls, against 3.4 s inside 20 calls under Codex (measured
  before this release with a development version, OpenCode 2.0.32, one run on one machine).
- **An hour on the run's clock has a wall cost.** It depends on how often the harness's own timers wake while it
  runs: see the next section.
- **Where the data ends, the clock stops.** When a world's data has an end, `rgym bash --world` adds
  `· data until <time>` to the line that gives the clock. At that time the clock stops, and a wait past it does not
  return; the line is the only warning. A graded run in `sim` must lie inside the data's time range, or it is
  refused.

## Wall time per hour on the clock

Each wake of a timer in the agent's container is a step of the clock, so the wall time a run takes depends on how
often the harness's timers wake while it runs. Between starts, when cron is all that waits, the clock jumps; inside
one start, a harness that polls many times a second makes it crawl. These figures were measured on the `probes/time`
task before this release, with a development version, one run on one machine each:

| what was running | run's clock | wall time |
|---|---|---|
| Codex, started every 20 minutes by cron (the `ticks` probe) | 3 hours | 48 s |
| Claude Code, the same | 3 hours | 34 s |
| one start of Codex that sleeps 600, 900 and 1,201 s with its sleep tool (the `sleeps` probe) | 2,701.6 s | 38 s |
| one start of Claude Code with a tool call pending, coalescing off | 1 hour | 16 to 20 minutes |
| the `sleeps` probe under Claude Code, coalescing off | the probe's waits | 693 s |
| the same with `clock: {coalesce_short_ms: 5000}` | the probe's waits | 44 s |

The Claude Code runs used version 2.1.319. The [time probe's card](../tasks/probes/time/README.md) has every run.

## sim and real

`real` is included but experimental: we have not tested it as we tested `sim`, and these pages describe it only here.
You set it in a run config with `mode: real`; there is no flag. In `real`:

- the clock is the wall clock, and the preset is ignored;
- the window's start is ignored, and an end written as a length (`"+2d"`) counts from the moment the run is created;
- the end may be `null` (`window: {end: null}`), so the run goes on until `rgym stop`;
- the data's time ranges are not checked;
- environments that have a live behaviour serve live, so a `real` run reaches the real internet. Read
  [Security](../SECURITY.md) before you start one.

## See also

- [Concepts](concepts.md)
- [Clock](reference/run-config.md#clock), in the run config reference
- [Harnesses](harnesses.md)
- [Environments](environments.md)
