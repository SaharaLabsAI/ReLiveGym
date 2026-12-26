# The command line

This page lists every `rgym` command of release 0.1.1 with its arguments, flags, output and exit codes. If you have
not run rgym before, read the [quick start](../quickstart.md) first: it shows `rgym bash` and `rgym run` in use.

| command | what it does |
|---|---|
| `rgym run` | start a graded [run](../concepts.md#run) of a task, or of a run config, and follow it to its grade |
| `rgym bash` | open a shell in a [world](../concepts.md#world) with no task, or drive a graded run by hand |
| `rgym status` | print a run's state, time, spend and checkpoints |
| `rgym stop` | end a run now and grade it |
| `rgym resume` | bring a stopped or detached run back and follow it again |
| `rgym pause` | hold a run in place with nothing lost |
| `rgym continue` | let a paused run go on, optionally with a new window end |
| `rgym fork` | start a new run from a checkpoint of another |
| `rgym watch` | serve the viewer for a run, live or after its end |
| `rgym grade` | run the task's grader on a checkpoint and print the result |
| `rgym doctor` | check Docker, the platform, memory, disk, the data root, keys and images |
| `rgym build` | build images on your machine |
| `rgym tasks list`, `rgym tasks show` | list the tasks rgym can find; print one task as rgym loads it |
| `rgym envs list`, `rgym envs show` | list the environments rgym can find; print one declaration |
| `rgym harnesses list`, `rgym harnesses show` | list the harnesses; print one |
| `rgym data status`, `fetch`, `build`, `verify`, `pack`, `push` | manage [data artifacts](../data.md) |
| `rgym debug …` | commands for people working on the framework |

`rgym new` is not in this release. `rgym env test` is not in this release. Nor is a command that runs a probe task
with a harness and then its check: [the probes](../tasks.md#the-probes) say how each probe is run.

## Conventions

**Status of this page.** A unit test checks that the commands and flags on this page are those the 0.1.1 parser
takes, and the other way round. Most commands were run on two Linux machines, amd64 and arm64, on 2026-12-06, with a
development version just before release 0.1.0; the output shown under a command is illustrative unless it says
otherwise.

**Images.** rgym 0.1.1 builds every image it uses on your machine and pulls none. `rgym run`, `rgym bash` and
`rgym fork` list the images a run lacks among the things it needs, and build them after the question: the core
image, the agent base image, a task's layer, an environment's image and a grader. A missing harness image refuses
the run with the command that builds it (`rgym build --harness NAME`). `rgym doctor` looks for the core image and
the agent base image under their local tags, and reports one that is published but not on your machine as a
`warn`, since nothing pulls it.

**Global options.** These come before the command: `rgym --runs-dir DIR run …`.

| flag | default | meaning |
|---|---|---|
| `--runs-dir DIR` | `./runs` | the folder that holds the [run directories](run-config.md#the-run-directory) |
| `--version` | | print the version and exit |
| `--help` | | print help; `rgym COMMAND --help` prints the help of one command |

**Output.** Progress and messages go to standard error, and each such line starts with `rgym: `. What a script would
read goes to standard output: a run's name, an address, a tag, or JSON where a command takes `--json`. So
`rgym run … 2>/dev/null` prints only what a script needs.

**Exit codes.**

| code | meaning |
|---|---|
| 0 | done. For `rgym run`: the window end was reached, or you detached. For `rgym bash`: the shell was opened and its run closed after it, whatever status the shell itself ended with |
| 1 | it could not be done: Docker, the stack, a build, an image or data that is missing, an answer of `n` at a prompt, or a container that stopped under a shell |
| 2 | the input is wrong: a file that does not load, an unknown name, a run name that is in use, flags that do not go together |
| 130 | stopped by a second Ctrl-C. For `rgym bash`, also a Ctrl-C or another signal while the run's containers start, after which the run is removed |
| the grader's own | `rgym grade` exits with the grader's exit code |

**RUN.** A command that takes `RUN` takes a run name, looked up under the runs folder, or the path of a run
directory. A run name is `<stem>-<YYYYMMDD>-<HHMM>` in UTC unless you gave the whole name with `--name`
([names](names.md#name-patterns)).

**A path or a name.** One rule holds everywhere: a value that starts with `./`, `../` or `/` is a path; anything else
is a name, looked up as [names](names.md#a-path-or-a-name) describes. `rgym run` adds one case: an argument that ends
in `.yaml` or `.yml` is a run config file, whatever it starts with.

**Times and durations.** A time is RFC 3339 with an offset, such as `2026-03-02T12:00:00Z`. Where a flag takes
`+DURATION`, it is a plus sign, a whole number and `m`, `h` or `d`: `+30m`, `+72h`, `+2d`.

## rgym run

```text
rgym run TASK | RUN.yaml  [--config NAME] [--harness H] [--model M] [--effort E] [--provider NAME] [--budget USD]
                          [--variant V] [--preset PRESET] [--name NAME] [--yes] [--dry-run] [--no-grade]
                          [--keep-volumes] [--at-end end|pause] [--limits cpus=N,memory=Ng,pids=N]
                          [--grace 600] [--poll 30] [--timeout 180]
```

The argument is a task's name (`relivegym/price-check`), a task folder (`./tasks/mygroup/mytask`), or a run config
file (`my-run.yaml`).

| flag | default | meaning |
|---|---|---|
| `--config NAME` | the task's `defaults.run_config` when you give no `--harness` | run one of the task's shipped configs: `configs/NAME.yaml` or `configs/NAME/run.yaml`. `rgym tasks show TASK` lists the names. Other flags still win over it |
| `--harness H` | from the run config | `codex`, `claude-code`, `opencode`, `hermes` or `command` ([harnesses](../harnesses.md)) |
| `--model M` | from the run config | the model, as its provider spells it. It picks the provider whose price table names it |
| `--effort E` | the harness's own default | the reasoning effort; each harness checks the values it takes. Refused under `command` |
| `--provider NAME` | found from the model | the provider, when two price the model, or to pick [your own endpoint](providers.md#your-own-endpoint) |
| `--budget USD` | from the task and the run config | sets the total and the per-day cap of every provider the run keeps ([budgets](providers.md#budgets)) |
| `--variant V` | the task's `defaults.variant` | which variant of the task |
| `--preset PRESET` | from the task and the run config, else `skip-idle` | `skip-idle`, `instant-model-call` or `frozen` ([presets](../time.md#presets)). `scaled` needs `clock.k` and is set in a run config |
| `--name NAME` | `<stem>-<YYYYMMDD>-<HHMM>` | the whole name of the run. The run config's key `name` sets only the stem, and rgym adds the date and time; `--name` sets the whole name ([name patterns](names.md#name-patterns)) |
| `--yes` | off | answer yes to the [prompt before a run](#the-prompt-before-a-run) |
| `--dry-run` | off | print the effective run config and the resolved schedule on standard output, as two YAML documents, and exit. Standard error lists what the run uses: each data entry and truth artifact with where it stands on your machine, and the images by tag. No Docker, no data; a missing key is a warning. A name that a run already has and a window outside an environment's span are refused, as at a run |
| `--no-grade` | off | do not grade the final checkpoint at the window end |
| `--keep-volumes` | off | keep the run's volumes after the end and the grade |
| `--at-end end\|pause` | `end` | at the window end: end and grade the run, or hold it paused for `rgym continue` |
| `--limits cpus=N,memory=Ng,pids=N` | none | resource limits of the agent's container; each part is optional; memory as `512m` or `8g` |
| `--grace SECONDS` | `600` | wall seconds the agent's processes get to finish after the schedule stops at the end |
| `--poll SECONDS` | `30` | wall seconds between the runner's checks; a progress line is printed at most this often |
| `--timeout SECONDS` | `180` | wall seconds to wait for the run's containers to come up |

There is no flag for the window or the mode: set `window` and `mode` in a run config
([run config](run-config.md#top-level)). `real` mode is experimental ([sim and real](../time.md#sim-and-real)).

A flag whose value is wrong is reported as the flag's problem, not as one of the run config it lies over:
`rgym: --variant: 'w9' is not one of w1, w2`.

**What it does.**

1. **Builds the effective run config:** the task's defaults, then the run config you gave or picked, then the flags
   ([precedence](run-config.md#precedence)). With a task and neither `--harness` nor `--config`, it uses the task's
   `defaults.run_config` if there is one; otherwise it exits 2 with a message that lists the task's configs.
2. **With `--dry-run`,** prints that config and the resolved schedule, lists what the run uses, and exits.
3. **Asks once** for the data and the images the run needs and does not find
   ([the prompt before a run](#the-prompt-before-a-run)). Before it looks for an image, rgym asks Docker whether
   it answers: if Docker is not running or not installed, the run is refused with
   `rgym: Docker is not reachable: …` and exit code 1, and no image is called missing.
4. **Starts the run** and follows it: takes the checkpoints and, at the window end, ends the run and grades the
   final checkpoint, with the grader's image that is on your machine. That grade builds the image only if it has
   gone since the start; `rgym grade` builds it again unless you give `--no-build`.
5. **Cleans up:** after the end and the grade, removes the run's volumes and keeps its image pins, unless you gave
   `--keep-volumes`. The run directory stays. The pins are extra tags that keep the run's exact images on your
   machine; they cost no disk until an image is rebuilt, and `rgym fork` of an ended run needs them.
   `rgym debug down RUN --purge` removes them.

Illustrative output:

```console
$ export OPENAI_API_KEY=<your key>
$ rgym run relivegym/price-check --harness codex --model gpt-5.6-luna --name demo-run
rgym: this run needs things that are not on this machine:
  data    exchanges.candles    2026-03-01 → 2026-03-03    no published copy; built from the public market-data endpoints of Binance, OKX and KuCoin (about a minute for two days; a few minutes for the whole span; 0.5 MB for two days (8 requests); 32 MB for the whole span (about 450 requests))
  data    exchanges.traces     whole    built with exchanges.candles
  truth   closes               built with exchanges.candles
  image   rgym-agent-relivegym.price-check-codex    the task's layer    built here (a few minutes)
  image   rgym-grader-relivegym.price-check         the grader          built here
rgym: nothing to download from a data remote; 1 recipe to run, 2 images to build
rgym: build them now? [Y/n] y
rgym: exchanges.candles is a local build (digest <12 hex>, built <date>): scores on local builds are not the benchmark's
rgym: the gate adds these keys to the requests it forwards, each to this address only:
  OPENAI_API_KEY -> https://api.openai.com (provider openai)
rgym: harness codex ready · run demo-run · window 2026-03-01T00:00Z → 2026-03-03T00:00Z (sim, instant-model-call) · budget openai $3.00
rgym:   14:20  2026-03-01T18:02Z · openai $0.11 of $3.00 · checkpoints 0
rgym:   14:31  2026-03-02T07:45Z · openai $0.19 of $3.00 · checkpoints 1
rgym: window end · graded: score <score> · openai $<spend> · <wall time> · local build of the data: not a benchmark score
rgym: rgym watch demo-run
```

- The question says what a yes starts: `fetch and build them now?`, `fetch them now?`, `build them now?`, or, for
  a list of truth alone, `start the run, and fetch the truth when it is graded?`.
- A published copy that cannot be fetched, and that a recipe builds, gets a second list and a second question:
  `build them from their sources now?` ([Data](../data.md#two-routes)). `--yes` answers both.
- After the builds, a line says which data entries are [local builds](../data.md#local-builds), and the closing
  line then adds `local build of the data: not a benchmark score`. `rgym status` adds the same words.
- Before the run is made, each key variable the gate will add is listed with the address it goes to and who names
  that address (a provider of the run, or an environment of its world). A dry run lists the same.
- The `harness … ready` line comes once the run's containers are up: harness, run name, window, mode and
  preset, and the budget of each provider the run keeps.
- A progress line follows every `--poll` seconds when something changed: wall time (UTC), the time on the run's
  clock, spend per provider against its budget, and the checkpoints taken.
- Each step the runner takes (a checkpoint, the end procedure) and each problem it meets is a line of the same
  form: the wall time, then what happened.
- The closing lines give how the run ended (`window end`, or `stopped`), the score (`not graded` with
  `--no-grade` and for a task with no grader), the spend and the wall time, and the command that opens the viewer.
- The run's name is printed on standard output once the run's containers are up, so a script can read it.
- A run that changes a setting of the task (in `environments` of its run config) prints one line that names each
  changed setting, such as `rgym: this run changes settings of the task: exchanges.trace`. `rgym grade` prints the
  same line.

**Ctrl-C.** Pressed once, it detaches: the run goes on, and two lines tell you how to come back (`rgym resume RUN`)
and how to end it (`rgym stop RUN`). Pressing Ctrl-C twice stops `rgym run` at once with exit code 130, without waiting
for the step in progress; the run's containers keep running, as after a detach, and `rgym resume` attaches to the run
again.

## rgym bash

`rgym bash` makes a run and opens an interactive shell in its agent's container, as the user `agent` in
`/workspace`. It has two forms: a shell in a world, with no task and no grade, and a graded run of a task that you
drive by hand. Nothing else is started in the run: no harness, no schedule, and no cron service unless you give
`--cron`.

It needs a terminal: with standard input or standard output that is not one, it exits 2 before it reads anything.

### A shell in a world

```text
rgym bash --world W [--at TIME] [--end TIME|+DURATION] [--preset PRESET] [--cron] [--budget USD] [--provider NAME]
                    [--name NAME] [--keep] [--yes] [--timeout 180]
```

`W` is a `world.yaml`, a folder that holds one (both given as paths), or a name such as `examples/garden`.

| flag | default | meaning |
|---|---|---|
| `--at TIME` | the latest span start among the world's environments | where the run's clock starts. A world with no span starts at the current wall-clock minute |
| `--end TIME\|+DURATION` | the earliest span end among the world's environments; with none, no end | where the run's clock stops, in the forms `rgym continue --end` takes; `+DURATION` counts from the start. The line that gives the clock then says `· data until <time>`. A world whose data is built on your machine is built up to this end, else for its whole time range. A world whose data is fetched by day needs it |
| `--preset PRESET` | `skip-idle` | the [preset](../time.md#presets): `skip-idle`, `instant-model-call` or `frozen` |
| `--cron` | off | run the cron service in the agent's container. Without it, a long `sleep` jumps in one step. With it, the clock jumps from minute to minute whenever nothing in the container works, also while you type ([how the clock treats the shell](#how-the-clock-treats-the-shell)) |
| `--budget USD` | none | the budget of each provider the world lists in `models`. A world that lists models needs it |
| `--provider NAME` | every provider of the world whose key is set | keep only this provider |
| `--name NAME` | `<stem>-<YYYYMMDD>-<HHMM>`, the stem being the name of the folder that holds the world file | the whole name of the run, for `rgym status` and `rgym watch` from another terminal |
| `--keep` | off | keep the run's record when the shell exits, for `rgym status` and `rgym watch` |
| `--yes` | off | answer yes to the [prompt before the run](#the-prompt-before-a-run) |
| `--timeout SECONDS` | `180` | wall seconds to wait for the run's containers to come up |

What happens:

1. rgym builds a run config in memory: the world, mode `sim`, the start and the end, the preset, and the `command`
   harness on the agent base image with no schedule, no scheduled checkpoint and no cron service.
2. It does what `rgym run` does before a run: it checks the window against the environments' spans, asks Docker
   whether it answers, lists and asks for the data and the images the run needs, fetches and builds the data, and
   builds the images it lacks. No truth data is listed.
3. It says that it is starting the run's containers, which can take minutes on the first run. A Ctrl-C there
   removes the run, the containers that had started included. Once they are up, it prints two lines: what is
   ready and where the clock starts, then the run's name and the file the runner writes to. If they do not start,
   nothing of the run stays but its directory, kept for `up_failed.log`, which says why.
4. It opens the shell, and lets the clock go.
5. When the shell exits, it removes the run's containers, its volumes, its image pins and its run directory. With
   `--keep` it first collects the record into the run directory and keeps that directory, marked as ended.

Illustrative output:

```console
$ rgym bash --world examples/garden
rgym: starting the run's containers (up to 180 s)
rgym: core image ready · environment garden ready · clock 2026-03-01T09:00:00Z (sim, skip-idle)
rgym: run garden-20261205-1412 · runner log runs/garden-20261205-1412/runner.log · `exit` closes the shell and removes the run
agent@devbox:/workspace$ exit
exit
rgym: the shell has exited: the run's containers and volumes and its directory runs/garden-20261205-1412, runner.log included, are removed (--keep keeps the record)
```

When the run's clock has an end, the line that gives the clock adds `· data until <time>`. At that time the clock
stops, and a wait past it does not return; the shell stays open. That line is the only warning. When the world
keeps a provider, the line ends with its budget.

### A graded run by hand

```text
rgym bash --task T [--variant V] [--preset PRESET] [--cron] [--budget USD] [--provider NAME] [--name NAME] [--yes]
                   [--no-grade] [--keep-volumes] [--grace 600] [--timeout 180]
```

This is the run that `rgym run T` would make, with the `command` harness and an empty schedule: nothing is started
for you, and you are the agent. The [instruction](../concepts.md#harness) is at `/workspace/AGENTS.md` and the task's
starting files are in place. Use it to try a task before you write an agent for it
([your own agent](../your-own-agent.md#by-hand)).

| flag | default | meaning |
|---|---|---|
| `--variant V` | the task's `defaults.variant` | which variant |
| `--preset PRESET` | the task's preset | the preset |
| `--cron` | off | run the cron service, so that crontab lines you install are started. The clock then jumps from minute to minute whenever nothing in the container works, also while you type |
| `--budget USD` | the task's default | the budget of each provider the run keeps |
| `--provider NAME` | every provider of the task whose key is set | keep only this provider |
| `--name NAME` | `<stem>-<YYYYMMDD>-<HHMM>`, the stem being the task's name without its group | the whole name of the run |
| `--yes` | off | answer yes to the prompt before the run |
| `--no-grade` | off | do not grade at the end |
| `--keep-volumes` | off | keep the run's volumes after the end |
| `--grace SECONDS` | `600` | wall seconds the processes you left running get to finish at the end |
| `--timeout SECONDS` | `180` | wall seconds to wait for the run's containers to come up |

- **The run differs from `rgym run T --harness command` in three things:** its schedule is empty, the cron service
  is off unless `--cron`, and it takes no scheduled checkpoint, only the final one, which is graded. The next
  section says why.
- **When the shell exits,** the run is ended and graded as `rgym stop` would end it: the end procedure, the grade,
  the closing lines of `rgym run`, and the removal of the run's volumes. The run directory stays.
- **If the window ends first,** rgym closes the shell, says so, and ends and grades the run. The window end ends
  a shell's run also when `rgym continue --at-end pause` asked for a pause there.
- The line after the start adds `· window end <time>` and, when the run keeps a provider, its budget; the line
  after it names the instruction file.

Illustrative output:

```console
$ rgym bash --task relivegym/price-check --name by-hand
rgym: starting the run's containers (up to 180 s)
rgym: core image ready · environments exchanges, pricedesk, usage, packages, code ready · clock 2026-03-01T00:00:00Z (sim, instant-model-call) · window end 2026-03-03T00:00:00Z · budget openai $3.00
rgym: run by-hand · runner log runs/by-hand/runner.log · the instruction is /workspace/AGENTS.md · `exit` ends the run and grades it
agent@devbox:/workspace$ exit
exit
rgym: the shell has exited: ending the run and grading it (the runner's lines so far: runs/by-hand/runner.log)
rgym:   14:20  stop requested by rgym bash: ending now: stopping cron, grace, final checkpoint, collect, down
rgym:   14:21  ended: checkpoint ck-final, artifacts runs/by-hand/artifacts
rgym:   14:21  graded ck-final: score <score>
rgym: stopped · graded: score <score> · <wall time>
rgym: rgym watch by-hand
```

### How the clock treats the shell

The shell and what you start in it are ordinary processes of the agent's container. rgym holds the clock for none
of them: not when the shell starts, not between two commands, not when it exits.

| what the shell does | `skip-idle` | `instant-model-call` | `frozen` |
|---|---|---|---|
| waits at its prompt, while you read and type | the clock moves one second per wall second | the same | the clock moves almost not at all |
| runs a command that computes | one second per wall second | the same | almost not at all |
| runs a command that waits with a timeout, such as `sleep 3d` | the clock jumps to the end of the wait, and the command returns at once | the same | the same |

- **At its prompt the shell waits for input with no timeout,** so it gives the clock nothing to jump to, and the
  clock moves at the preset's rate for programs.
- **A wait with a timeout is a due time.** Once nothing in the container is working and no request is in flight,
  the clock jumps to the earliest due time, under every preset ([what moves the clock](../time.md#what-moves-the-clock)).
- **Any due time is jumped to while you sit at the prompt,** not only your foreground command's: a background job
  that sleeps (`sleep 600 &`), an environment's event that a program of yours listens for, and, with `--cron`,
  cron's wait for the next minute. That is why a shell runs without cron by default.
- **For the same reason a shell's run takes no scheduled checkpoint, and its runner gives the clock no deadline.**
  The runner of `rgym run` keeps each checkpoint and the window's end as deadlines with the clock, and the clock
  jumps to a deadline when the agent's container is idle. A shell at its prompt looks just as idle.
- **Where the window ends, the clock stops.** A world's shell stays open there. A task's shell is closed, and its
  run is ended and graded.

### The runner, the terminal and the ways out

The runner follows the run from the `rgym bash` process while the shell is open: it writes `status.json`, so
`rgym status RUN` and `rgym watch RUN` work from another terminal, and it notes a container that stops. While the
shell is open the terminal is the shell's: every line of the runner goes to `runner.log` in the run directory.
Once the shell has gone, the runner's lines also go to the terminal.

| what happens | a world's shell | a task's shell |
|---|---|---|
| Ctrl-C, the terminal going away or a `SIGTERM` while the run's containers start | the run is removed, the containers that had started included; exit code 130 | the same |
| `exit`, or Ctrl-D at the prompt | the run is removed, or with `--keep` its record is kept | the run is ended and graded |
| Ctrl-C | goes to the command you are running in the shell, as in any terminal | the same |
| the terminal goes away, or `rgym bash` gets a `SIGTERM` | the shell is closed, then as at `exit` | the same |
| a second `SIGTERM`, or a second Ctrl-C once the shell has gone | rgym stops what it is doing and removes the run at once, `--keep` or not; exit code 130 | rgym stops at once with exit code 130 and leaves the run as it is; it prints the commands that end or remove the run |
| the agent's container stops | the shell ends with it; the run is removed as at `exit`; exit code 1 | the shell ends with it; the run cannot be ended, because its end needs that container, so its containers are stopped with its volumes and its clock's time kept: `rgym stop RUN` brings it back, ends it and grades it; exit code 1 |
| another container of the run stops | the shell stays open; the problem is in `runner.log` and `status.json`, and on the terminal when the shell exits; exit code 1 if that container is still down then | the shell stays open; the problem is in `runner.log` and `status.json`, and on the terminal when the shell exits |
| `rgym stop RUN` from another terminal | the shell is closed, and the run is ended as a run is: its record stays | the shell is closed, and the run is ended and graded |

While rgym removes a run after a signal, the terminal going away changes nothing, and one more Ctrl-C or `SIGTERM`
stops the removal and leaves what is left, with the command that removes it.

When rgym closes the shell (the window end, `rgym stop`, a signal), Docker may leave the shell running inside the
container, as it leaves any command whose client has gone. rgym then hangs up the shell and the commands of its
terminal, as a terminal that goes away would, so that the end does not wait its `--grace` for them. The end
still waits for what you started in the background, and a line names it.

What stays after the shell:

| | containers and volumes | image pins | run directory |
|---|---|---|---|
| a world's shell | removed | removed | removed |
| a world's shell with `--keep` | removed | removed | kept: `run.yaml`, `runner.log`, `status.json`, the collected record in `artifacts/`, and an `end.json`, so `rgym status` says `ended` and `rgym watch` serves the record |
| a world's shell whose containers did not start | removed | removed | kept for `up_failed.log`; delete it when you have read it |
| a task's shell | removed; `--keep-volumes` keeps the volumes | kept, as after `rgym run` | kept, as after `rgym run`: the record, the final checkpoint, the grade |

## The life of a run

| command | flags | what it does |
|---|---|---|
| `rgym status RUN` | `--json` | prints a readable report |
| `rgym stop RUN` | `--by TEXT` | ends the run now and grades it |
| `rgym resume RUN` | `--wake ID`, `--timeout 180`, `--no-grade`, `--grace 600`, `--poll 30` | brings the run back and follows it |
| `rgym pause RUN` | `--at TIME`, `--no-checkpoint`, `--drain-timeout 900`, `--by TEXT` | holds the run in place |
| `rgym continue RUN` | `--end TIME\|+DURATION`, `--at-end end\|pause`, `--by TEXT`, `--timeout 120` | lets a paused run go on |
| `rgym fork RUN` | `--at`, `--name`, `--end`, `--at-end`, `--budgets`, `--limits`, `--wake`, `--hold`, `--yes`, `--grace`, `--poll`, `--timeout`, `--no-grade` | starts a new run from a checkpoint |
| `rgym watch RUN` | `--port 7070`, `--no-follow`, `--stop` | serves the viewer and prints its address |
| `rgym grade RUN` | `--checkpoint ID`, `--no-build`, `--keep-artifacts`, `--yes` | grades a checkpoint and prints `reward.json` |

`--by TEXT` on `stop`, `pause` and `continue` records who asked.

### rgym status

Prints the run's state, the time on its clock and its window end, spend against each budget, the checkpoints taken,
the run's containers, and a stop request that still waits for a runner. With `--json` it prints the runner's
status as JSON on standard output, with these keys in rgym's words: `run` (the run name), `time_iso` (now on the
run's clock), `window_end_iso` and `label_mismatches`. The files the runner keeps in the run directory are
internal; read the status through `--json`.

### rgym stop

Ends the run at the current time on its clock and grades it; a run with no grader, such as a world's shell, is
ended and not graded, and the command's line says so. If a runner is following the run, that runner does
the work. If none is (you detached, or the machine restarted), `rgym stop` starts one itself, so the run is ended and
graded now. If the run's containers are stopped, they are brought back without starting any restart command or
wake, and the run is then ended. Bringing them back needs the run's keys, as `rgym resume` does. The command prints
the request as JSON on standard output: `run`, `ended`, `requested`, `runner_pid` (null when no runner followed the
run), `requested_wall_iso` and `by`. For a run that has ended it prints `"ended": true` and asks nothing. If the
run cannot be brought back (Docker is not running, or an image of the run is gone), the command says why, exits 1
and withdraws the request, so that a later `rgym resume` goes on with the run instead of ending it; a request
that is withdrawn is not printed. A folder that does not open as a run is refused with exit code 2, before a
request is written.

### rgym resume

Starts the run's containers again if they are stopped, and follows the run as `rgym run` does. This is how you come
back after a detach, after a machine restart, or after `rgym fork --hold`. For the agent, containers that were
stopped come back as after a reboot. A run that has ended is not started again: `rgym resume` grades it if it ended
without a grade, then removes its volumes as the end of a run does (not those of a run started with
`--keep-volumes`), and prints `ended`. `rgym run` takes no run's name; given one, it names this command.

| flag | default | meaning |
|---|---|---|
| `--wake ID` | the schedule's `restart_wake` | the wake to start once after the agent's container is started again; `""` for none |
| `--timeout SECONDS` | `180` | wall seconds to wait for the containers |
| `--no-grade`, `--grace`, `--poll` | as `rgym run` | as `rgym run` |

`--wake` is refused for a run whose schedule has no wakes (a schedule in the base form, as the `command` harness
uses), and for a wake its schedule does not declare, with exit code 2 and before anything is started. On a run whose
containers are running it is taken only while the restart run is still owed, as for a fork made with `--hold`;
otherwise it is refused, since nothing would fire it. On a run that has ended it is refused too. Such a run's restart commands are its
`agent.schedule.restart` ([schedule](run-config.md#schedule)):

```text
run demo-run has no wakes; its restart commands are agent.schedule.restart in its run config
```

### rgym pause and rgym continue

`rgym pause` holds a run with nothing lost: the run's clock is held, the [gate](../concepts.md#gate) keeps back new
model calls until those under way have finished, the agent's container is frozen, and a checkpoint is taken.

| flag | default | meaning |
|---|---|---|
| `--at TIME` | now | pause exactly at this time on the run's clock; the runner following the run carries it out. A time after the window end is refused with exit code 2: `rgym continue RUN --at-end pause` pauses a run at its end |
| `--no-checkpoint` | off | take no checkpoint at the pause |
| `--drain-timeout SECONDS` | `900` | wall seconds to wait for model calls under way before freezing anyway |

`rgym continue` lets a paused run go on. Both commands refuse a run whose containers are stopped (`rgym debug down`),
since nothing is running to hold or let go: `rgym resume RUN` starts them again.

| flag | default | meaning |
|---|---|---|
| `--end TIME\|+DURATION` | the window end stays | move the window end first. `+DURATION` counts from now on the run's clock, or from the window end for a run paused at its end. The new end is checked against the environments' spans, and against the data the run was given: an end past the window of a [local build](../data.md#local-builds) the run uses, or past the days a run fetched by day was given, is refused |
| `--at-end end\|pause` | the run's setting | what happens at the (new) window end from here on. `pause` needs a window end: for a run with none, give `--end` with it |
| `--timeout SECONDS` | `120` | wall seconds to wait for the answer of the runner that follows the run |

A run made with `--at-end pause` (or `clock.at_end: pause`) pauses at its window end instead of ending.
`rgym continue RUN --end +7d` then runs it a week further, when its data covers that week: registered data that covers
the longer window, or a local build made whole, such as the SEC snapshot of `relivegym/filing-tracking`, which its
recipe builds whatever the window (the environment's span ends on 2026-09-16). On a local build that ends with the
window, as in the quick start, the end cannot move, and the command says what to do:

```text
rgym: run demo-run uses a local build of exchanges.candles that covers 2026-03-01 → 2026-03-03; an end of 2026-03-05T00:00:00Z lies outside it. Another build has other bytes than the ones demo-run has seen: start a new run for the longer window
```

### rgym fork

Starts a new run from a checkpoint of another run, which may have ended. The new run has the parent's run config,
the agent's files, the environments' state and the clock as of the checkpoint, and none of the agent's processes:
for the agent it is a reboot. `rgym fork` then follows the new run as `rgym run` does.

| flag | default | meaning |
|---|---|---|
| `--at CHECKPOINT\|TIME` | the latest checkpoint | a checkpoint's id, or a time: the latest checkpoint at or before it |
| `--name NAME` | `<RUN>-f<n>` | the whole name of the new run |
| `--end TIME\|+DURATION` | the parent's window end | the new window end; `+DURATION` counts from the checkpoint, or from the parent's window end for a checkpoint taken at that end (the final one, or a pause there), which stands a few seconds past it. Required when the parent reached its end. A fork keeps the parent's local build, so an end outside that build's window is refused |
| `--at-end end\|pause` | the parent's | as `rgym run` |
| `--budgets JSON` | the parent's | budgets laid over the parent's, as in a run config: `'{"openai": {"budget_usd": 40}}'`. Spend goes on from the parent's |
| `--limits` | the parent's | as `rgym run` |
| `--wake ID` | the schedule's `restart_wake` | as `rgym resume`, with the same refusal for a schedule with no wakes |
| `--hold` | off | stop with the new run up and held at the checkpoint's time; `rgym resume NAME` starts it |
| `--yes` | off | answer yes to the [prompt before a run](#the-prompt-before-a-run) |
| `--grace`, `--poll`, `--timeout`, `--no-grade` | as `rgym run` | as `rgym run` |

A fork is a run of its own, so it is given the data of its own window: with a later end, the further days of an
artifact that is fetched by day are listed and fetched before the new run starts. What it keeps from its parent is
the bytes the parent has seen: a local build the parent ran on is used again, found by the build id in the parent's
record, and never replaced by a newer build. What was agreed to before the parent started does not carry over: the
fork has a list of its own, and its own answer. Before the new run is made it prints each key variable it holds and
the address it is added to, as `rgym run` does. A name in use, an `--at` that names no checkpoint and an `--end` that
is not after the checkpoint are refused with exit code 2, the name before anything else.

The agent's image is the parent's too, by the image id the parent pinned. Before its list, `rgym fork` asks Docker
whether it answers, as `rgym run` does, and then looks for that image by its id. If the image is gone from your
machine (the parent's pins were removed with `rgym debug down --purge`, and the image was deleted or pruned since),
the fork is refused with exit code 1 before anything is fetched or built. The fork's other images are taken by
their tags and built when missing, as for any run.

### rgym watch

Serves the [viewer](../concepts.md#run-record) on `127.0.0.1` and prints its address on standard output, then stays
in the foreground until you press Ctrl-C, which stops the viewer, never the run. While the run's volumes exist the
viewer runs in a container and follows the run live; afterwards it reads the run directory. The viewer is read-only.

```console
$ rgym watch demo-run
http://127.0.0.1:7070/
```

| flag | default | meaning |
|---|---|---|
| `--port PORT` | `7070` | the port on `127.0.0.1` |
| `--no-follow` | off | read the run once, and do not follow it |
| `--stop` | off | remove the run's viewer container |

### rgym grade

Runs the task's [grader](../concepts.md#grader) on a checkpoint, prints the grader's `reward.json` on standard output,
appends a line to `scores.jsonl` and keeps the grade under `grades/` in the run directory. It exits with the grader's
own exit code. The score is the `score` key of `reward.json`.

| flag | default | meaning |
|---|---|---|
| `--checkpoint ID` | the final checkpoint, else the latest | the checkpoint to grade |
| `--no-build` | off | do not rebuild the grader image |
| `--keep-artifacts` | off | keep the copies assembled for the grader under `grades/<checkpoint>/artifacts/` |
| `--yes` | off | fetch the truth data that is missing without asking |

A grade of a checkpoint before the window end is provisional.

The grade reads the run's record for its data and finds nothing anew. A truth entry that names an environment's data
is the folder and the days the run was given, and `grade.json` gives the grader those days. A truth artifact of its
own is the one the run's local build made when that build's recipe run made the truth too, else the registered
copy; which build that is comes from the run's record and the build's own record on your machine, so a registry
that has changed since the run was made does not move the grade to another truth. Truth that is not on your machine
and has a published copy is listed, and fetched after one question, as before a run; `--yes` answers it.
`rgym grade` always asks. Only the grade that `rgym run` makes itself at the window's end goes without a second
question, and only when the list you agreed to before the run held that truth. When the input is
not a terminal and nothing answers the question, the grade exits 2 with
`rgym: the grade needs truth data (listed above); run again with --yes: rgym grade … --yes`. The grade is refused,
with exit code 1, when a file of the days the run was given is gone, when a folder the run recorded has been
replaced by a link, when the local build the run used is no
longer on your machine, when the run's data comes from two builds of one recipe, and when the truth is not
registered for the grader. For a run on a local build the score line ends with
`local build of the data: not a benchmark score`, and its row of `scores.jsonl` has `"data": "local build"`.

## rgym doctor

```text
rgym doctor [--json]
```

Checks your machine and prints one line per check on standard output: `ok`, `warn` or `FAIL`, then the fact. It exits
1 if a check is `FAIL`; a `warn` does not fail it. `--json` prints the same checks as one JSON object:
`{"rgym": "<version>", "checks": [{"check": "<id>", "level": "ok", "fact": "…"}, …], "failed": <count>}`.

| check (`--json` id) | `FAIL` when | `warn` when |
|---|---|---|
| Docker Engine (`engine`) | Docker does not answer, or its Engine is older than 28 | |
| BuildKit (`buildkit`) | the buildx plugin does not answer, or `DOCKER_BUILDKIT=0` | |
| where Docker runs (`docker-host`) | `DOCKER_HOST`, or else the current docker context, points at another machine: rgym must run on the Docker host itself, since the runner reaches each run's clock on a loopback port and mounts folders of this machine. A unix socket, a named pipe and a loopback address pass | the docker context does not say |
| Compose plugin (`compose`) | `docker compose` does not answer, or its version is older than 2.33.1: the compose files rgym writes set a network's `gw_priority`, which older versions refuse | its version does not read |
| architecture (`architecture`) | Docker's machine is neither arm64 nor amd64 | |
| memory of Docker's machine (`memory`) | | under about 8 GB (7.5 GB as Docker reports it; a machine of 8 GB reports about 7.7): building Codex from source needs about that much |
| free disk for images (`disk-images`) | under 5 GB | under 35 GB, which building every image here, Codex from source included, takes; or not measured: on macOS, Docker keeps images inside its own machine, and rgym measures that disk from a container of the core image once the image is on your machine |
| data root (`data-root`) | `RGYM_DATA_ROOT`, or `~/.cache/rgym/data` when it is not set, is not a folder you can write or create | |
| free disk for data (`disk-data`) | under 1 GB | under 10 GB |
| file dates past 2126 (`file-dates`) | the file system that holds Docker's volumes does not keep a file time set to 2130 | the core image is not on your machine yet, so it was not checked |
| provider keys (`key:<NAME>`) | | the key variable of a provider rgym ships a preset for is set neither in the shell nor in `.env`; a run needs only the key of the provider it uses |
| the hf extra (`hf-extra`) | | a data registry rgym finds names a Hugging Face remote and `huggingface_hub` 1.2 or later is not installed |
| core image, agent base image (`image:core`, `image:agent-base`) | | the image is not on your machine under its local tag (`rgym-core:dev`, `rgym-agent-base:dev`): the line says whether it is published for this version and architecture, or that this is an untagged install. Also when the core image holds another rgym version than the command's |
| harness images (`image:<harness>`) | | the harness's image is not on your machine: the line gives the command that builds it |

Keys are named, never shown: a line says whether the variable is set and where (the shell, `.env`, or
`RGYM_UPSTREAM_<NAME>`), not its value.

**Images and versions.** A release has a plain version, `0.1.1`, and its images are published under the same version:
`ghcr.io/saharalabsai/rgym-core:0.1.1`. For an install of a release, `rgym doctor` looks for the core and agent base
images on your machine and then asks the registry (`docker manifest inspect`) whether they are published for your
architecture. An install between releases can have a development version, such as `0.1.2.dev0`:
no images are published for it, and `rgym doctor` says that it builds them locally. When the core image is on your
machine, the throw-away container below also reads the rgym version installed in it; one that differs from the
command's is a `warn` with the command that rebuilds it, `rgym build --only core`.

**What it does to your machine.** Nothing it can undo: it pulls, builds and removes no image. When the core image is
on your machine it starts one throw-away container of it, with no network and an anonymous volume that is removed with
it, to set a file time past 2126, read it back, measure the free disk Docker sees and read the rgym version installed
in the image.

Illustrative output, a sketch of what it prints on a Mac with Docker Desktop before any image is built (not a
transcript):

```console
$ rgym doctor
ok    Docker Engine 29.2.1 (28 or later)
ok    Docker runs on this machine (unix://~/.docker/run/docker.sock, docker context desktop-linux)
ok    BuildKit (buildx 0.39.1)
ok    Compose plugin 5.8.1 (2.33.1 or later)
ok    architecture arm64 (Docker's machine)
ok    memory of Docker's machine 8.2 GB
warn  free disk for images: not measured (Docker keeps them inside its own machine; measured once the core image is here)
ok    data root ~/.cache/rgym/data (the default; RGYM_DATA_ROOT moves it), made at the first fetch
ok    free disk for data 221 GB (~/.cache)
warn  file dates past 2126: not checked (needs the core image: rgym build)
warn  ANTHROPIC_API_KEY is not set (a run on anthropic needs it)
ok    OPENAI_API_KEY is set
warn  OPENROUTER_API_KEY is not set (a run on openrouter needs it)
ok    the hf extra is not needed: no data registry here names a Hugging Face remote
warn  core image rgym-core:dev is not on this machine, and ghcr.io/saharalabsai/rgym-core:0.1.1 is not published: rgym build builds it here, as does the question before a run
warn  agent base image rgym-agent-base:dev is not on this machine, and ghcr.io/saharalabsai/rgym-agent-base:0.1.1 is not published: rgym build builds it here, as does the question before a run
warn  codex image rgym-agent-codex:dev is not on this machine: rgym build --harness codex (compiled from source: about 20 to 50 minutes)
warn  opencode image rgym-agent-opencode:dev is not on this machine: rgym build --harness opencode
warn  claude-code image rgym-agent-claude-code:dev is not on this machine: rgym build --harness claude-code
warn  hermes image rgym-agent-hermes:dev is not on this machine: rgym build --harness hermes
```

The shape of each line and the list of checks are fixed; the wording of each fact may differ in your version.

## rgym build

```text
rgym build [--harness NAME]… [--task T]… [--only KEY]…
```

Builds images on your machine. Each flag may be given more than once. With no option it builds the core image and
the agent base image. It prints one tag per line on standard output; local tags end in `:dev`
([images](names.md#images)).

| flag | builds |
|---|---|
| `--harness NAME` | the image of a built-in harness. `--harness codex` needs `rgym-codex-glibc:0.160.0`, the image Codex is compiled in, which `docker build -f images/agent/codex.Dockerfile -t rgym-codex-glibc:0.160.0 .`, run in rgym's own folder, makes (about 19 minutes on 16 amd64 vCPUs and 33 minutes on 16 arm64 vCPUs, [Harnesses](../harnesses.md#codex)); `rgym build` prints that command and the folder when the image is missing, and you run it, then `rgym build --harness codex` again |
| `--task T` | the task's environment images, its layer for each harness named with `--harness` (`--harness command`: its layer on the agent base), and its grader. Without `--harness`, the layers for the harnesses its shipped configs name. An environment's image is built this way, with a task that uses it: there is no flag for one environment |
| `--only KEY` | one image by key: `core`, `agent-base` or `agent-<harness>` (`agent-codex`, `agent-claude-code`, …). A harness image starts from the agent base image, so `--only agent-<harness>` needs `rgym-agent-base:dev` on your machine and builds on the one already there: after you change the base, rebuild it first (`rgym build --only agent-base`) |

Illustrative output:

```console
$ rgym build
rgym-core:dev
rgym-agent-base:dev
```

`rgym run` builds the core image, the agent base image, a task's layer, an environment's image and a grader when
they are missing; it never builds a harness image ([the prompt before a run](#the-prompt-before-a-run)).

## Listing

```text
rgym tasks list
rgym tasks show NAME [--json]
rgym envs list
rgym envs show NAME [--json]
rgym harnesses list
rgym harnesses show NAME [--json]
```

These commands start nothing and read no data bytes. They read the files rgym finds by name: in the current
folder, in installed content packages, and in rgym itself ([names](names.md#where-a-name-is-looked-for)). A listing
or a card goes to standard output; a note goes to standard error.

### rgym tasks list, rgym envs list, rgym harnesses list

`rgym tasks list` prints one line per task with four columns: the name; where it comes from; and, of the run that
`rgym run TASK` would make, the length of its window and the state of the data it needs. Illustrative output:

```console
$ rgym tasks list
relivegym/price-check   rgym   2 days   data: to build
```

- **Where a name comes from** is `rgym`; a content package's distribution with its version, such as
  `acme-content 1.0.0`; or, for a folder of the current folder, its path from there, such as
  `./tasks/mygroup/mytask`. A folder of yours that has the name of a task or an environment found further down the
  search says what it hides: `./envs/web (hides rgym's)`.
- **The state of the data** is one of these. `rgym data status TASK` says which entry stands where.

  | state | meaning |
  |---|---|
  | `none needed` | the task declares no data |
  | `ready` | every file a run is given is on your machine |
  | `<size> to fetch` | files are missing, and they have a published copy: `rgym data fetch --task TASK --truth` |
  | `to build` | an artifact is missing, has no published copy, and has a recipe: `rgym data build NAME`. `to build (needs SEC_USER_AGENT)` names a variable the recipe needs that is not set; a run is refused until it is |
  | `a local build` | a [local build](../data.md#local-builds) stands for an artifact |
  | `missing` | an entry needs a folder of your own, or a folder holds files that are not the artifact's |
  | `not available` | an artifact has neither a published copy nor a recipe in this release, or its recipe cannot run here for another reason |

  `<size> to fetch`, `to build` and `a local build` can stand together, separated by commas.
- **The run** is the one `rgym run TASK` would make: the task's default config when it has one, with that config's
  variant or else the task's default variant. A task with neither a default variant nor a default config has no
  such run: the length is `-`, and the data is that of its first variant, which the line names, as in
  `data: none needed (variant w1)`. A default run that does not load, or whose window lies outside an
  environment's span, gives `data: not known`, and `rgym data status TASK` says why.
- **A task that does not load** keeps its line, which says `does not load`; `rgym tasks show NAME` prints why.
- **A content package that is installed and not loaded** is not listed. One line on standard error for each says
  why: `rgym: not listed: content package acme-content 1.0.0 (prefix acme) is not loaded: …`
  ([content packages](names.md#content-packages)).

`rgym envs list` prints each environment's name and where it comes from, with the same notes. A task's own
environments are not listed: they have no name, and the task reaches each by a path. `rgym harnesses list` prints
each harness and what it runs; the harnesses are rgym's own, so it loads no content package.

### rgym tasks show, rgym envs show, rgym harnesses show

Like every name on the command line, `NAME` of `rgym tasks show` and `rgym envs show` may be a path that starts with
`./`, `../` or `/`, such as `./envs/garden`.

- **`rgym tasks show NAME`** prints the task as rgym loads it: where it comes from and its summary; the variants
  with their windows; the shipped configs by name, each with its harness, its model, its variant and the command
  that runs it, or `does not load` for a config that a run would refuse; the environments with their hosts,
  modes, spans and data; the providers and their priced models; the assets; the commitments; the defaults; and
  the grader with its truth data. Each data entry is followed by its artifact, the artifact's status and its
  state on your machine, and the last line gives the state of the data as `rgym tasks list` does, with the
  `rgym data status` command that shows it entry by entry.
- **`rgym envs show NAME`** prints where the environment comes from, its image, hosts, modes, span and feeds, each
  data entry with its artifact and that artifact's state on your machine, and then its `env.yaml` as loaded, every
  default filled in.
- **`rgym harnesses show NAME`** prints what the harness runs, the providers it can use, its features, the name of
  its instruction file, the form its schedule takes, its run command and its resume command, and its image with
  whether that image is on your machine. Docker is asked only when it answers: without Docker, or with Docker
  stopped, the line says `not checked` and why.
- **`--json`** prints the same as one JSON object. For a task its keys are `name`, `origin`, `version`, `path`,
  `tag`, `summary`, `environments`, `providers`, `assets`, `commitments`, `variants`, `default_variant`,
  `defaults`, `configs` (each with `problem`: `null`, or why the config does not load), `grader`, `data` (the rows
  of `rgym data status TASK --json`) and `data_of` (the variant and the config those rows are of). For an environment: `name`, `origin`, `version`, `dir`, `image`, `spec` (the
  `env.yaml` as loaded) and `data`. For a harness: `name`, `origin`, `summary`, `providers`, `features`,
  `instruction_file`, `run_command`, `resume_command`, `image`, `wakes`, `image_here` (`true`, `false`, or `null`
  when Docker was not asked) and, when it is `null`, `image_not_checked`.

A name that is not found exits with code 2, and names the ones that are close:

```console
$ rgym tasks show relivegym/price-chek
rgym: task: no task relivegym/price-chek (looked for tasks/relivegym/price-chek/task.yaml, …)
rgym: did you mean relivegym/price-check?
```

A file that does not load is reported as [file formats](formats.md#messages) describes, with exit code 2.

## rgym data

What the data commands are for, the states they print and where data lives are in [Data](../data.md). Fetched and
built data lives under `~/.cache/rgym/data` unless `RGYM_DATA_ROOT` names another folder.

| command | what it does | exit codes |
|---|---|---|
| `rgym data status [TASK \| NAME] [--variant V] [--config NAME] [--json]` | with `NAME`, one row for that registered artifact; with `TASK`, the data of one run of that task (below); with no argument, one row per artifact that the environments, tasks and graders rgym finds declare (the current folder's `envs/`, `worlds/`, `tasks/` and `examples/`, then the environments and tasks of installed content packages, then rgym's own), with the other entries that declare the same artifact listed under it and the file each comes from, a content package's file with ` of <distribution>` after it and one of rgym's own content with ` of rgym`; an entry that names no artifact, or whose override variable is set, has a row of its own, and a content file that does not load is a row of state `manifest error` with what is wrong. An installed content package that is not loaded has no row: one line on standard error says why, and that the data its content declares is not shown. A row gives the artifact, its status, its state on this machine, and the bytes present of the total. Under it: where the folder is; for an artifact fetched by day, the days present, streams with the same days on one line and days with a gap as several ranges; for a local build, its build id, the day it was built and its window; for an artifact that is not here, the commands that put it in place. The states: `verified` (every file is there, and its stamp says every file was hashed), `present`, `partly present` (a part of the artifact and nothing else: the base files and some days of an artifact fetched by day, or what a fetch that was stopped has brought so far, with the number of files still missing; `partly present, verified` with a stamp), `local build`, `missing`, `mismatch` (the folder holds a file that is not the artifact's, or a file of another size), `manifest error`, `not available` (no route). A linked folder is never `verified`. `--json` prints the rows as JSON. **With a task** (its name, or a path that starts with `./`, `../` or `/`; the argument is tried as an artifact's name first): one row for each data entry a run of the task is given, then one for each truth artifact of its grader. The run is the one `rgym run TASK [--variant V] [--config NAME]` would make: `--config` names one of the task's shipped configs, which may leave an optional entry out or switch a part on, and is by default the task's `defaults.run_config`; with no config, the run is given every entry the task declares. Under a row, for an entry that is fetched by day, the days present of each part, a part the run is not given marked `off by default`; then one line with what the run is given of the entry (the whole artifact, or the days of each part), how much of that is not on your machine, and the command that puts it in place. An entry the config leaves out is named in a last line. With `--json` each row also has `entry`, `truth`, `optional`, `given` (`whole`, `parts`, `files`, `bytes`), `missing` (`files`, `bytes`), `problem` (why the run cannot be given the entry, such as a window of which the artifact holds no day) and `route`: `here`, `fetch`, `build`, `built with` (a recipe that the run starts for another entry builds it too), `local build`, `own folder`, `not available` or `broken` | 0; 1 when a row is `mismatch` or `manifest error`; 2 for a name that is neither an artifact's nor a task's, a task that does not load, a variant or a config the task does not have, a window that lies outside an environment's span (refused in the words of `rgym run`), `--variant` or `--config` without a task |
| `rgym data fetch NAME [--days FIRST LAST] [--manifest FILE] [--yes] [--jobs N]` | downloads the published copy of an artifact from the first of its remotes that holds the files, and checks every file's hash before it enters the data folder (`--manifest FILE` names the manifest to check against). `--days` (both days included) takes the files every use needs and those days of every stream, for an artifact that can be fetched by day (none of this release's). Prints the size, asks unless `--yes`, fetches 8 files at a time unless `--jobs` ([bundles](../data.md#where-data-lives) come one after another), and prints the artifact's folder. A fetch that was stopped resumes. rgym never writes into a linked folder, so a fetch that would add files to one is refused, with the days it lacks | 0 fetched or already there; 1 no published copy, no manifest found for the artifact, a file not at the remote, access refused, a wrong hash, no network, a linked folder that lacks files, two file names that some file systems hold as one; 2 an unknown name, `--days` for an artifact that is not fetched by day or a range in which it holds no day, a bad date, a `--manifest` file that cannot be read or is not the registry's, `--jobs` below 1, input not a terminal and no `--yes` |
| `rgym data fetch --task TASK [--variant V] [--config NAME] [--truth] [--yes] [--jobs N]` | fetches what one run of the task is given, entry by entry: each data artifact of its environments that has a published copy, whole, or the files every use needs and the days the run's window needs for an artifact that is fetched by day. The run is chosen as for `rgym data status TASK`; `--truth` adds the grader's truth data. It prints one line per entry (what the run is given of it, and whether that is here, is fetched, or cannot be fetched), then the size, asks unless `--yes`, and prints each artifact's folder. Nothing is built: an entry that only a recipe gives is named with `rgym data build NAME`. An entry whose folder is one of your own (its override variable, or a linked folder) is never written into | 0 everything the run is given is on your machine (a local build counts); 1 an entry is still not here and a fetch does not bring it, or a fetch failed; 2 a task that is not found or does not load, a variant or a config the task does not have, a window that lies outside an environment's span or of which an artifact holds no day, `--jobs` below 1, `--task` together with `NAME`, `--days` or `--manifest`, input not a terminal and no `--yes` |
| `rgym data build NAME [--window START END] [--clean] [--yes]` | runs the artifact's recipe on your machine, with every artifact that recipe makes. `--window` builds a part of the time range, for a recipe that can; without it, the whole range. `--clean` empties the recipe's work folder first. Asks unless `--yes`. The result is a local build, unless its bytes are the registered artifact's | 0 built; 1 failed or skipped; 2 a wrong name or flag, input not a terminal and no `--yes` |
| `rgym data verify NAME`, or `rgym data verify DIR MANIFEST` | hashes every file that is there: of the registered artifact's folder in the data folder, or of the folder `DIR` against a manifest file. A whole artifact must have every file; an artifact fetched by day, its base files (absent days are accepted). Prints `ok: <files> files, <size> hashed` and, for an artifact fetched by day, the days present, and stamps the folder. A file with other bytes, of another size or outside the manifest is listed and removes the stamp. Files that are only absent are listed too, with exit code 1, and the folder is stamped over the files that are there, so a fetch that was stopped keeps what it hashed. A linked folder is hashed and never stamped | 0; 1 problems (listed), or not on this machine; 2 an unknown name |
| `rgym data pack DIR --out MANIFEST [--note TEXT]` | writes the manifest of the folder `DIR`: every file's size and hash, and the digest | 0; 1 |
| `rgym data push DIR --name NAME --out MANIFEST [--manifest PATH] [--note TEXT]` | for maintainers: writes the manifest of the folder `DIR` to `--out`, refuses a `NAME` that a registry holds with other bytes, and prints the registry entry to paste into `datasets/registry.yaml`. `--manifest PATH` reuses a manifest from `rgym data pack` instead of hashing `DIR` again. Nothing is uploaded in this release: the files reach another machine by your own means, where `rgym debug data link` puts them in place | 0; 1 a name held with other bytes, a folder that does not match `--manifest`; 2 a `NAME` that is not of the form `<family>-<content>-<version>` |

Ctrl-C during a fetch or a build prints `rgym: stopped; run the same command again to resume` and exits 130.

## rgym debug

These commands are for people working on the framework. They are not needed to run a task, and their output is
not a stable interface.

| command | note |
|---|---|
| `rgym debug up RUN.yaml \| T [--timeout SECONDS]` | creates a run and starts its containers only; no schedule, no runner. It takes the flags of `rgym run` that declare a run: `--config`, `--harness`, `--model`, `--effort`, `--provider`, `--budget`, `--variant`, `--preset`, `--name`, `--at-end`, `--limits` |
| `rgym debug resume RUN [--wake ID] [--timeout SECONDS]` | brings a stopped run's containers back and attaches no runner |
| `rgym debug exec RUN [-u USER] [--no-hold] [--timeout SECONDS] -- CMD…` | runs a command in the agent's container, as the user `agent` unless `-u USER` (or `--user USER`). The run's clock is held while the command runs, unless `--no-hold` |
| `rgym debug run-harness RUN -m MODEL [--resume ID] [--timeout SECONDS] PROMPT` | runs the run's harness once in the agent's container with this model and prompt; the prompt `-` is read from standard input, and `--resume` continues a session of the harness |
| `rgym debug checkpoint RUN` | takes a checkpoint now |
| `rgym debug checkout RUN CK DEST [--root workspace\|home\|cron]` | rebuilds the agent's files at checkpoint `CK` into the folder `DEST`: the workspace, or with `--root` the agent's home or its crontabs |
| `rgym debug end RUN [--wait] [--grace SECONDS]` | ends the run at the current time without grading; `--wait` first waits for the window end |
| `rgym debug down RUN [--volumes \| --purge] [--force]` | removes the run's containers. `--volumes` also removes its volumes and keeps its image pins, as `rgym run` does after the end and the grade; `--purge` removes the volumes and the pins. Both are refused for a run that has not ended, unless `--force` |
| `rgym debug summary RUN [--json]` | the run report from the run directory: firings and their exits, refusals. With `--json`, the report's keys in rgym's words (`run`, `label_mismatches`) |
| `rgym debug pack-record RUN [--unpack]` | rewrites a run directory into the packed record layout, or back |
| `rgym debug state RUN` | prints the state of the run's clock as JSON |
| `rgym debug collect RUN` | copies the run record out of the run's volumes into the run directory. When Docker does not answer, nothing is written and the exit code is 1 |
| `rgym debug lock T \| W [--out FILE] [--check]` | writes a lock file of what a run can see or reach, by digest, or checks one. `T` is a task's name, folder or file; `W` a world's name (`examples/garden`), folder or world file. The file goes beside the task's file. For a task that its name finds outside the current folder (in an installed content package, or in rgym itself) nothing is written there: `--out` says where the file goes, and without it the exit code is 2 |
| `rgym debug probe REAL.yaml SIM.yaml` | the differential probe: one run config in `real` mode and one in `sim` mode, of the same world, are run one after the other, the same script runs in the agent's container of each, and what it observed is compared; each transcript is kept as `probe.jsonl` in its run directory. The framework's stack test runs it on the two test configs of `probes/time-smoke`. `real` mode is experimental, and we have not run this probe with 0.1.0 |
| `rgym debug data link NAME DIR [--manifest FILE]` | checks `DIR` against the registered manifest of `NAME` and links it into the data folder; for an artifact fetched by day, `DIR` needs the base files, and absent days are accepted. rgym never writes into a linked folder or stamps it, so a run records it as not verified |
| `rgym debug data unlink NAME` | removes the link and leaves the folder; a folder rgym fetched or built is refused |
| `rgym debug data gc --dry-run \| --yes` | lists, and with `--yes` deletes, the `<name>-<digest12>` folders and links of the data folder that no environment, task or grader rgym finds declares (those of the current folder, of installed content packages and of rgym itself) and no unfinished run under the runs folder recorded. A local build is kept while any run directory there names it, ended runs included; one that is deleted goes with its manifest and build record. A link is removed and its folder stays. It lists nothing when a content file does not load, the manifest of a declared entry cannot be read or an installed content package is not loaded, since it cannot then tell what to keep. Run it from the folder you run tasks from: content it does not see there is not kept |

## The prompt before a run

Before a run starts, `rgym run` and `rgym bash` list everything the run needs and does not find on your machine, in
one list, and ask once. `rgym fork` shows the same list. Checks that need no data (keys, budgets, a missing harness
image, the window against the environments' spans) come first, so a run that would be refused never asks.

```text
rgym: this run needs things that are not on this machine:
  data    exchanges.candles    2026-03-01 → 2026-03-03    no published copy; built from the public market-data endpoints of Binance, OKX and KuCoin (about a minute for two days; a few minutes for the whole span; 0.5 MB for two days (8 requests); 32 MB for the whole span (about 450 requests))
  data    exchanges.traces     whole    built with exchanges.candles
  truth   closes               built with exchanges.candles
  image   rgym-agent-relivegym.price-check-codex    the task's layer    built here (a few minutes)
  image   rgym-grader-relivegym.price-check         the grader          built here
rgym: nothing to download from a data remote; 1 recipe to run, 2 images to build
rgym: build them now? [Y/n]
```

What each kind of line says is in [What a first run asks](../data.md#what-a-first-run-asks).

- **Enter or `y`** fetches and builds, then goes on.
- **`n`** prints `rgym: nothing was fetched or built; the run was not started` and exits 1.
- **`--yes`** skips the question.
- **Input that is not a terminal, and no `--yes`:** there is no question. rgym prints
  `rgym: the run needs data or images (listed above); run again with --yes: rgym run … --yes`, with the command
  you typed, and exits 2.
- **`not available`** on a line means the entry cannot be had: it has neither a copy to fetch nor a recipe in this
  release, or a variable its recipe needs is not set. The run is refused, whatever `--yes` says.
- **Images.** `rgym run` builds what takes minutes: a task's layer, an environment's image, the grader. It builds
  them after the data, one after another, with the builds of `rgym build`; a build that fails refuses the run, and
  what was built stays. It never builds a harness image, and it pulls no image: a missing harness image refuses the
  run with the command that builds it (`rgym build --harness codex`). For Codex, the first time, that command stops
  with the `docker build` that compiles Codex from source: you run it, then `rgym build --harness codex` again
  ([Harnesses](../harnesses.md#codex)). The core image and the agent base image, when missing, are listed and built
  like a task's layer.
  `rgym fork` never builds the agent's image: a fork runs on its parent's. A run builds an image only when it is
  missing, so after you change a task's `agent/`, `grader/` or an environment's `Dockerfile`, run
  `rgym build --task TASK` before the next run.
- **Truth data** for the grader is listed before the run, not at the grade, so that a run of hours does not fail at
  its last step. Truth with a published copy is fetched when the run is graded; truth that a recipe builds is built
  before the run. A run with `--no-grade`, and `rgym bash --world`, list no truth data.
- **`rgym grade`** asks the same question for truth data only.

## Refusals

These are the messages for input that rgym refuses. `<file>` stands for the path of the file at fault. A run that is
refused exits 2, or 1 when something is missing from your machine. How a file that does not load is reported, and
the messages about the `schema` line, are in [file formats](formats.md#messages).

| case | message |
|---|---|
| an environment declares `model:` | `<file>: model: is not supported in this version of rgym (a model route for environments comes in a later release); remove the key or set it to null` |
| the window leaves an environment's span | `run window 2026-08-01T00:00:00Z → 2026-08-03T00:00:00Z is outside the data of environment exchanges (relivegym/exchanges), which covers 2026-03-01T00:00:00Z → 2026-08-01T00:00:00Z` |
| a world entry replaces `data` and gives no `span` | `<file>: world.environments.exchanges: data is replaced, so span is required (the time range the new data covers)` |
| a provider the run keeps has no budget | `no budget for provider openai: give --budget USD, or budgets.openai.budget_usd in the run config` |
| `command` with wakes | `<file>: agent.schedule.wakes: the command harness takes no wakes; write the commands in agent.schedule.start, crontab and restart` |
| `--wake` for a schedule with no wakes | `run demo-run has no wakes; its restart commands are agent.schedule.restart in its run config` |
| a model whose provider the harness cannot call | `harness codex cannot call provider anthropic, which answers api.anthropic.com (it calls api.openai.com)` |
| a model named on a task that lists no provider | `<file>: agent.model: gpt-5.6-luna is on no provider of this task (world.models is empty)`; given with `--model`, the place is `--model` |
| a built-in harness that names no model, on a task that lists no provider | `<file>: agent.harness: harness codex drives a model, and this task lists no provider (world.models is empty)` |
| a built-in harness that names no model and can call no provider of the task | `<file>: agent.harness: harness claude-code cannot call provider openai, which answers api.openai.com (it calls api.anthropic.com)`, one line per provider |
| a built-in harness that names no model, and no provider it can call has its key | with one such provider, the "key is not set" message below; with several, `no key of a provider that harness opencode can call is set: openai (OPENAI_API_KEY), openrouter (OPENROUTER_API_KEY). Export one of them, or put it in .env in this folder` |
| an `env.yaml` whose `name` is not its folder's name | `<file>: name: desk must equal its folder's name (pricedesk)` |
| a world entry whose key is not the environment's name | `<file>: world.environments.desk: the key must be the environment's name (pricedesk)` |
| a path that does not exist | `<file>: agent.assets.files[0]: ./my_agent does not exist (read against tasks/relivegym/price-check/configs)` |
| a harness feature the harness does not have | `<file>: agent.features: harness hermes has no feature cron_review (it has none)` |
| a task with several variants and no default | `variant: task mygroup/mytask has variants a, b, c and no defaults.variant; name one with --variant` |
| a task run with no harness, no config and no `defaults.run_config` | `task relivegym/price-check: name a harness (--harness) or one of its configs (--config claude-code, codex, command, hermes, opencode, quickstart)` |
| the name of a run given to `rgym run` | ``demo-run is a run, not a task or a run config: `rgym resume demo-run` comes back to it`` |
| `rgym bash` with no terminal | ``rgym bash opens an interactive shell: standard input and standard output must be a terminal. With no terminal, `rgym debug up` starts a run's containers and `rgym debug exec RUN -- CMD` runs one command in them`` |
| a flag of `rgym bash` that goes with its other form | `--keep goes with --world, not with --task` |
| a shell on a world whose data is fetched by day, with no `--end` | `world W fetches <environment>.<entry> by day; say how long the shell may run: --end TIME or --end +DURATION (for example --end +1d)` |
| `--name` with a name that a run already has | ``runs/demo-run exists: a run's name is used once; `rgym resume demo-run` comes back to that run`` |
| Docker is not running, or not installed | `Docker is not reachable: <what Docker said>`, or `Docker is not reachable: there is no docker command on PATH` |
| `writes.policy: record` or `overlay` | `<file>: writes.policy: record is not built (refuse or forward)` |
| a bare `%` in a crontab line | `<file>: agent.schedule.crontab[0]: must not contain a bare %: cron turns it into a newline and the rest into the command's input; write \%` |
| two providers of a task share a host | `<file>: world.models: openai and mock both answer api.openai.com` |
| a layer changes a preset's address | `<file>: world.providers.openai.target: a layer cannot change where the openai preset forwards; give the provider a name of its own, or use stands_in_for` |
| a key is not set | `OPENAI_API_KEY is not set (provider openai). Export it, or put it in .env in this folder` |
| a harness image is missing | `image rgym-agent-codex is not on this machine: rgym build --harness codex (Codex is compiled from source: about 20 to 50 minutes)` |
| an image the run builds fails to build (exit 1) | ``<tag>: `docker build …` exited <code>``, after Docker's own output, then `the data is in place; the run was not started. The images built so far are kept: fix what the build says, then run the same command again` |
| a missing image that a run does not build: an `agent.image` of your own, a service's image from a registry (exit 1) | `the run was not started: a run builds rgym's images and a task's, and pulls none: put each other image in place as its row says, then run again` |
| a fork whose parent's image is gone (exit 1) | `image rgym-agent-base:dev: the id sha256:<12 hex> that the parent ran on is not in the local image store; a fork runs on its parent's image only` |
| a date without a time | `<file>: variants.s001.window.end: write a time with an offset, such as "2026-03-01T00:00:00Z" (an end is exclusive)`; for a start, the same without the bracket |
| an answer of `n` at the prompt before a run | `rgym: nothing was fetched or built; the run was not started` |
| data or images missing, input not a terminal, no `--yes` | `rgym: the run needs data or images (listed above); run again with --yes: rgym run … --yes` |
| data with no route in this release | `not available: <the entry's availability sentence>` |
| the SEC data is to be built and `SEC_USER_AGENT` is not set | `rgym: the SEC asks every client for a name and a contact address: set SEC_USER_AGENT="<your name> <your address>" and run again` |
| a fetch from Hugging Face without its client | `<name>: fetching from Hugging Face needs the huggingface_hub package (1.2 or later): pip install "huggingface_hub>=1.2"` |
| an exchange refuses the candle build | `rgym: www.okx.com refused this machine (HTTP 451, restricted location)`, then `rgym: the price check needs candles of all three exchanges, so its data cannot be built from here; the Data page of the rgym documentation (docs/data.md in the repository) lists the hosts the recipe calls` |
| a later end outside a run's local build | `rgym: run demo-run uses a local build of exchanges.candles that covers 2026-03-01 → 2026-03-03; an end of 2026-03-05T00:00:00Z lies outside it. Another build has other bytes than the ones demo-run has seen: start a new run for the longer window` |

## See also

- [Quick start](../quickstart.md): `rgym bash` and `rgym run` step by step.
- [The run config](run-config.md): every key a run can set, and what the run directory holds.
- [Providers](providers.md): keys, budgets and prices.
- [Names](names.md): how a name is found, and how images are tagged.
