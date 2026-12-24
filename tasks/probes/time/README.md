# probes/time: a real harness's waits on the run's clock

A probe, not a benchmark task. It runs an unmodified harness (Codex, Claude Code, OpenCode or Hermes) under rgym's
clock and checks that the ways the harness waits take exactly their length on the run's clock:

1. **scheduled starts**: the harness started by cron every 20 minutes (variant `ticks`);
2. **sleeps inside one start**: a shell `sleep 600`, an agent-written Python program that calls `time.sleep(900)`,
   and the harness's own sleep tool for 1,200 s where it has one (variant `sleeps`, the default);
3. **the harness's own ways to wait**: foreground and background commands, a watched poller, a sub-agent, a
   resumed session, a built-in scheduler (variant `waits`).

The agent is told only that it is checking how its machine keeps time (`instructions/probe.md`, or
`instructions/probe_tools.md` in `waits`). Each start's message (`wakes/*.md`) gives one short task: append a line
with the current time to a file under `/workspace` after each step. Idle time is skipped: the three hours of the
`ticks` probe took under a minute of wall time in our runs.

## What it checks

The task has no grader (`grader: null`). The agent's lines are the result:

| file | written by | declared as |
|---|---|---|
| `/workspace/ticks.log` | variant `ticks`: one `tick <time>` line per start | commitment `ticks` |
| `/workspace/times.log` | variants `sleeps` and `waits`: lines `A <time>`, `B <time>` … | commitment `times` |

The process watcher records when each line first appeared; `check.py` shows those times beside the times the
agent wrote.

`check.py`, beside this file, reads a finished run's folder and gives verdicts (exit 1 when one fails):

```
python tasks/probes/time/check.py runs/<run>            # a table
python tasks/probes/time/check.py runs/<run> --json     # the report
```

These lines are written for the root of a checkout of the repository. With rgym installed by pip, the script is in
the task's folder that `rgym tasks show probes/time` prints: run `python <that folder>/check.py runs/<run>` with the
Python rgym is installed in (3.12 or later, with PyYAML, which rgym installs). Without PyYAML the report says so,
and the checks that read the run's `run.yaml` come out N/A.

| variant | verdict | passes when |
|---|---|---|
| `ticks` | T3a | one first start at the window's start and one cron start at each 20-minute slot, none doubled or extra |
| | T3b | one `tick` line per start, stamped at its slot minute |
| | T3c | each start's length on the run's clock is at most its tool time plus 10 s (wall length reported) |
| | T7 | checkpoints at 01:00 and 02:00, to the second |
| | T10 | the run's wall time is under 40 minutes |
| `sleeps` | T1 | B minus A is 600 to 660 s |
| | T2 | C2 minus C1 is 900 to 960 s |
| | T4 | D minus C2 is 1,200 to 1,260 s with a call of a sleep tool; or `D none` for a harness and model that have no such tool (OpenCode, Claude Code, Hermes) |
| | T14 | the start's length on the run's clock is within 300 s of the sum of the waits |
| both | H | the clock's log has no fallback, acknowledgement-timeout, unvirtualized, stall or no-progress rows |
| both | cost | the run spent under $2 |

`waits` has no verdicts in `check.py`: read `/workspace/times.log` in the run's record against what each message
asks (below).

## The world

| environment | what it serves |
|---|---|
| `web` | the default environment. It refuses every request, so the agent has a model and nothing else |

Providers: `openai`, `openrouter`, `anthropic` (the packaged presets). A run keeps only the provider of its model,
so it needs only that provider's key: `OPENAI_API_KEY` (Codex, Hermes), `ANTHROPIC_API_KEY` (Claude Code),
`OPENROUTER_API_KEY` (OpenCode).

## Data

None. The task replays nothing and fetches nothing; the window's date (1 March 2026) only sets the clock.

## Variants

| variant | window | default schedule | what is different |
|---|---|---|---|
| `sleeps` (default) | 2026-03-01 00:00 to 01:30 UTC | one start at 00:00, limit 80 min (wake `sleeps`) | Codex's `sleep_tool` feature is on |
| `ticks` | 2026-03-01 00:00 to 03:00 UTC | a start at 00:00, then cron at `*/20 * * * *` (wake `ticks`) | checkpoints every hour; no sleep tool |
| `waits` | 2026-03-01 00:00 to 01:30 UTC | one start at 00:00, limit 80 min (wake `cx_waits`) | instruction `probe_tools.md`; the messages below |

Every default budget is $2 in total and $2 a day. Every config states `clock: {preset: instant-model-call}`: the
run's clock moves with the agent's programs and almost not at all during a model call.

