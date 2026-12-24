# Quick start

This page takes you through two examples: a shell in a small world, which needs no key and no data, and a graded run
of one task with Codex and a model. Read the [front page](../README.md) first for what rgym is. The words used here,
such as [run](concepts.md#run), [environment](concepts.md#environment) and [gate](concepts.md#gate), are defined in
[Concepts](concepts.md).

We ran example 1 as shown on 2026-12-06, with a development version of rgym just before the release, on two Linux
machines: Ubuntu 24.04 with Docker Engine 29.10, on an AWS m7i.4xlarge (amd64) and an m7g.4xlarge (arm64), each with
16 vCPUs and 64 GB. The timings and sizes on this page come from those machines unless a figure says otherwise. The
output of example 2 is illustrative: it follows the 0.1.0 command line, and we have not run that example with a
model in this version: <TO FILL: confirmation that example 2 was run, with its wall time>. Times, sizes and
spend depend on your machine and your run.

## Requirements

| what | needed for | note |
|---|---|---|
| Docker Engine 28 or later, with BuildKit and the Compose plugin 2.33.1 or later | both examples | rgym's internal networks use a gateway mode added in Engine 28, and the compose files it writes use a network setting Compose accepts from 2.33.1. Docker Desktop on macOS includes BuildKit and Compose |
| Python 3.12 or later, with `pip` | installing rgym | |
| git | installing rgym | `pip` fetches rgym from its git repository |
| Linux on arm64 or amd64, or macOS with Docker Desktop | both examples | Windows through WSL2 is untested. Platforms 0.1.0 was run on: Ubuntu 24.04 on amd64 and arm64, with Docker Engine 29.10 and Compose 5.8 (the two machines above). <TO FILL: macOS on Apple silicon with Docker Desktop> |
| an API key of a model provider | example 2 only | `OPENAI_API_KEY` for the run shown here |
| network access to three exchanges' public market-data endpoints | example 2 only | its data is built on your machine; [Data](data.md#what-each-recipe-calls) lists the hosts |
| free disk and memory | both examples | images, as Docker reports them on the two machines above: example 1's two images 1.1 GB on amd64 (core 418 MB, agent base 658 MB) and 1.1 GB on arm64 (444 MB, 683 MB); the Codex image of example 2 is built on the agent base and adds 0.57 GB on amd64 and 0.51 GB on arm64 (Docker reports it as 1.23 GB and 1.19 GB, the agent base included), compiled in a build image of 0.70 GB and 0.66 GB. Memory: the Codex compile peaked at 20.4 GB (amd64) and 21.6 GB (arm64) at six parallel jobs, and goes on with one job where six do not fit ([Harnesses](harnesses.md#codex)). <TO FILL: measured memory needs of a run, and the disk a Codex compile's build cache takes> |

Run the `rgym` command on the Docker host itself, not on a machine that talks to a remote Docker Engine. The runner
reaches each run's clock on a loopback port and hands folders of your machine to the containers as mounts.

## Install

```console
$ pip install "rgym[hf] @ git+https://github.com/SaharaLabsAI/ReLiveGym"
```

rgym is not published on PyPI. Install it from the git URL above, preferably into a virtual environment. The `hf`
extra adds the Hugging Face client, with which a run fetches the tasks' published data
([Data](data.md#where-data-lives)).

A release is a git tag. rgym 0.1.0 pulls no image: it builds every image it uses on your machine. A run builds the
core image, the agent base image and a task's images after its question, and `rgym build --harness NAME` builds a
harness's image. Images published under a release's version live at `ghcr.io/saharalabsai`; `rgym doctor` says
whether they exist for your version, and nothing in 0.1.0 uses them. [Names](reference/names.md#images) lists the
image tags.

## Check your machine

```console
$ rgym doctor
```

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
ok    huggingface_hub 2.7.0 (the hf extra), for the 9 registry entries with a Hugging Face remote; HF_TOKEN is not set (public data needs none)
warn  core image rgym-core:dev is not on this machine, and ghcr.io/saharalabsai/rgym-core:0.1.0 is not published: rgym build builds it here, as does the question before a run
warn  agent base image rgym-agent-base:dev is not on this machine, and ghcr.io/saharalabsai/rgym-agent-base:0.1.0 is not published: rgym build builds it here, as does the question before a run
warn  codex image rgym-agent-codex:dev is not on this machine: rgym build --harness codex (compiled from source: about 20 to 50 minutes)
warn  opencode image rgym-agent-opencode:dev is not on this machine: rgym build --harness opencode
warn  claude-code image rgym-agent-claude-code:dev is not on this machine: rgym build --harness claude-code
warn  hermes image rgym-agent-hermes:dev is not on this machine: rgym build --harness hermes
```

Each line is one check, `ok`, `warn` or `FAIL`, then the fact. The list of checks is fixed; the wording of each fact
may differ from what is shown here. `rgym doctor` exits with 1 if a check fails; a `warn` does not fail it. `--json`
prints the same checks as JSON. Keys are named, never shown. [The command line](reference/cli.md#rgym-doctor) gives
the limits each check uses.

| check | why it matters |
|---|---|
| Docker Engine, BuildKit, Compose plugin | rgym builds images with BuildKit and starts each run's containers with Compose |
| where Docker runs | the `rgym` command must run on the Docker host itself: a `DOCKER_HOST` or docker context that points at another machine fails this check |
| architecture | Docker's machine must be arm64 or amd64, the two architectures rgym's images build for; 0.1.0 was run on both. Published images, which 0.1.0 does not use, are for: <TO FILL: the architectures images are published for> |
| free disk | images and data are stored on this machine |
| memory of Docker's machine | on macOS, Docker runs in a virtual machine with its own memory; building a harness from source needs enough of it |
| file dates past 2126 | the time library, which makes every process of the agent's container read the run's clock, writes file times about a hundred years ahead. The file system that holds Docker's volumes must store such dates. The check needs the core image, so it is a `warn` until that image is on your machine |
| data root | where fetched and built data goes: `RGYM_DATA_ROOT`, or `~/.cache/rgym/data`. It must be a folder you can write, or one rgym can create |
| free disk for data | a task's data can take several GB |
| provider keys | which of the three providers' keys are set. A run needs only the key of the provider it uses |
| the hf extra | asked only when a data registry rgym finds names a Hugging Face remote: fetching from there needs `huggingface_hub` |
| core image, agent base image | whether they are on your machine, else whether images are published for the version you installed and your architecture. Either way, rgym builds a missing one on your machine: 0.1.0 pulls no image. For the core image, also whether the rgym inside it is the version you installed |
| harness images | whether each harness's image is on your machine, else the command that builds it |

## Example 1: a shell in a world

`examples/garden` is a name: rgym finds the example in its own install, so you need no checkout. It is a world of two
environments: `garden`, one garden bed at `https://garden.example`, and the default environment `web`, which refuses
every other host. The garden is a toy with made-up rules and no data: the soil stays moist for two days after a
watering, and the plant grows 2.0 cm for each day the soil is moist. [Writing an environment](writing-an-environment.md)
builds it from scratch.

The first time you run this, rgym lists the images it needs, the core image and the agent base image, and asks once
before it builds them on your machine. Press Enter or answer `y`. `--yes` skips the question. It builds the two one
after another and prints `rgym: building <tag>` before each. From Docker's build cache the two builds took about
1 s on the machines named at the top of this page; a first build with an empty cache takes longer: <TO FILL: a
cold first build of the core and agent base images>. The output below starts after the builds.

The session as we ran it; the run's name and the seconds differ from run to run:

```console
$ rgym bash --world examples/garden
rgym: starting the run's containers (up to 180 s)
rgym: core image ready · environment garden ready · clock 2026-03-01T09:00:00Z (sim, skip-idle)
rgym: run garden-20261205-1412 · runner log runs/garden-20261205-1412/runner.log · `exit` closes the shell and removes the run
agent@devbox:/workspace$ date -u
Sun Mar  1 09:00:04 UTC 2026
agent@devbox:/workspace$ curl -s https://garden.example/beds/1
{"t":"2026-03-01T09:00:09Z","planted":null}
agent@devbox:/workspace$ curl -s -X POST https://garden.example/beds/1/plant -d seed=bean
{"t":"2026-03-01T09:00:15Z","planted":"bean","height_cm":0.0,"soil":"moist"}
agent@devbox:/workspace$ sleep 3d; date -u; curl -s https://garden.example/beds/1
Wed Mar  4 09:00:21 UTC 2026
{"t":"2026-03-04T09:00:21Z","planted":"bean","height_cm":4.0,"soil":"dry"}
agent@devbox:/workspace$ curl -s -X POST https://garden.example/beds/1/water
{"t":"2026-03-04T09:00:30Z","planted":"bean","height_cm":4.0,"soil":"moist"}
agent@devbox:/workspace$ node -e 'new WebSocket("wss://garden.example/notices").onmessage = (m) => { console.log(m.data); process.exit() }'
{"t":"2026-03-06T09:00:30Z","bed":1,"notice":"needs water"}
agent@devbox:/workspace$ exit
exit
rgym: the shell has exited: the run's containers and volumes and its directory runs/garden-20261205-1412, runner.log included, are removed (--keep keeps the record)
```

What each step shows:

1. **The first three lines.** `rgym bash --world` starts a run with the world's environments, no harness, no
   schedule and no grade, in mode `sim` with the clock preset `skip-idle`. The first line comes while the run's
   containers start, which took about 9 s on our machines with the images in place; a Ctrl-C there removes the
   run. The second says that the core image and the garden are ready, and that the clock starts at
   2026-03-01T09:00:00Z, the earliest time the garden serves. The third gives the run's name, which ends in the date and time you started it, and the file
   that rgym's runner writes its own lines to while the terminal is the shell's.
   [Time](time.md#what-moves-the-clock) explains how the clock moves.
2. **`date -u`.** You are the agent user in `/workspace` of the agent's container. Every process there reads the
   run's clock through the time library, so `date` prints the time on the run's clock, not your machine's.
3. **Reading the bed.** `garden.example` is not on the internet. The gate, the network boundary of the agent's
   container, answers the name and passes the request to the `garden` environment, which answers with the bed's state
   at the run's current time. `t` is the time of the request. HTTPS works because the agent's container trusts the
   run's own certificate authority.
4. **Planting.** A `POST` changes the bed. The garden keeps the action with its time.
5. **`sleep 3d`.** `sleep` waits on the run's clock. Nothing else in the container is working, so the clock jumps to
   the moment the sleep ends: `sleep` returns without the wait (in about 0.03 s of wall time), `date` has moved three
   days, and the bean has grown 4.0 cm while the soil dried out. The garden computed that state for the time of the
   request from the actions it kept; nothing ran while the clock jumped.
6. **Watering.** Between commands the seconds advance as you type: a shell at its prompt waits without a timeout, so
   the clock has nothing to jump to and runs at wall speed. rgym never holds the clock for the shell.
   [Time](time.md#limits-you-will-meet) explains this, and
   [the command line reference](reference/cli.md#how-the-clock-treats-the-shell) gives each preset.
7. **Listening on a feed.** `wss://garden.example/notices` is a feed: a WebSocket endpoint of the environment that an
   agent can listen on. The `node` line opens it and prints the first message. Nothing is typed for two days of the
   run's clock, yet the notice arrives about 0.2 s later in wall time, because the clock jumps to the environment's
   next event: the moment the soil turns dry, two days after the watering. Node 22 in the agent base image has a WebSocket client
   built in; nothing is installed.
8. **`exit`.** bash prints its own `exit` line. Then rgym removes the run's containers, its volumes and its run
   directory, which took about 1.6 s, and says so. Ctrl-D at the
   prompt does the same; Ctrl-C goes to the command you are running, as in any terminal. Start the shell with
   `--keep` to keep the record and look at it with `rgym watch`.

Flags of `rgym bash --world` worth knowing:

| flag | default | meaning |
|---|---|---|
| `--at TIME` | the latest `span.start` of the world's environments; with none, the current minute | where the clock starts, written like `2026-03-02T12:00:00Z` |
| `--end TIME\|+DURATION` | the earliest `span.end` of the world's environments; with none, no end | where the clock stops. A world whose data is built on your machine is built up to this end |
| `--preset PRESET` | `skip-idle` | the clock preset: `skip-idle`, `instant-model-call` or `frozen` ([Time](time.md#presets)) |
| `--name NAME` | `garden-<YYYYMMDD>-<HHMM>` | the run's whole name, for `rgym status NAME` and `rgym watch NAME` from another terminal |
| `--keep` | off | keep the run directory at exit, for `rgym watch` |
| `--yes` | off | answer yes to the question about missing images and data |

The other flags are in [the command line reference](reference/cli.md#rgym-bash).

## Example 2: a graded run

The task `relivegym/price-check` asks the agent to report the BTC and ETH spot price every hour at a price desk,
`pricedesk.example`. It reads 5-minute candles from three exchanges, which answer from a recording and now and then
fail as public APIs do. The variant `quickstart` has the window 2026-03-01T00:00:00Z to 2026-03-03T00:00:00Z: two
days, end exclusive. The [task card](../tasks/relivegym/price-check/README.md) describes the task and its score.

Nothing is downloaded for this run. On first use rgym builds two days of candles from the public market-data endpoints
of Binance, OKX and KuCoin, together with the exchanges' incident traces and the grader's truth, on your machine. Data
built on your machine is a [local build](data.md#local-builds): the run's record marks it, and its score is not a score
on the benchmark's own data.

### Build the Codex image

```console
$ rgym build --harness codex
```

Codex's published binaries are static, and the time library reaches only programs linked against glibc, so rgym
compiles Codex from source in an image of its own, `rgym-codex-glibc:0.160.0`. `rgym build` does not run that
compile itself: the first time, the command above builds the core and agent base images and then stops with a line
that gives the compile's command, `docker build -f images/agent/codex.Dockerfile -t rgym-codex-glibc:0.160.0 .`,
and the folder to run it in (rgym's own files). Run it there, which took about 19 minutes (amd64) and 33 minutes
(arm64) on the machines named at the top of this page, then run `rgym build --harness codex` again. A run never
builds a harness image: without this one, `rgym run` is refused with the command above
([Harnesses](harnesses.md#codex)).

### Set the key

```console
$ export OPENAI_API_KEY=<your key>
```

Or write the line `OPENAI_API_KEY=<your key>` into a file named `.env` in the folder you run rgym from. rgym reads the
shell first, then `.env`. The key goes into the gate's container only; the agent's container never holds it.
[Providers](reference/providers.md#keys) gives the full order of lookup.

### Check the run without starting it

```console
$ rgym run relivegym/price-check --harness codex --model gpt-5.6-luna --name demo-run --dry-run
```

`--dry-run` prints the effective run config (every layer applied, every default written) and the resolved schedule
(what the run starts in the agent's container), then exits. It needs no Docker and no data, and a missing key is only a
warning.

Illustrative output (an excerpt; the layout of this output is not fixed):

```text
variant: quickstart
mode: sim
window: {start: "2026-03-01T00:00:00Z", end: "2026-03-03T00:00:00Z"}
clock:
  preset: instant-model-call
  coalesce_short_ms: 5000
budgets: {openai: {budget_usd: 3, budget_usd_per_day: 3}}
start:
  cd /workspace && flock -n /home/agent/.codex-cron.lock timeout -s INT -k 120 172800 codex exec --json ... -p start "Scheduled run at $(date -u +%Y-%m-%dT%H:%MZ). $(cat /home/agent/wakes/start.md)" ...
crontab: none
```

### Run it

`rgym run` stays in the foreground until the window end and writes the run to `./runs/demo-run/` in the current
folder. One run of the task's `quickstart` config, the same run with the effort `medium` stated, took 27.5
minutes of wall time before this release, with a development version
([the task card](../tasks/relivegym/price-check/README.md#what-a-run-cost-us)). Press Ctrl-C once to detach.

Illustrative output:

```console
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

Lines that start with `rgym: ` go to standard error. The lines the build prints are left out here.

**The list and the question.** Before anything starts, rgym lists what the run needs and does not find on your
machine: two days of candles for the `exchanges` environment, built on your machine from the three exchanges' public
endpoints; the incident traces and the grader's truth, built by the same recipe run; and two images built here, the
task's layer of the agent image and the grader's image. Truth data is listed before the run, so that a run of hours
does not fail at its last step. rgym never builds a harness image inside `rgym run`: if the Codex image is not on
your machine, the run is refused before the list, with the command that builds it (see
[Build the Codex image](#build-the-codex-image)). Checks that need no data, such as a missing key, a missing budget
or a window outside the data's time range, come before the list, so a run that would be refused never asks.

- Press Enter or answer `y`: rgym builds the data, then the images one after another, then starts the run. A build
  that fails stops there: the run is not started, and what was built stays for the next try.
- Answer `n`: rgym prints `rgym: nothing was fetched or built; the run was not started` and exits with 1.
- `--yes` skips the question.
- When input is not a terminal and `--yes` is not given, rgym asks nothing and exits with 2 (message below).
- A line that says `not available` refuses the run, whatever `--yes` says.

**The lines after the question.** Once the data and the images are built, a line says that the candles are a local
build, with their digest and the day they were built. Then rgym lists each key the gate adds to the requests it
forwards, with the one address it sends that key to. The `harness codex ready` line appears once the containers are
up: the harness, the run name, the window, the mode and the preset, and the budget of each provider the run uses.

**The progress lines** come every 30 seconds when something changed (`--poll` sets the interval): the wall time on
your machine, the time on the run's clock, spend per provider against its budget, and the checkpoints taken.

**The closing lines** give the score, the spend and the wall time of the whole run, then the command that opens the
viewer. Because the candles are a local build, the closing line adds `local build of the data: not a benchmark score`:
your candles were fetched from the exchanges today and may differ from the benchmark's own, so the score is not
comparable with a score on the published data. [Data](data.md#local-builds) explains local builds.

**`--name demo-run`** gives the whole run name, so the follow-up commands can be typed as shown. Without it the run is
named `<stem>-<YYYYMMDD>-<HHMM>` in UTC, where the stem is the task's name without its group, `price-check`.

### What the agent does meanwhile

At the window's start rgym starts Codex once in `/workspace`. The task's instruction is at `/workspace/AGENTS.md`,
and Codex receives the task's wake message after the line `Scheduled run at <time>.`. The agent's crontab is empty.
From then on the agent arranges its own hourly duty, with crontab lines, waits inside its run, or a program it leaves
running, as its instruction explains. Its reports go to the desk, which keeps them in a ledger the agent cannot edit.

The clock preset `instant-model-call` comes from the task's defaults: a model call takes almost no time on the run's
clock, programs and tools take their real duration, and idle time is skipped. A checkpoint is taken every day at 00:00
UTC and at the window's end. At the end the final checkpoint is graded: the grader container, with no network, reads
the desk's ledger and the truth data and writes `reward.json`. [Time](time.md#presets) explains the presets.

### Detach, come back, stop

Press Ctrl-C once to detach: the run goes on, and rgym prints how to come back and how to end it.

```console
$ rgym resume demo-run
$ rgym stop demo-run
```

`rgym resume` attaches rgym to the run again, and starts its containers first if they were stopped. `rgym stop` ends
the run now and grades it. Pressing Ctrl-C twice stops `rgym run` at once with exit code 130, without waiting for the
step in progress; the run's containers keep running, as after a detach, and `rgym resume` attaches to the run again.

### The same run from the shipped config

The task ships a run config for this example, `configs/quickstart.yaml`:

```yaml
schema: rgym/run/v1
variant: quickstart                       # two days; the task's default variant
clock: {preset: instant-model-call, coalesce_short_ms: 5000}
agent:
  harness: codex
  model: gpt-5.6-luna
  effort: medium
budgets: {openai: {budget_usd: 3, budget_usd_per_day: 3}}
```

```console
$ rgym run relivegym/price-check --config quickstart --name demo-run-2
```

This run differs from the one above in one thing: the config states the effort `medium`, while without `--effort` the
harness uses its own default. A run name is used once, hence `demo-run-2`; or remove `runs/demo-run` first. It finds
the local build of the first run on your machine and builds nothing again. [The run config](reference/run-config.md)
lists every key.

## The run's record

`runs/demo-run/` stays after the run. At the end rgym removes the run's Docker volumes; the run directory stays.
`--keep-volumes` on `rgym run` keeps the volumes too. [Deleting a run](reference/run-config.md#deleting-a-run) says
how to remove a run when you are done with it.

| in `runs/demo-run/` | what it holds |
|---|---|
| `run.yaml` | the effective run config: every layer applied, every default written, each provider written whole. It is a valid run config, so `rgym run runs/demo-run/run.yaml` starts a new run like this one |
| `schedule.json` | the resolved schedule: the crontab as installed (none here), the start commands (one: Codex at the window's start) and the restart commands |
| `scores.jsonl` | one line per grade: the checkpoint, its time, `score`, whether it is provisional, the grader's image (its tag and its id), and the grader's other top-level fields; on a local build, `"data": "local build"` |
| `grades/` | one folder per graded checkpoint, with the grader's log and its `reward.json` |
| `checkpoints/` | the saved points of the run, one per day at 00:00 UTC and one at the end |

The other files are the runner's own state. [The run config reference](reference/run-config.md#the-run-directory)
describes the whole folder.

`rgym status demo-run` prints a readable report: the run's state, the time on its clock and its window end, spend
against each budget, the checkpoints and the containers. `--json` prints the same state as JSON.

`rgym grade demo-run` runs the grader on the final checkpoint again (`--checkpoint ID` picks another), prints the
grader's `reward.json`, and adds a line to `scores.jsonl`. It grades on the local build the run recorded.

Every command reads runs from `./runs` in the current folder. Run the commands from the folder where you started the
run, or give `--runs-dir DIR`.

## Watch a run

```console
$ rgym watch demo-run
http://127.0.0.1:7070/
```

Open the address in a browser. The viewer works while the run is live, reading the run's volumes, and after its end,
reading the run directory. It shows the agent's requests and the answers, the processes in the agent's container, the
files, the spend, and for a built-in harness the harness's sessions. `rgym watch` serves the page in the foreground
until you press Ctrl-C, which stops the viewer, never the run. `--port` sets another port (default 7070), and `--stop`
removes a viewer that was left running.

## What it costs

- **Money.** The budget caps model spend at $3 in total and $3 per UTC day of the run's clock for the `openai`
  provider. These are the task's defaults, which the `quickstart` variant keeps. The gate meters each model call at the
  prices in rgym's price table and enforces both caps; `--budget USD` sets both.
  [Providers](reference/providers.md#budgets) explains budgets.
- **Time.** Measured on the two machines named at the top of this page, with a development version just before the
  release. Example 1: about 9 s to the prompt with the images in place (about 1 s more when the two images are built
  from Docker's build cache), `sleep 3d` back in about 0.03 s, about 11 s for the whole session typed by a script,
  about 1.6 s to clean up at `exit`. Example 2 was not timed with this version; one run of the `quickstart` config before
  the release took 27.5 minutes. The same window under the `command` template, with a program that only prints a
  line (it checks the schedule and the grade, not an agent) and the data and images in place, took 48 s (amd64)
  and 50 s (arm64). The task's layers for the five harnesses and its grader built in seconds on top of images
  already built.
- **Downloads and disk.** The images, as Docker reports them: the core image 418 MB (amd64) or 444 MB (arm64), the
  agent base image 658 MB or 683 MB, the Codex image 1.23 GB or 1.19 GB (the agent base included, so 0.57 GB or
  0.51 GB more on disk), and the image Codex is compiled in 0.70 GB or 0.66 GB. The data build downloads about
  0.5 MB from the three exchanges in 8 requests, which took 3.8 s once (2026-12-05, on one machine of ours; rgym's
  own estimate before a build says about a minute), and writes the incident traces (17.7 MB) with no network;
  <TO FILL: disk used by the quick-start data build>. Compiling Codex, the `docker build` that
  `rgym build --harness codex` prints for you to run ([Build the Codex image](#build-the-codex-image)), took about
  19 minutes (amd64) and 33 minutes (arm64), with a memory peak of 20.4 GB and 21.6 GB.

The task card's section [What a run cost us](../tasks/relivegym/price-check/README.md#what-a-run-cost-us) gives the
measurements of our own runs.

## Common failures

rgym prints each message on standard error. Each message below is quoted as rgym 0.1.0 defines it, except in the rows
that say its wording is not fixed.

| what you see | why | what to do |
|---|---|---|
| `rgym: OPENAI_API_KEY is not set (provider openai). Export it, or put it in .env in this folder` | the run uses the `openai` provider, and its key is in neither the shell nor `.env` in the current folder | `export OPENAI_API_KEY=<your key>`, or add the line to `.env` in the folder you run rgym from |
| `rgym: image rgym-agent-codex is not on this machine: rgym build --harness codex (Codex is compiled from source: about 20 to 50 minutes)` | no Codex image is on your machine; rgym builds every image itself and pulls none | build it as [Build the Codex image](#build-the-codex-image) says |
| `rgym: the run needs data or images (listed above); run again with --yes: rgym run … --yes` (exit 2) | input is not a terminal, so rgym cannot ask before it fetches and builds | run it again with `--yes`, or from a terminal |
| `rgym: nothing was fetched or built; the run was not started` (exit 1) | you answered `n` | run it again and answer `y` |
| ``rgym: <tag>: `docker build …` exited 1``, then `rgym: the data is in place; the run was not started. The images built so far are kept: …` (exit 1) | an image the run builds failed to build; the lines above it are Docker's own | read Docker's output, fix the cause (the task's `Dockerfile`, disk space, a base image Docker could not pull), then run the same command again: the data and the images built so far are kept |
| `rgym: the run was not started: a run builds rgym's images and a task's, and pulls none: …` (exit 1) | the run needs an image that rgym does not build: an `agent.image` of your own, or a service's image that an environment pulls from a registry | put each image in place as its row in the list says (`docker pull <image>` for a service's image), then run again |
| `rgym: www.okx.com refused this machine (HTTP 451, restricted location)`, then `rgym: the price check needs candles of all three exchanges, so its data cannot be built from here; the Data page of the rgym documentation (docs/data.md in the repository) lists the hosts the recipe calls` | one of the three exchanges' public endpoints does not answer your machine; the candles are built from all three or not at all | run from a machine that all three hosts answer: see [What each recipe calls](data.md#what-each-recipe-calls) |
| a line of the list says `not available`, and the run is refused | that data has neither a copy to fetch nor a recipe in this release, or a variable its recipe needs is not set | see [Statuses](data.md#statuses), and the line's reason |
| `FAIL  Docker Engine 27.5.1: rgym needs 28 or later (its internal networks use a gateway mode added in 28)` from `rgym doctor` | the Docker Engine is older than 28 | upgrade Docker Engine or Docker Desktop |
| `pip install` or `npm install` inside the agent's container fails | in a `sim` run the `packages` environment refuses every package index | put what the agent needs into its image: see [Your own agent](your-own-agent.md#packages) |
| a wait in the agent's container takes its full length in wall time | the program is a static binary (or linked against musl), so the time library cannot reach it and it sees real time | use a build dynamically linked against glibc: see [Time](time.md#limits-you-will-meet) |
| in `rgym bash`, a wait never returns | the world's data ends, and the clock stopped there (the line that gave the clock said `data until <time>`) | start earlier with `--at`, or wait less |
| `rgym: rgym bash opens an interactive shell: standard input and standard output must be a terminal. …` (exit 2) | `rgym bash` was started with its input or its output redirected | run it from a terminal |
| ``rgym: runs/demo-run exists: a run's name is used once; `rgym resume demo-run` comes back to that run`` | a run name is used once, and `runs/demo-run/` exists | give another `--name`, or remove `runs/demo-run` |

## See also

- [Concepts](concepts.md)
- [Time](time.md)
- [Tasks](tasks.md)
- [Data](data.md)
- [Your own agent](your-own-agent.md)
