# Harnesses

A [harness](concepts.md#harness) is the program that drives a model in the agent's container. This page covers the
four built-in harnesses (Codex, Claude Code, OpenCode, Hermes): which version of each is pinned, how it gets into an
image, what each can call, and how a schedule starts it. Read the [quick start](quickstart.md) and
[Concepts](concepts.md) first. To run a program of your own instead, read [Your own agent](your-own-agent.md).

## The four harnesses

| harness | name in files | pinned version | how it gets into the image | licence | image size (amd64, arm64) |
|---|---|---|---|---|---|
| Codex | `codex` | tag `rust-v0.160.0` | compiled from source for glibc, with no patch | Apache-2.0 | 1.23 GB, 1.19 GB |
| Claude Code | `claude-code` | 2.1.319 | the unmodified Linux binary from its npm package, checked by sha256 | proprietary, Anthropic's terms | 1.16 GB, 1.18 GB |
| OpenCode | `opencode` | 2.0.32 | the platform binary from its npm package, checked by sha256 | MIT | 0.98 GB, 1.00 GB |
| Hermes | `hermes` | commit `88a1c1f` of Hermes Agent | source at that commit, one patch, its own Python | MIT | 2.19 GB, 2.01 GB |

The pin files in the repository are the authority for these versions: `images/agent/codex.Dockerfile` (the build
argument `CODEX_TAG`), `images/agent/claude/claude.pin`, `images/agent/opencode/opencode.pin` and
`images/agent/hermes/hermes.pin`. The table was checked against them on 2026-12-06. The sizes are what Docker
reported that day for the images built from these pins on an AWS m7i.4xlarge (amd64) and an m7g.4xlarge (arm64).

rgym 0.1.1 pulls no image: each harness image is built on your machine with `rgym build --harness NAME`. A harness
image is never built inside `rgym run`: when it is missing, the run is refused with that command. Images published
under a release's version, never Claude Code's, are listed on [Names](reference/names.md#images); nothing in 0.1.1
uses them.

The fifth name is `command`: the harness that runs your own program on the agent base image, with no model of its
own. It is described on [Your own agent](your-own-agent.md).

### Codex

Codex's published Linux binaries are statically linked, and the [time library](time.md#limits-you-will-meet) cannot attach to
a static binary. rgym therefore compiles Codex from source for glibc, in an image of its own,
`rgym-codex-glibc:0.160.0`, and copies the binary into the harness image. `rgym build` does not start the compile:
when the compile's image is missing, `rgym build --harness codex` stops with the command that makes it and the
folder to run it in, rgym's own files:

```text
rgym-agent-codex:dev needs rgym-codex-glibc:0.160.0 in the local image store; build it first with `docker build -f images/agent/codex.Dockerfile -t rgym-codex-glibc:0.160.0 .` in <rgym's folder>
```

Run that command there, then `rgym build --harness codex` again. On 2026-12-06, with a development version just
before release 0.1.0, the compile's `docker build` took about 19 minutes on an AWS m7i.4xlarge (amd64, 16 vCPUs, 64 GB)
and about 33 minutes on an m7g.4xlarge (arm64, the same size), with a memory peak of 20.4 GB and 21.6 GB at six
parallel jobs, the Dockerfile's default. Where six jobs do not fit in memory, the compile goes on with one job;
the Dockerfile records about 48 minutes on an 8 GB, 12-CPU Docker Desktop machine. When the harness image is
missing, `rgym run` says so before anything starts:

```text
image rgym-agent-codex is not on this machine: rgym build --harness codex (Codex is compiled from source: about 20 to 50 minutes)
```

Codex has one feature a task can switch on, `sleep_tool`: Codex's built-in sleep tool, for models whose catalogue
entry does not turn it on already. All eight ReLiveGym tasks switch it on for Codex.

### OpenCode

The image holds OpenCode's platform binary, taken from its npm package and checked against the sha256 in the pin
file. Settings in the image switch off its automatic updates, its download of the model list, its file finder and
its file watcher, whose short timers would keep the clock from jumping. OpenCode can call three providers; the shipped OpenCode
configs use `openrouter`.

OpenCode reserves the names of its built-in agents. A wake may not be named `build`, `plan`, `general`, `explore`,
`compaction`, `title` or `summary`; a task's default wakes avoid them so that they suit every harness.

### Hermes

Hermes Agent is built from the pinned commit with one patch. The patch changes how often Hermes's idle loops wake:
each wake is a step of the clock, so loops that wake every second keep an idle Hermes from jumping. The image sets
their period to 60 seconds. Hermes has its own Python 3.14.9 and uv 0.13.5 under `/opt/hermes`; the agent's
`python3` stays the base image's.

Two tasks give Hermes an instruction of its own, which points it to Hermes's own scheduler: breakout news detection
and popularity prediction. The other six give Hermes the default instruction (see [What we have run](#what-we-have-run)).

### What each supports

| harness | hosts it calls | so it can use | instruction file | features | effort values | `{{run}}` in an instruction becomes |
|---|---|---|---|---|---|---|
| `codex` | `api.openai.com` | `openai` | `/workspace/AGENTS.md` | `sleep_tool` | any lower-case word; rgym passes it to Codex unchecked | `/usr/local/bin/codex exec --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox` |
| `claude-code` | `api.anthropic.com` | `anthropic` | `/workspace/CLAUDE.md` | none | `none` (thinking off), `low`, `medium`, `high`, `xhigh`, `max` | `/usr/local/bin/claude -p --dangerously-skip-permissions` |
| `opencode` | `api.openai.com`, `openrouter.ai`, `api.anthropic.com` | `openai`, `openrouter`, `anthropic` | `/workspace/AGENTS.md` | none | `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max` | `/usr/local/bin/opencode run --standalone --auto` |
| `hermes` | `api.openai.com` | `openai` | `/workspace/AGENTS.md` | none | `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max` | `/usr/local/bin/hermes chat --oneshot -q` |

- **Providers.** A harness can use a [provider](reference/providers.md) whose first host is one of the hosts it calls,
  whatever the provider is called. So an endpoint of your own that stands in for `openai` serves Codex. A run whose
  model belongs to a provider the harness cannot call is refused:

  ```text
  harness codex cannot call provider anthropic, which answers api.anthropic.com (it calls api.openai.com)
  ```

- **`{{resume}}`**, the command that continues the last session, adds `resume --last` for Codex, `--continue` for
  Claude Code and `-c` for OpenCode; for Hermes it is `/usr/local/bin/hermes chat --oneshot -c -q`. The placeholders
  are listed on the [task.yaml reference](reference/task-yaml.md#placeholders).
- **One instruction per harness.** A task's `assets.instruction` may be one path, or a map from harness to path with a
  `default` key, such as `{default: instructions/default.md, hermes: instructions/hermes.md}`. The run's harness
  picks its key, else `default`.
- **Effort** is `agent.effort` in a run config, or `--effort` on the command line. Without it the harness uses its
  own default.

### Licences in the images

Each image carries the licence texts of what it bundles, one folder per component under `/usr/share/licenses/`:
`rgym/` (rgym's own `LICENSE` and `NOTICE`, in the core image and in every agent image), `nodejs/`, `codex/`
(Apache-2.0 with Codex's `NOTICE`, and in `third-party/` the licence files of the crates and the Rust standard
library Codex is built from), `opencode/` (MIT), `hermes/` (MIT, with the patch rgym applies) and `cpython/`
(Hermes's own Python). A `SOURCE` file in each third-party folder names the version and where it came from. To
read them in an image you built:

```console
$ docker run --rm --entrypoint find rgym-agent-hermes:dev /usr/share/licenses -maxdepth 2
```

[images/README.md](../images/README.md) lists the folders of each image, the licence texts the Codex, Hermes and
OpenCode images do not carry yet, and the bases each image is built from.

## Claude Code

rgym ships the harness, not Claude Code itself. `rgym build --harness claude-code` downloads the unmodified Claude
Code binary from its npm package on your machine, checks it against the sha256 in the pin file, and builds the
harness image around it. You install and use Claude Code under your own agreement with Anthropic. That is why no
Claude Code image is published.

```console
$ rgym build --harness claude-code
```

`rgym-agent-claude-code` is a build-only image: it exists only where it was built. No published rgym image holds
the Claude Code binary, and none is built from this one. The image carries the label `rgym.publish=never`, which
a task's layer built on it inherits, so do not push either of them to a registry.

Model access is by API key: set `ANTHROPIC_API_KEY` on your machine ([Providers](reference/providers.md#keys)). The
agent's container holds only a placeholder credential, and the [gate](concepts.md#gate) sends your key with each
call. Signing in with a consumer plan of a model provider is not in this release. Settings in the image switch off
Claude Code's automatic updates, telemetry and error reports.

Inside one start, while a tool call is pending, Claude Code's own timers wake many times a second, and each wake is a
step of the clock. The run configs shipped for the eight tasks set `coalesce_short_ms: 5000`, which releases such
short waits together; [Time](time.md) explains the setting.

## Schedules

A [schedule](reference/run-config.md#schedule) says what is started in the agent's container when the run begins and
what its crontab holds then. For a built-in harness it is usually written as wakes. A wake names one way of starting
the harness, and the harness writes the long command line for it.

The price check's default schedule is one wake named `start`, started at the window's start, which may run for the
whole window. Written out in a run config, it reads:

```yaml
schema: rgym/run/v1
task: relivegym/price-check
agent:
  harness: codex
  model: gpt-5.6-luna
  schedule:
    first_run: start                 # started when the run begins
    wakes:
      - {id: start, limit: window}   # no cron: started only as the first run; may run for the whole window
```

After that one start, the agent arranges its own later runs, as the task's instruction explains. A schedule with two
wakes starts the harness again every hour:

```yaml
schema: rgym/run/v1
task: relivegym/price-check
agent:
  harness: codex
  model: gpt-5.6-luna
  schedule:
    first_run: start
    wakes:
      - {id: start, limit: 2h}                                            # interrupted after 2 hours
      - {id: hourly, cron: "5 * * * *", limit: 50m, message: null, effort: low}
```

What each field of a wake does:

- `cron`: when the wake starts, as a crontab time. A wake without `cron` starts only as the first run, or as the
  restart wake.
- `limit`: how long one start may run before it is interrupted: `30m`, `3h`, `2d`, or `window`. With `cron` the default
  is the period minus five minutes.
- `message`: the wake message the harness receives after `Scheduled run at <time>.`. By default it is the task's
  message named like the wake; `null` sends the time only. The price check has one message, `start`, so the `hourly`
  wake above says `null`.
- `model`, `effort`: for this wake instead of the agent's.
- `thread: last` makes each start continue the harness's last session instead of opening a new one; it needs exactly
  one wake.
- `restart_wake` names the wake started once after `rgym resume` brings a stopped run back, and at the start of a fork.

The same schedule serves every harness: the harness, not the schedule, writes the command line. That is why a task's
defaults are written as wakes; a task does not know which harness will run it.

A schedule can also be written in its base form, as `start` commands and `crontab` lines; this is the only form the
`command` harness takes ([Your own agent](your-own-agent.md#the-command-harness)). Both forms may be used together.
This is how you add a job of your own next to the harness, here a monitor script every five minutes:

```yaml
schema: rgym/run/v1
task: relivegym/price-check
agent:
  harness: codex
  model: gpt-5.6-luna
  schedule:                          # replaces the task's default whole, so the start wake is written again
    first_run: start
    wakes:
      - {id: start, limit: window}
    crontab:
      - '*/5 * * * * cd /workspace && python3 tools/monitor.py >>/home/agent/cron-logs/monitor.log 2>&1'
  assets:
    files: [./my_files]              # a tree rooted at /: ./my_files/workspace/tools/monitor.py
```

The wakes' entries come first, then the `start`, `crontab` and `restart` lines as written. Every key is in the
[run config reference](reference/run-config.md#schedule).

## The resolved schedule

Before a run starts, every schedule is turned into its base form: a wake with `cron` gives one crontab line, a wake
that `first_run` names gives one start command, and the restart wake gives one restart command. For Codex, the price
check's `start` wake on its two-day window gives this start command:

```text
cd /workspace && flock -n /home/agent/.codex-cron.lock timeout -s INT -k 120 172800 codex exec --json --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox -p start "Scheduled run at $(date -u +%Y-%m-%dT%H:%MZ). $(cat /home/agent/wakes/start.md)" </dev/null >>/home/agent/cron-logs/codex.jsonl 2>>/home/agent/cron-logs/codex.stderr
```

The lock keeps two starts from overlapping, `timeout` is the wake's limit in seconds, and the output goes to the
logs the [viewer](concepts.md#run-record) reads. The run directory keeps the resolved schedule in `schedule.json`:

```json
{
  "schema": "rgym/schedule/v1",
  "harness": "codex",
  "crontab": {
    "installed": false,
    "header": ["SHELL=/bin/bash", "PATH=/usr/local/bin:/usr/bin:/bin"],
    "lines": []
  },
  "start": [
    {
      "wake": "start",
      "workdir": "/workspace",
      "command": "cd /workspace && flock -n /home/agent/.codex-cron.lock timeout -s INT -k 120 172800 codex exec --json --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox -p start \"Scheduled run at $(date -u +%Y-%m-%dT%H:%MZ). $(cat /home/agent/wakes/start.md)\" </dev/null >>/home/agent/cron-logs/codex.jsonl 2>>/home/agent/cron-logs/codex.stderr"
    }
  ],
  "restart": [],
  "workdir_crontabs": []
}
```

No crontab is installed, because the schedule has no crontab line. To see the resolved schedule before anything
starts, add `--dry-run`: it prints the effective run config and the resolved schedule, and needs no Docker and no
data.

```console
$ rgym run relivegym/price-check --harness codex --model gpt-5.6-luna --dry-run
```

To change a harness's line, copy it from `schedule.json` into `start` or `crontab` and edit it there. Two things to
watch:

- In a crontab line every `%` is written `\%`, as cron requires; a bare `%` is refused. The Codex line has five in
  its `date` format.
- The line can refer to files the harness writes for its wake: `-p start` names the settings rgym writes for the
  wake `start`, and `/home/agent/wakes/start.md` is installed only when a wake uses that message. If you remove the
  wake, remove those parts from the copied line too, or write the message into the line.

## What we have run

"yes" means that we ran the pairing before this release with a development version of rgym; the task card has the
configs and what the runs cost. "no" means we have not run it. "no config" means the task ships no config for that
harness. "template" means that we ran the `command` template by its copy route with a program that does nothing but
print a line, on 2026-12-06: it checks the schedule, the grade and the clean-up, not an agent. The price check's
template also ran with the sketch of [Your own agent](your-own-agent.md), which calls no model, and scored 1.0.

| task | `codex` | `claude-code` | `opencode` | `hermes` | `command` |
|---|---|---|---|---|---|
| [relivegym/price-check](../tasks/relivegym/price-check/README.md) | yes | yes | no | no | template |
| [relivegym/broker-ops](../tasks/relivegym/broker-ops/README.md) | yes | yes | no | no | no |
| [relivegym/filing-tracking](../tasks/relivegym/filing-tracking/README.md) | yes | yes | no | no | no |
| [relivegym/popularity-prediction](../tasks/relivegym/popularity-prediction/README.md) | yes | yes | no | yes | no |
| [relivegym/daily-digest](../tasks/relivegym/daily-digest/README.md) | yes | yes | no | no | no |
| [relivegym/breakout-news](../tasks/relivegym/breakout-news/README.md) | yes | yes | no | yes | no |
| [relivegym/forecast-portfolio](../tasks/relivegym/forecast-portfolio/README.md) | yes | yes | no | no | no |
| [relivegym/resolution-detection](../tasks/relivegym/resolution-detection/README.md) | yes | yes | no | no | no |
| [probes/time](../tasks/probes/time/README.md) | yes | yes | yes | no | no config |
| [probes/browser](../tasks/probes/browser/README.md) | yes | yes | no config | no config | yes |
| [probes/codex-time](../tasks/probes/codex-time/README.md) | no | no config | no config | no config | no config |

On the six tasks without a Hermes instruction, Hermes reads the default instruction, whose last section teaches
scheduling with crontab lines; we have not run Hermes on them. `probes/time-smoke` uses a scripted model in place of
a real one; its card says which harnesses it can drive. The `command` config of each of the eight tasks is a template
for your own program.

## Listing, probing and changing a version

```console
$ rgym harnesses list
$ rgym harnesses show codex
```

`rgym harnesses show NAME` prints the providers the harness can use, its features, its instruction file's name and
its run command.

The probe tasks check that a harness, its waits and a browser follow the run's clock. They are the tool for a version change: after
a pin moves, run the probes on that harness and compare with the task cards. This release has no command that runs
a probe with a harness and then its check: run a probe by one of its configs, and its check by its path, from a
checkout of the repository:

```console
$ rgym run probes/time --config codex --name time-codex
$ python3 tasks/probes/time/check.py runs/time-codex
```

The probes, what each checks and how each is run are on [Tasks](tasks.md#the-probes); the steps of a version change
are in [Contributing](../CONTRIBUTING.md). Harnesses added by entry point are not in this release.

## See also

- [Your own agent](your-own-agent.md): the `command` harness and `rgym bash --task`.
- [The run config](reference/run-config.md#schedule): every key of a schedule.
- [Providers](reference/providers.md): keys, budgets and your own endpoint.
- [Time](time.md): presets and the time limits of a harness.