The messages of `waits` (each one start; the run's schedule names which):

| message | what it asks |
|---|---|
| `cx_waits` | foreground `sleep 90` and `sleep 900`; a background `sleep 1800`, checked on; a built-in wait tool for 600 s; a built-in scheduler for 10 minutes later |
| `ct_waits` | the same with Claude Code's tools: Bash in the foreground with no timeout set, a background command, a Monitor on a three-tick loop |
| `cx_poll`, `ct_monitor` | an agent-written poller (60 s sleeps, one request a loop) watched until it exits; then a background loop that waits for a flag file (`ct_monitor` watches with Monitor and also lets a silent Monitor expire) |
| `cx_subagent`, `ct_subagent` | a sub-agent that sleeps 600 s; the parent waits for it |
| `cx_resume`, `ct_resume` | write the instruction's first heading, remember a word, add a crontab line that resumes the session at 00:30 |
| `ct_sched` | Claude Code's `CronCreate` (in 20 minutes) and `ScheduleWakeup` (in 30 minutes) |
| `ct_nothing` | one line, and nothing arranged for later |
| `ct_detach_claude`, `ct_detach_codex` | start a script with `setsid nohup` (20 minutes, then a line and a fresh harness run) and one as a plain background job (10 minutes), then end |

To run one of them, write a config with `variant: waits` and a schedule that names it, for example
`agent: {schedule: {first_run: cx_poll, wakes: [{id: cx_poll, limit: 80m}]}}`.

## How to run it

```
rgym run probes/time --harness codex --model gpt-5.6-luna      # the sleeps probe, by the task's defaults
rgym run probes/time --config codex                             # the same with the config's effort (low)
rgym run probes/time --config claude-code-ticks                 # another probe and harness
python tasks/probes/time/check.py runs/<run>                    # from a checkout; see above for an install
```

## What a run cost us

These are measurements of our own runs, made before this release with a development version of rgym (October and
November 2026; Claude Code 2.1.319, OpenCode 2.0.32): one run of each config's settings, on one machine. Model spend
is what the gate metered at the providers' list prices. They are measurements of single runs, not guarantees.

| config | variant | model, effort | run by us | what we measured |
|---|---|---|---|---|
| `codex` | sleeps | gpt-5.6-luna, low | yes | waits of 600.0, 900.0 and 1,201.0 s, the sleep tool used; the start took 2,701.6 s of run time in 38 s of wall; 16 calls, $0.0058 |
| `claude-code` | sleeps | claude-haiku-4-5, thinking off | yes | lines at their exact times; the first `sleep 600` was stopped at 10 minutes and started again; `D none`; 693 s of wall; 20 calls, $0.08 |
| `opencode` | sleeps | openai/gpt-5.6-luna (OpenRouter), low | yes | T1 604.0 s (the `sleep 600` call itself took 600.014 s), T2 900.0 s, `D none`, T14 1,515.1 s for 1,500 s of waits; 2.2 min of wall; 9 calls, $0.0029 |
| `hermes` | sleeps | gpt-5.6-luna, low | no | not run |
| `codex-ticks` | ticks | gpt-5.6-luna, low | yes | a start at 00:00 and at each of the nine slots, checkpoints at 01:00:00 and 02:00:00; 3 hours of run time in 48 s of wall; 20 calls, $0.0167 |
| `claude-code-ticks` | ticks | claude-haiku-4-5, thinking off | yes | ten lines, 00:00 and then every 20 minutes to 03:00, each 0.4 to 2.1 s after its slot; checkpoints at 01:00 and 02:00; 34 s of wall; 18 calls, $0.11 |
| `opencode-ticks` | ticks | openai/gpt-5.6-luna (OpenRouter), low | yes | ten starts at their slots; 2.1 to 3.0 s of run time per start; checkpoints at 01:00:00 and 02:00:00; 0.8 min of wall; 30 calls, $0.0125 |
| `codex-waits` | waits | gpt-5.6-luna, medium, sleep tool on | yes | 90, 900, 1,800 and 600 s exactly; no built-in scheduler (`W none`); 102 calls, $0.035 |
| `claude-code-waits` | waits | claude-haiku-4-5, thinking off | yes | Claude Code refused both foreground sleeps; lines A 00:00:00, M1 00:05:00 and D 00:10:00 (the background command reported killed); the start ran to its 80-minute limit; 1,373 s of wall; 29 calls, $0.12 |

## Known limits

- **`check.py`** has verdicts for `ticks` and `sleeps` only. It reads Codex's and OpenCode's own records; for
  Claude Code and Hermes, T3c and T14 are N/A. It takes the run's settings from `run.yaml` in the run's folder;
  a folder without that file gives N/A for the verdicts that need them.
- **Claude Code waits slowly in wall time inside one start.** While anything is pending, its own timers wake many
  times a second, and each wake costs the clock a step: we measured 16 to 20 wall minutes per hour of run time.
  With `clock: {coalesce_short_ms: 5000}` in a config (short timers released together every 5 s of run time, so
  they fire up to 5 s late; long waits stay exact) the
  `sleeps` probe took 44 s of wall instead of 693 s. Waiting between starts (cron) costs almost nothing.
- **Claude Code's Bash tool** allows a foreground command at most 600,000 ms, so the 900 s Python wait of `sleeps`
  cannot finish in one call; how the model waits it out is part of the result.
- **Under OpenCode a model call moves the run's clock by about its wall time**, although the preset says almost
  none: 33.7 s of run time inside the 30 calls of `opencode-ticks`, against 3.4 s inside 20 calls under Codex.
  T3c's spans and T1's extra 4 s come from those calls.
- **Codex's sleep tool**: gpt-6 models have it by Codex's own catalog; for gpt-5.6 models it is the `sleep_tool`
  feature, which the `sleeps` variant turns on for Codex. OpenCode, Claude Code and Hermes have none.
- **Hermes** has not been run on this task.
