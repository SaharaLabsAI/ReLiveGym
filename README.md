# rgym

rgym runs an agent that works over days or weeks, such as one that reports a price every hour or follows company
filings, through its whole time window in a fraction of the wall time. The agent runs unchanged in a Docker container
whose clock jumps over idle time: when every process there is waiting on a `sleep`, a cron job or a timeout, the
clock moves at once to the next moment something is due. The services the agent calls are replaced by environments
that answer with their state at that moment. When the window ends, a grader outside the agent's reach scores what the
agent did.

rgym does not drive the agent step by step. The agent decides when to wake, with cron, `sleep` or its own scheduler,
as it would in a live deployment, and it calls ordinary URLs. So an off-the-shelf harness such as Codex or Claude
Code, or a program of your own, runs as it is.

```console
$ pip install "rgym[hf] @ git+https://github.com/SaharaLabsAI/ReLiveGym@v0.1.0"   # from git, at a tag: not on PyPI
$ rgym doctor                                       # checks Docker, disk, the data root, keys, images
$ rgym bash --world examples/garden                 # a shell in a toy world: no key, no data
agent@devbox:/workspace$ sleep 3d; date -u          # returns at once; the date is three days later
```

This is release 0.1.0. These pages document `sim` mode, in which the clock skips idle time. `real` mode, in which
the clock is the wall clock, is included but experimental ([sim and real](docs/time.md#sim-and-real)).

## What you will see

Each of these shows in the two examples below.

1. **A long wait returns without the wait, and the world has moved.** In example 1, `sleep 3d` returns at once,
   `date` reads three days later, and the garden bed has grown: the environment computed its state for the time of
   the request.
2. **The agent is ordinary.** It is an off-the-shelf harness (Codex, Claude Code, OpenCode or Hermes) or your own
   program, and it uses ordinary URLs, files, cron and `sleep`; nothing in its container calls rgym. Example 2 runs
   Codex built from its own source with no patch. The one harness rgym patches is Hermes, whose idle polling interval
   is changed.
3. **The score is computed outside the agent's reach.** At the end of a run, a grader container with no network
   reads the run's record and the truth data, and writes the score. Example 2 ends with a score, on data built on
   your machine.

How long each example takes, measured on 2026-12-06 with a development version of rgym just before the tag, on
the two Linux machines named below:

- **Example 1.** With the two images it needs on the machine, `rgym bash` reaches the shell's prompt in about 9 s
  (8.7 to 8.9 s); when the two images are built from Docker's build cache after the question, the builds add about
  1 s. `sleep 3d` returns in about 0.03 s. The whole session, typed by a script, takes about 11 s, of which about
  1.6 s is the clean-up at `exit`. A first build of the two images on a machine with an empty build cache was not
  timed: <TO FILL: a cold first build of the core and agent base images>.
- **Example 2.** Not timed at the tag: <TO FILL: wall time of example 2 at the tag>. One run of ours before this
  release took 27.5 minutes from start to window end
  ([its card](tasks/relivegym/price-check/README.md#what-a-run-cost-us)). The same task and window run by the
  `command` template with a program that only prints a line (it checks the schedule and the grade, not an agent),
  data and images in place, took 48 to 50 s.

## Requirements

- Docker Engine 28 or later with BuildKit and the Compose plugin 2.33.1 or later, git, and Python 3.12 or later.
- Linux on arm64 or amd64, or macOS with Docker Desktop. Run the `rgym` command on the Docker host itself.

Platforms 0.1.0 was run on: Ubuntu 24.04 with Docker Engine 29.10 and Compose 5.8, on an AWS m7i.4xlarge (amd64)
and an m7g.4xlarge (arm64), each with 16 vCPUs and 64 GB, on 2026-12-06, with a development version of rgym just
before the tag. <TO FILL: macOS on Apple silicon with Docker Desktop>.

## Install

```console
$ pip install "rgym[hf] @ git+https://github.com/SaharaLabsAI/ReLiveGym@v0.1.0"
```

rgym is not published on PyPI: install it from the git URL above. A package named `rgym` on PyPI, if one appears, is
not ours. A release is a git tag. rgym 0.1.0 pulls no image: it builds every image it uses on your machine, by
`rgym build` or after the question before a run ([Images and data](#images-and-data)). The `hf` extra adds the
Hugging Face client, with which a run fetches the tasks' published data; without it, a run builds from its source
what a recipe builds and refuses the rest ([Data](docs/data.md#where-data-lives)). Neither example below needs data.

Then check your machine. `rgym doctor` checks Docker (Engine 28 or later on this machine, BuildKit, Compose), the
architecture, memory, free disk, the data root, which provider keys are set (by name, never the value) and the
images of your version. Illustrative output, a sketch of what it prints on a Mac with Docker Desktop before
any image is built (not a transcript):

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

Each line is one check, `ok`, `warn` or `FAIL`, then the fact; the wording of a fact may differ from this. The command
exits with 1 if a check fails. [The command line](docs/reference/cli.md#rgym-doctor) explains each check.

## Example 1: a shell in a world

No key and no data. `examples/garden` is a name: rgym finds the example in its own install, so you need no checkout.
It is a world of two environments: `garden`, one garden bed at `https://garden.example`, a toy with made-up rules and
no data; and the default environment `web`, which refuses every other host. On first use, rgym lists the images it
needs, the core image and the agent base image, asks once, and then builds both on your machine.

We ran this example as shown on two Linux machines with a development version just before the tag; the run's name
and the seconds in the output differ from run to run.

```console
$ rgym bash --world examples/garden
rgym: starting the run's containers (up to 180 s)
rgym: core image ready · environment garden ready · clock 2026-03-01T09:00:00Z (sim, skip-idle)
rgym: run garden-20261205-1412 · runner log runs/garden-20261205-1412/runner.log · `exit` closes the shell and removes the run
agent@devbox:/workspace$ curl -s -X POST https://garden.example/beds/1/plant -d seed=bean
{"t":"2026-03-01T09:00:15Z","planted":"bean","height_cm":0.0,"soil":"moist"}
agent@devbox:/workspace$ sleep 3d; date -u; curl -s https://garden.example/beds/1
Wed Mar  4 09:00:21 UTC 2026
{"t":"2026-03-04T09:00:21Z","planted":"bean","height_cm":4.0,"soil":"dry"}
agent@devbox:/workspace$ exit
exit
rgym: the shell has exited: the run's containers and volumes and its directory runs/garden-20261205-1412, runner.log included, are removed (--keep keeps the record)
```

Some lines of the session are left out here. The [quick start](docs/quickstart.md#example-1-a-shell-in-a-world) shows
the whole session, including a feed that delivers a notice two days later on the run's clock. The shell needs a
terminal; when you leave it, the run is removed.

## Example 2: a graded run

One provider key. The task `relivegym/price-check` asks the agent to report the BTC and ETH spot price every hour for
two days. Nothing is downloaded: on first use, after asking, rgym builds the task's data on your machine from the
public market-data endpoints of three exchanges, then builds two images, the task's layer of the agent's image and
the grader's. Data built on your machine is a local build, and a score on it is not a score on the benchmark's own
data ([Data](docs/data.md#local-builds)). The run needs the Codex image first. Codex is compiled from source by a
`docker build` that you run: `rgym build --harness codex` prints it, and once it is done the same command builds the
image. The compile took about 19 minutes (amd64) and 33 minutes (arm64) on the machines named above. A run without
the image is refused with the command that builds it, and the
[quick start](docs/quickstart.md#build-the-codex-image) gives the steps.

Illustrative output. It follows the 0.1.0 command line; we have not run this example with a model at the tag.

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
rgym: window end · graded: score <score> · openai $<spend> · <wall time> · local build of the data: not a benchmark score
rgym: rgym watch demo-run
```

The lines of the build and the progress lines are left out here. The
[quick start](docs/quickstart.md#example-2-a-graded-run) explains every line, what the agent does meanwhile, and what
it costs. The budget caps model spend at $3.

## What is in the box

| part | what it is |
|---|---|
| the framework | the clock, the network gate, the environment runtime, the runner, the grader and the viewer ([Concepts](docs/concepts.md)) |
| harnesses | four built-in harnesses, `codex`, `claude-code`, `opencode` and `hermes`, and the `command` harness for your own program |
| utility environments | `web` (the default environment), `packages`, `code`, `search` and `usage` |
| ReLiveGym environments | `relivegym/newswire`, `relivegym/reddit`, `relivegym/exchanges` and `relivegym/edgar` |
| ReLiveGym tasks | eight tasks: `relivegym/price-check`, `relivegym/broker-ops`, `relivegym/filing-tracking`, `relivegym/popularity-prediction`, `relivegym/daily-digest`, `relivegym/breakout-news`, `relivegym/forecast-portfolio` and `relivegym/resolution-detection`, the tasks of the ReLiveGym paper (<TO FILL: the paper's citation>). The last three need a news index that has neither a published copy nor a recipe in this release ([Tasks](docs/tasks.md)) |
| probe tasks | `probes/time-smoke`, `probes/time`, `probes/browser` and `probes/codex-time`: they check that a harness, its waits and a browser follow the run's clock ([the probes](docs/tasks.md#the-probes)) |
| one example world | `examples/garden` |

## Status and limits

- Docker is the only infrastructure. Nothing assumes a cloud account.
- The time library, which makes every process of the agent's container read and wait on the run's clock, covers
  programs dynamically linked against glibc. A static binary sees real time: while it waits, the clock runs at wall
  speed instead of jumping. Build your own agent's image from rgym's agent base image.
- Nothing can be installed from a package index during a `sim` run: the `packages` environment refuses it. What the
  agent needs must be in its image.
- In `sim`, a request to a host that no environment serves is refused.
- Feeds, the endpoints an agent can listen on, are WebSockets.
- The licences of the tasks' data sources are under review. [Data](docs/data.md) gives each artifact's status and how
  to get it.
- Claude Code is not in a published image. `rgym build --harness claude-code` installs it on your machine, and you use
  it under your own agreement with its vendor.
- Model access is by API key. Signing in with a consumer plan of a model provider is not in this release.
- Windows through WSL2 is untested.
- What 0.1.0 does not include is listed in the [changelog](CHANGELOG.md).

## Documentation

The [documentation index](docs/README.md) lists every page. To start:

| page | read it to |
|---|---|
| [Quick start](docs/quickstart.md) | run both examples step by step |
| [Concepts](docs/concepts.md) | learn the words: run, clock, harness, environment, world, task, grader |
| [Time](docs/time.md) | see what moves the clock, and the limits you will meet |
| [Tasks](docs/tasks.md) | run the eight tasks and the probes |
| [Data](docs/data.md) | get the data a task needs, and read the status of each source |
| [Your own agent](docs/your-own-agent.md) | test a program of your own with the `command` harness |
| [Writing an environment](docs/writing-an-environment.md) | build the garden from scratch |
| [The command line](docs/reference/cli.md) | look up a command or a message |
| [The run config](docs/reference/run-config.md) | look up a key of a run config |

The other references cover [task.yaml](docs/reference/task-yaml.md), [env.yaml](docs/reference/env-yaml.md),
[providers](docs/reference/providers.md), [names](docs/reference/names.md) and the
[common rules of the file formats](docs/reference/formats.md).

## Images and data

rgym 0.1.0 builds every image on your machine and pulls none. `rgym build` builds the core image and the agent
base image (`rgym build --harness NAME` a harness's), and a run builds the core, agent base, task, environment and
grader images it lacks after its question. As Docker reports them on the two machines above, the core image is
418 MB on amd64 and 444 MB on arm64, the agent base image 658 MB and 683 MB, and the four harness images 0.98 to
2.19 GB each ([Names](docs/reference/names.md#images) lists the tags).

Images published under a release's version live at `ghcr.io/saharalabsai`, for example
`ghcr.io/saharalabsai/rgym-core`; `rgym doctor` reports whether they exist for your version, and nothing in 0.1.0
pulls them. The images published at `v0.1.0`, and their architectures: <TO FILL: the images published at the tag,
and their architectures>. Data that may be published is kept in dataset repositories of the Hugging Face
organisation `https://huggingface.co/SaharaAI-ML`.

## Contributing, security, changes

[Contributing](CONTRIBUTING.md) explains how to set up a checkout and run the tests. [Security](SECURITY.md) says
what the agent can reach and how to report a problem. [The changelog](CHANGELOG.md) lists what each release contains.
The project follows the Contributor Covenant: see the [code of conduct](CODE_OF_CONDUCT.md).

## Licence and citation

rgym is licensed under the [Apache License 2.0](LICENSE). [NOTICE](NOTICE) names the copyright holder and the
third-party software that rgym's images contain, with the licence of each. Claude Code is not part of rgym or of
its published images: `rgym build --harness claude-code` downloads it on your machine.

To cite rgym, use [CITATION.cff](CITATION.cff). The ReLiveGym tasks come from <TO FILL: the paper's citation>. The paper's
original code is on this repository's branch
[`paper-code`](https://github.com/SaharaLabsAI/ReLiveGym/tree/paper-code).
