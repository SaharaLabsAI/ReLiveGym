# The run config

A run config is the YAML file that declares one [run](../concepts.md#run): which task and variant, which harness and
model, what is started and when, the budgets, the clock, and what you bring of your own. This page gives every key,
the defaults, how layers combine, and what rgym writes into the run directory. Read
[File formats: common rules](formats.md) first, and the [quick start](../quickstart.md) for a run without a file.

## When you need one

You need no file to run a task: its defaults make it run by name and a harness, and its shipped configs run with
`--config`.

```console
$ rgym run relivegym/price-check --harness codex --model gpt-5.6-luna --name demo-run
$ rgym run relivegym/price-check --config quickstart --name demo-run
```

Write a run config when you want a run's settings kept in a file, or to change what no flag reaches: your own
instruction or files, a schedule, an environment's setting, budgets per provider. The smallest is three lines:

```yaml
schema: rgym/run/v1
task: relivegym/price-check
agent: {harness: codex, model: gpt-5.6-luna}
```

Save it as `my-run.yaml` and pass the file to `rgym run`; an argument that ends in `.yaml` or `.yml` is always a run
config. `--dry-run` prints the effective run config and the resolved schedule without Docker or data.

```console
$ rgym run my-run.yaml --dry-run
$ rgym run my-run.yaml --name demo-run
```

Inside a task's `configs/` folder a run config is two lines, `schema` and `agent`, because its task is the folder
it sits in. Saved as `tasks/mygroup/mytask/configs/luna.yaml`, it runs as
`rgym run ./tasks/mygroup/mytask --config luna`. Flags given with `--config` still win over the file.

## Complete example

This file shows every top-level key and most others. The files it names are yours to create beside it:
`./my_instruction.md`, `./wakes/setup.md`, and `./my_files`, a tree that would hold the scripts the start lines call
(`./my_files/workspace/tools/warmup.py` and so on). `task:wakes/start.md` is a file of the task.

```yaml
schema: rgym/run/v1
name: mystem                               # the stem only: the run is named mystem-<YYYYMMDD>-<HHMM>
task: relivegym/price-check                # a task name, or a path that starts with ./ ../ or /
variant: s001
mode: sim                                  # sim | real
window: {end: "2026-03-08T00:00:00Z"}      # replaces the variant's start, end or both
clock:
  preset: skip-idle                        # skip-idle | instant-model-call | frozen | scaled
  short_wait_ms: 100
  coalesce_short_ms: 0
  at_end: end                              # end | pause
agent:
  harness: codex                           # codex | claude-code | opencode | hermes | command
  model: gpt-5.6-luna
  effort: medium
  provider: openai                         # needed only when two providers price the model, or for your own endpoint
  features: [sleep_tool]                   # replaces the task's features for this harness
  id: a0
  hostname: devbox
  cron: true                               # whether the cron service runs in the agent's container
  schedule:
    first_run: setup
    wakes:
      - {id: setup, limit: 3h}
      - {id: hourly, cron: "5 * * * *", limit: 50m, message: hourly, model: gpt-5.6-terra, effort: low}
    start:   ['cd /workspace && python3 tools/warmup.py']
    crontab: ['*/5 * * * * cd /workspace && python3 tools/monitor.py']
    restart: ['cd /workspace && python3 tools/warmup.py --after-restart']
    thread: fresh                          # fresh | last
  assets:
    instruction: ./my_instruction.md       # replaces the task's
    files: [./my_files]                    # added after the task's trees; a later tree wins per file
    wake_messages: {setup: ./wakes/setup.md, hourly: "task:wakes/start.md"}   # merged over the task's, by name
environments:
  exchanges: {config: {limiter_seed: 7}}   # merged over the task's and the variant's settings
budgets:
  openai: {budget_usd: 20, budget_usd_per_day: 20}
writes: {web: refuse}
checkpoints: {every: 1d, at: "00:00Z"}
providers:
  openai:
    prices: {my-new-model: {input: 1.0, cached_input: 0.1, output: 4.0}}
limits: {cpus: 4, memory: 8g, pids: 4096}
```

### The shipped configs of relivegym/price-check

The task ships six files in `tasks/relivegym/price-check/configs/`. Each states the clock preset, so a config says
what it runs under. `quickstart.yaml` is the run of the [quick start](../quickstart.md#example-2-a-graded-run):

```yaml
schema: rgym/run/v1
variant: quickstart
clock: {preset: instant-model-call, coalesce_short_ms: 5000}
agent:
  harness: codex
  model: gpt-5.6-luna
  effort: medium
budgets: {openai: {budget_usd: 3, budget_usd_per_day: 3}}
```

`codex.yaml`, `claude-code.yaml`, `opencode.yaml` and `hermes.yaml` are the same file with the two-week variant
`s001` and the values of this table; every one sets effort `medium`.

| config | `agent.harness` | `agent.model` | `variant` | `budgets` | run by us |
|---|---|---|---|---|---|
| `quickstart` | `codex` | `gpt-5.6-luna` | `quickstart` | `openai`: $3, $3 a day | yes |
| `codex` | `codex` | `gpt-5.6-luna` | `s001` | `openai`: $20, $20 a day | yes |
| `claude-code` | `claude-code` | `claude-sonnet-5-5` | `s001` | `anthropic`: $20, $20 a day | yes |
| `opencode` | `opencode` | `openai/gpt-5.6-luna` | `s001` | `openrouter`: $20, $20 a day | no |
| `hermes` | `hermes` | `gpt-5.6-luna` | `s001` | `openai`: $20, $20 a day | no |
| `command` | `command` | none | `quickstart` | none: the task's default, $3 | the template only |

The runs marked `yes` were made before this release with a development version. The `command` template was run by
the copy route below on 2026-12-06, with a program that only prints a line and with the sketch of
[Your own agent](../your-own-agent.md). The [task card](../../tasks/relivegym/price-check/README.md) has what they
cost and the known limits of each pairing.

`command.yaml` is a template for a program of your own:

```yaml
schema: rgym/run/v1
variant: quickstart
clock: {preset: instant-model-call, coalesce_short_ms: 5000}
agent:
  harness: command
  schedule:
    start:
      - 'cd /workspace && python3 agent/setup.py >>/home/agent/cron-logs/agent.log 2>&1'
    crontab:
      - '2 * * * * cd /workspace && flock -n /home/agent/.agent.lock timeout 3300 python3 agent/report.py >>/home/agent/cron-logs/agent.log 2>&1'
  assets:
    files: [./my_agent]                    # a tree rooted at /: ./my_agent/workspace/agent/setup.py and so on
```

It names a folder, `./my_agent`, which is read beside the config; none is shipped. To use it, copy the config into a
folder of your own, make `my_agent/` there with your program's files, add `task: relivegym/price-check`, and run
the copy by its path, `rgym run ./my-run.yaml` ([Your own agent](../your-own-agent.md)). In a checkout of the
repository, creating `tasks/relivegym/price-check/configs/my_agent/` works too. Run as shipped, before such a folder
exists, it is refused, and `rgym tasks show` marks its row as a template:

```text
rgym: tasks/relivegym/price-check/configs/command.yaml does not load:
  - agent.assets.files[0]: ./my_agent does not exist (read against tasks/relivegym/price-check/configs)
```

It names no model and no provider, so, as a `command` run, it keeps every provider of the task whose key is set. A
run under a built-in harness that names no model keeps only the providers that harness can call (see
[Budgets](providers.md#budgets)). [Your own agent](../your-own-agent.md) explains how to fill it in.

## Top level

| key | type | default | meaning |
|---|---|---|---|
| `schema` | text | required | `rgym/run/v1` |
| `name` | text | the task's name without its group | the stem of the run's name, not the whole name: `name: demo-run` names the run `demo-run-<YYYYMMDD>-<HHMM>`, the time of creation in UTC, while the flag `--name demo-run` names it `demo-run`. A stem longer than 22 characters is cut, so the name stays within the 40 characters a run's name may have. If the folder exists, `-2`, `-3` and so on is added. `--name` gives the whole name instead |
| `task` | text | the task of the folder, for a config in `configs/` or `tests/configs/` | a task's name, or a path that starts with `./`, `../` or `/` to a task folder. A config elsewhere needs `task` or `world_file` |
| `task_path` | path | none | where the task is. rgym writes it into the effective run config; when it is present, it is used and nothing is searched |
| `world_file` | text | none | a `world.yaml`, for a run with no task and no grade: a world's name (`examples/garden`, found in the current folder, then in rgym's own install), or a path that starts with `./`, `../` or `/` to the file or to its folder. `window.start` is then required in `sim` and `window.end` is optional. `rgym bash --world` writes this |
| `variant` | text | `defaults.variant` of the task | which variant |
| `mode` | `sim` or `real` | `sim` | set only here: there is no flag. `real` mode is experimental ([sim and real](../time.md#sim-and-real)) |
| `window` | `{start, end}` | the variant's | either key replaces the variant's. `end: null` removes the end, so the run goes on until `rgym stop`; allowed in `real` mode and with `world_file`. A `sim` run of a task needs an end |
| `clock` | mapping | the task's, else `{preset: skip-idle}` | [Clock](#clock) |
| `agent` | mapping | required | [agent](#agent) |
| `environments` | map name → `{config, data}` | `{}` | [Environments](#environments) |
| `budgets` | map name → `{budget_usd, budget_usd_per_day}` | from the defaults | [Budgets](#budgets) |
| `writes` | map environment → `refuse` or `forward` | `{}` | the write policy of the default environment only, and not if the variant sets it |
| `checkpoints` | `{every, at}`, or `null` | the task's default, else none | [Checkpoints and limits](#checkpoints-and-limits) |
| `providers` | map name → provider fields | `{}` | more prices, or an endpoint of your own: [Providers](providers.md) |
| `limits` | `{cpus, memory, pids}` | the task's default, else none | resource limits of the agent's container |

## agent

| key | type | default | meaning |
|---|---|---|---|
| `harness` | text | required | `codex`, `claude-code`, `opencode`, `hermes`, or `command` for your own program. See [Harnesses](../harnesses.md) |
| `model` | text | none | the model's name as the provider spells it. It picks the provider: the one whose price table names it. Under `command` it only chooses the providers the run keeps and fills the money placeholders; rgym passes no model to your program |
| `effort` | text | the harness's own | the reasoning effort. Each harness checks the values it takes (Claude Code: `none` switches thinking off). Refused under `command` |
| `provider` | text | found from the model | names the provider when two price the model, or selects your own endpoint ([Your own endpoint](providers.md#your-own-endpoint)). For a run that names no model, it limits the run to that provider |
| `features` | list | the task's `assets.features` for this harness | harness features; replaces the task's |
| `image` | text | derived from the task and the harness ([Images](names.md#images)) | the agent's image, used as given; a line says that the derived image was not used. For a built-in harness the image must carry the label `rgym.harness=<harness>`; under `command` any image built from the agent base image |
| `id` | text | `a0` | the agent's id in environment state and in the run facts file |
| `hostname` | text | `devbox` | the container's host name |
| `cron` | true/false | `true` | whether the cron service runs. With `false`, a schedule with `cron` wakes or `crontab` lines is refused; first-run wakes and `start` commands are allowed, because the runner starts them itself. `rgym bash` sets `false` unless `--cron` |
| `firing_root` | text | `program` | `command` only: the name of the process that marks one firing (see [Schedule](#schedule)). Refused under another harness |
| `run_command`, `resume_command` | text | none | `command` only: what `{{run}}` and `{{resume}}` become in the instruction ([Placeholders](task-yaml.md#placeholders)) |
| `schedule` | mapping, or `null` | the variant's or the task's default | [Schedule](#schedule). A schedule here replaces the default whole; the two are not merged. `null`: nothing is started and no crontab is installed |
| `assets` | mapping | `{}` | [Assets](#assets) |

We have not run a first-run wake or a start command with `cron: false`.

A feature the harness does not have is refused: `<file>: agent.features: harness hermes has no feature sleep_tool (it
has none)`, where `<file>` is the run config's path.

## Assets

`agent.assets` brings your own files to a task.

| key | type | default | meaning |
|---|---|---|---|
| `instruction` | path | the task's or the variant's | replaces the instruction, for whichever harness the run uses |
| `files` | list of folders | `[]` | trees rooted at `/`, added after the task's; a later tree wins per file |
| `wake_messages` | map name → path | `{}` | merged over the task's; your names win |
| `digest` | `sha256:<64 hex>` | none | an identity for this content, kept in the run's metadata |

Paths are relative to the run config's folder, or start with `task:` for a file of the task. In the effective run
config that rgym writes into the run directory they are absolute. Placeholders are filled in your instruction as in
the task's.

There is no key for installing Python packages for one run. Put what a run needs in the task's `agent/Dockerfile`,
or build an image of your own and name it in `agent.image`: see [Packages](../your-own-agent.md#packages).

## Schedule

A schedule says what is started in the agent's container when the run begins, and what the
agent's crontab holds at that moment. It has a base form that works for any agent, and a shorthand, wakes, for a
built-in harness. A task gives a default schedule as wakes; a run config may replace it. Examples per harness are
in [Schedules](../harnesses.md#schedules).

### The base form

```yaml
schema: rgym/run/v1
task: relivegym/price-check
agent:
  harness: command
  schedule:
    start:                                 # started once when the run begins
      - 'cd /workspace && python3 agent/main.py'
    crontab:                               # the agent's crontab at the start, one entry per line
      - '0 * * * * cd /workspace && python3 agent/tick.py'
    restart:                               # started once after the agent's computer was started again
      - 'cd /workspace && python3 agent/main.py --recover'
  assets:
    files: [./my_agent]
```

| key | type | default | meaning |
|---|---|---|---|
| `start` | list of commands | `[]` | started once when the run begins. Each is one line of at most 8,000 characters with no control character. Each is started once, detached, as the agent user, in `/workspace`, by `bash`, with the environment cron gives a job. Its output is appended to `/home/agent/cron-logs/start.log` unless the command redirects it, and the file is kept in the run record |
| `crontab` | list of crontab lines | `[]` | installed as written below two header lines (`SHELL=/bin/bash` and `PATH=/usr/local/bin:/usr/bin:/bin`). Each line is checked at load: one line of at most 900 characters; five time fields, or a nickname (`@hourly`, `@daily`, `@weekly`, `@monthly`, `@yearly`, `@annually`, `@midnight`; not `@reboot`); then a command; no `NAME=value` line. Write `%` as `\%`, as cron requires; a bare `%` is refused |
| `restart` | list of commands | `[]` | under the rules of `start`; started once after `rgym resume` brought a stopped run back, and once at the start of a fork: the two moments at which the agent's files are back and its processes are not |

- **rgym adds nothing to a command:** no lock and no time limit. `flock` and `timeout` are ordinary commands you
  write into the line, as the `command.yaml` template does.
- **Each list is applied once.** From then on the crontab is the agent's own to change.
- **No crontab line, no crontab.** When the resolved schedule has no crontab line, none is installed, and the agent
  starts with an empty crontab.
- A command without `%` can move between the lists unchanged.

A bare `%` is refused: `<file>: agent.schedule.crontab[0]: must not contain a bare %: cron turns it into a newline
and the rest into the command's input; write \%`.

**Firings.** The run record groups the processes of one scheduled start into a firing when the start's first
process has the name in `agent.firing_root` (default `program`). The agent base image carries a small launcher of
that name:

```text
program [--wake NAME] [TEXT…]      runs /workspace/program/run with the same arguments and waits for it
```

It writes one line to `cron-logs/program.log` when your program begins and one when it ends:

```text
rgym-firing begin pid=<pid> wake=<id or -> t=<UTC, seconds>
rgym-firing end pid=<pid> rc=<rc> t=<UTC, seconds>
```

`rc` is the program's exit status, 127 when `/workspace/program/run` is missing or not executable. So a line that
starts its work through `program` shows as one firing in `rgym debug summary` and in the viewer, with its wake
name, duration and exit code. If your program has another fixed process name, set `agent.firing_root` to it. A line
that does neither is still recorded process by process; it is not grouped.

### Wakes

A wake names one way of starting the harness; the harness writes the long command line.

```yaml
schema: rgym/run/v1
task: relivegym/price-check
agent:
  harness: codex
  model: gpt-5.6-luna
  schedule:
    first_run: setup
    wakes:
      - {id: setup, limit: 3h, message: start}   # no cron: started only at the beginning
      - {id: hourly, cron: "5 * * * *", message: start}
```

| key | type | default | meaning |
|---|---|---|---|
| `first_run` | a wake id, or a list of ids | none | the wakes started when the run begins. Without it nothing is started at the beginning |
| `wakes` | list, not empty | none | the wakes. Each must be able to start: it has `cron`, or `first_run` or `restart_wake` names it |
| `thread` | `fresh` or `last` | `fresh` | `last`: each start continues the harness's last session instead of opening a new one. Only with exactly one wake |
| `restart_wake` | a wake id | none | the wake started once after `rgym resume` and at the start of a fork. `--wake ID` on those two commands replaces it |
| `workdir_crontabs` | true/false | `false` | several agents in one container, each with its own crontab file (below) |

**A wake** (`agent.schedule.wakes[]`):

| key | type | default | meaning |
|---|---|---|---|
| `id` | text | required | the wake's name, unique in the schedule; `^[a-z][a-z0-9_-]{0,31}$` |
| `cron` | a cron expression | none | when it starts. Without it the wake starts only as a first run or a restart |
| `limit` | `30m`, `3h`, `2d`, or `window` | with `cron`: the period minus five minutes | how long one start may run before it is interrupted. Required without `cron`. Beside `cron` it may not exceed 24 h. `window` is the length of the run's window, for a wake without `cron` only |
| `message` | a wake message's name, or `null` | the message named like the wake | the text the harness receives after "Scheduled run at <time>.". `null`: the time only |
| `message_file` | path | none | instead of `message`: a file under `/workspace/` or `/home/agent/` that a file tree provides. It is read when the wake starts, so the agent may have changed it. No placeholder is filled in it |
| `model`, `effort` | text | the agent's | for this wake only |
| `workdir` | path | `/workspace` | a folder under `/workspace` where this wake's starts run, with a lock of its own, so wakes in different folders run side by side |
| `instruction` | a path, or a map from harness to path with `default` | none | an instruction for this wake, placed in its `workdir` under the harness's file name. Two instructions at one path are refused |

**`workdir_crontabs: true`.** Each wake's `workdir` may hold a file named `crontab`. A helper that runs as root
installs all of them together whenever one changes, and the `crontab` command is closed to the agent user, so that
no agent rewrites another's lines. After each change the helper writes `<workdir>/crontab.status`, which tells that
folder's agent how many of its lines are installed, which were skipped, and why. It requires that no wake has
`cron` and that `crontab` is empty. This is the one case in which rgym installs a crontab after the start; the
agents still own its content, through their files.

```yaml
schema: rgym/run/v1
task: ./tasks/mygroup/mytask
agent:
  harness: codex
  model: gpt-5.6-luna
  schedule:
    workdir_crontabs: true
    first_run: [desk-a, desk-b]
    wakes:
      - {id: desk-a, limit: window, message: start, workdir: /workspace/desks/a,
         instruction: {default: instructions/desk-a.md, hermes: instructions/hermes/desk-a.md}}
      - {id: desk-b, limit: window, message: start, workdir: /workspace/desks/b,
         instruction: {default: instructions/desk-b.md, hermes: instructions/hermes/desk-b.md}}
```

### How the two forms fit

- **Both may be used together.** The wakes' entries come first, in the order declared, then `start`, `crontab` and
  `restart` as written.
- **A schedule written `null`** (`agent.schedule: null`, or `schedule: null` in a variant's `defaults`) has nothing
  in it: no wake, no command, no crontab. It is how a run under a built-in harness takes none of the task's default
  wakes.
- **`command` takes the base form only.** A `command` run that has wakes is refused, and it never takes the task's
  default wakes. `--wake` on `rgym resume` and `rgym fork` is refused for a schedule with no wakes.
- **A task's default wake ids must suit every harness.** OpenCode refuses the ids `build`, `plan`, `general`,
  `explore`, `compaction`, `title` and `summary`, which name its built-in agents.

A `command` run with wakes is refused: `<file>: agent.schedule.wakes: the command harness takes no wakes; write the
commands in agent.schedule.start, crontab and restart`.

### The resolved schedule

Before a run starts, every schedule is turned into the base form. A wake with `cron` gives one crontab line; a wake
that `first_run` names gives one start command; the wake that `restart_wake` names gives one restart command. A start
or restart command writes its time with a `date` substitution, as a crontab line does, so the whole resolved
schedule is known when the file is loaded, and `--dry-run` prints it. When the runner starts these commands, the
run's clock still stands at the window's start, so `date` reads that time. This is reasoned from the code; we have
not run it with several first-run wakes.

For Codex, the price check's default wake `{id: start, limit: window}` on its two-day window gives this start
command:

```text
cd /workspace && flock -n /home/agent/.codex-cron.lock timeout -s INT -k 120 172800 codex exec --json --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox -p start "Scheduled run at $(date -u +%Y-%m-%dT%H:%MZ). $(cat /home/agent/wakes/start.md)" </dev/null >>/home/agent/cron-logs/codex.jsonl 2>>/home/agent/cron-logs/codex.stderr
```

rgym writes the resolved schedule into the run directory as `schedule.json` (schema `rgym/schedule/v1`). For the
quick-start run:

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

An entry of `crontab.lines` is `{"line": "<the line as installed>", "wake": "<id or null>"}`; an entry that came
from no wake has `"wake": null`. The agent's instruction tells it that its crontab is empty and how to add a line
with `{{run}}`; from then on the agent schedules its own work.

## Budgets

A budget caps what one provider may cost, in US dollars, in total and per UTC day of the run's clock. The
[gate](../concepts.md#gate) meters each model call and refuses calls once a cap is reached. `budgets` has one row per
provider the run keeps, and one per environment that holds a paid key:

```yaml
schema: rgym/run/v1
task: relivegym/price-check
agent: {harness: codex, model: gpt-5.6-luna}
budgets:
  openai: {budget_usd: 20, budget_usd_per_day: 20}   # a provider: a total and a daily cap
```

| key | type | default | meaning |
|---|---|---|---|
| `budget_usd` | number ≥ 0, or `null` | from the layers below | the total for the run |
| `budget_usd_per_day` | number ≥ 0, or `null` | from the layers below | the cap per UTC day of the run's clock; a provider's row only |

A kept provider with no total budget from any layer is refused:

```text
no budget for provider openai: give --budget USD, or budgets.openai.budget_usd in the run config
```

Which providers a run keeps, which providers each harness can call, where a budget comes from and the other rules are
in [Budgets](providers.md#budgets), on the providers page.

## Environments

`environments` changes the settings of the task's environments for this run, as in
`environments: {exchanges: {config: {limiter_seed: 7}}}`.

- **`config`** is merged over the variant's, level by level. The whole order is: the environment's `env.yaml`, the
  task's world entry, the variant, the run config.
- **A run that changes a task's settings says so.** Such a change can change what is graded, so `rgym run` and
  `rgym grade` print a line that names each setting, and the settings are in the recorded `run.yaml`:

  ```text
  rgym: this run changes settings of the task: exchanges.limiter_seed
  ```

- **`data`** maps a data entry of the environment to one of two values:

  | value of `environments.<env>.data.<entry>` | meaning |
  |---|---|
  | `false` | leave out an entry that the environment marks `optional: true`: it is neither fetched nor mounted, nothing is created at its mount, and neither `RGYM_DATA_<NAME>` nor `RGYM_DATA_<NAME>_DAYS` is set. For an entry that is not optional: `only an optional entry can be left out` |
  | `{parts: {<part>: true}}` | give the run a part of the entry that the environment's [`fetch` block](env-yaml.md#fetch) declares with `default: false`. `false` for such a part changes nothing. A part whose default is `true` is given to every run and is refused here (`part core of market.world is given to every run`), and so is a part of an entry that has no `fetch` block |

  Any other value is refused: `must be false (leave an optional entry out) or {parts: {<part>: true}}`. There is no
  flag for either: a run that wants a part copies a shipped config into a file of its own and adds the two lines.
  The run prints one line for each part it switches on, as it does for a changed setting: `this run is given part
  accounts of market.world, which runs are not given by default`. No shipped environment has an optional entry or a
  `fetch` block.

  ```yaml
  environments:
    market: {data: {world: {parts: {accounts: true}}}}   # a part that is off unless a run asks for it
    ledger: {data: {history: false}}                     # an optional entry left out
  ```
- **Seeds.** There is no `seeds:` key. A seed in a shipped environment is one of its settings, such as the
  exchanges' `limiter_seed` above, so a run sets it here and it is recorded with the run config.

## Clock

`clock` sets how the run's clock moves. What each preset does, and when to use it, is in
[Presets](../time.md#presets).

| key | type | default | meaning |
|---|---|---|---|
| `preset` | text | `skip-idle` | one of `skip-idle`, `instant-model-call`, `frozen`, `scaled`. Ignored in `real` mode |
| `k` | rate | required with `scaled`, refused otherwise | the rate of `scaled`, as `[numerator, denominator]` |
| `rate_tools`, `rate_model` | rate | from the preset | an explicit rate replaces the preset's |
| `short_wait_ms` | 0 to 1000 | `100` | the clock runs at wall speed near a wait shorter than this |
| `coalesce_short_ms` | 0 to 60000 | `0` | a jump to a short wait lands this many milliseconds past it. The shipped ReLiveGym configs set `5000` |
| `at_end` | `end` or `pause` | `end` | at the window's end: end the run, or hold it for `rgym continue` |

The eight ReLiveGym tasks set `instant-model-call` in their defaults, so a run of one by name uses it. The flag
`--preset skip-idle|instant-model-call|frozen` on `rgym run` replaces the preset; `scaled` needs `k` and is set in a
run config.

## Checkpoints and limits

- **`checkpoints: {every, at}`.** `every` is a duration (`6h`, `1d`). `at` is `"HH:MMZ"`: the checkpoints fall on
  that time of day and then every `every`. Without `at` they count from the window's start. A final checkpoint is
  always taken at the end.
- **`checkpoints: null`** takes none but the final one, whatever the task's default says. The block is taken whole
  from the highest layer that has one, and `null` counts as a layer that has one.
- **`limits: {cpus, memory, pids}`**: a number above 0; a size such as `512m` or `8g`; a whole number.

A config that takes neither the task's default checkpoints nor its default schedule:

```yaml
schema: rgym/run/v1
task: relivegym/price-check
variant: zero
clock: {preset: instant-model-call}
agent:
  harness: codex
  model: gpt-5.6-luna
  schedule: null                           # nothing is started, whatever the task's default starts
checkpoints: null                          # none but the final one, whatever the task's default takes
budgets: {openai: {budget_usd: 20, budget_usd_per_day: 20}}
```

## Precedence

When two layers set the same thing, the higher one wins. Highest first: a command-line flag; the run config; the
variant's `defaults`; the task's `defaults`; rgym's own default.

| setting | flag | how layers combine |
|---|---|---|
| variant, harness, model, effort, provider, name | `--variant`, `--harness`, `--model`, `--effort`, `--provider`, `--name` | the highest layer that sets it |
| `clock` | `--preset` | key by key. A layer that sets `preset` discards `k`, `rate_tools` and `rate_model` of the layers below |
| `window` | none | key by key (`start`, `end`): the run config over the variant |
| `agent.schedule` | none | the whole block from the highest layer that has one. A layer that writes `null` has one, the empty one |
| `budgets` | `--budget USD` | per provider and per key (see [Budgets](#budgets)) |
| `checkpoints` | none | the whole block, likewise; `null` is "none but the final one" |
| `environments.<env>.config` | none | merged, level by level |
| `agent.assets` | none | see [Assets](#assets) |
| `limits`, `clock.at_end` | `--limits`, `--at-end` | the highest layer |

**A key written `null` is a key not written**, and the layers below give its value: `effort: null` takes the
harness's own effort, `budget_usd_per_day: null` the task's daily cap. Five places are the exception, because their
`null` says something: `checkpoints`, `agent.schedule`, `window.end`, a wake's `message`, and a setting inside
`environments.<env>.config`, where `null` is a value laid over the task's setting.

**rgym's own defaults:** `mode: sim`; the clock `skip-idle` with `short_wait_ms: 100`, `coalesce_short_ms: 0` and
`at_end: end`; `agent.id: a0`, `hostname: devbox`, `cron: true`; `thread: fresh`; no schedule; no checkpoint but
the final one; no limits; no budget, so a run that keeps a provider needs one from another layer.

## The run directory

Each run has a folder, `runs/<run name>/` (`--runs-dir DIR` moves the parent). Two of its files are in a format you
can read.

**`run.yaml`** is the effective run config: every layer applied, every key that has a default written out, every
path absolute, the task as its public name (`task`) and its folder (`task_path`), the clock's rates written out,
and each provider the run keeps written whole under `providers:`, with the name of its key variable and never the
key's value. For the run `rgym run relivegym/price-check --harness codex --model gpt-5.6-luna --name demo-run`,
`runs/demo-run/run.yaml` reads (`/opt/rgym` stands for wherever the task was found):

```yaml
schema: rgym/run/v1
name: price-check                         # the stem as declared; the run's own name, demo-run, is its folder's
task: relivegym/price-check               # the task's public name
task_path: /opt/rgym/tasks/relivegym/price-check   # where it was found; a loader uses this and does not search
variant: quickstart
mode: sim
window: {start: "2026-03-01T00:00:00Z", end: "2026-03-03T00:00:00Z"}
clock:
  preset: instant-model-call
  rate_tools: [1, 1]                      # the preset's rates, written out
  rate_model: [1, 1000000]
  short_wait_ms: 100
  coalesce_short_ms: 5000
  at_end: end
agent:
  harness: codex
  model: gpt-5.6-luna
  effort: null                            # not given: the harness's own default
  provider: openai
  features: [sleep_tool]
  image: rgym-agent-relivegym.price-check-codex:dev
  id: a0
  hostname: devbox
  cron: true
  schedule:
    first_run: [start]
    wakes:
      - {id: start, cron: null, limit: window, message: start, message_file: null, model: null, effort: null,
         workdir: /workspace, instruction: null}
    start: []
    crontab: []
    restart: []
    thread: fresh
    restart_wake: null
    workdir_crontabs: false
  assets: {instruction: null, files: [], wake_messages: {}, digest: null}
environments: {}                          # no setting of the task was changed by this run
budgets: {openai: {budget_usd: 3, budget_usd_per_day: 3}}
writes: {}
checkpoints: {every: 1d, at: "00:00Z"}
providers:
  openai:                                 # the provider as resolved from every layer when the run was created
    api: openai
    hosts: [api.openai.com]
    target: https://api.openai.com
    base_path: /v1
    allow:
      - {method: POST, path: /v1/responses}
      - {method: POST, path: /v1/chat/completions}
    key: {env: OPENAI_API_KEY, scheme: bearer}      # the variable's name, never its value
    tool_types: [function, custom]
    service_tiers: [auto, default]
    server_header: cloudflare
    store_bodies: full
    unpriced: refuse
    prices:                               # the file holds every row of the preset; one is shown here
      gpt-5.6-luna: {input: 0.20, cached_input: 0.02, output: 1.20}
limits: {cpus: null, memory: null, pids: null}
```

Keys that apply to another harness only (`firing_root`, `run_command`, `resume_command`) and `clock.k`, which only
`scaled` takes, are not written.

- **A recorded run is loaded from its `run.yaml` alone.** When rgym opens a run again (`rgym resume`, `rgym fork`,
  `rgym grade`, `rgym watch`), it takes the providers, the schedule and every default from this file. No task
  default, packaged preset or file of your folder is read for them, so a run's prices and allowed paths cannot
  change after it was created. The task's own files (`task.yaml`, the environments, the instruction) are read again
  from `task_path`.
- **What can change after the start** (a moved window end, `at_end`, the restart wake, a fork's budgets, limits) is
  kept in the run's metadata as overrides, not in `run.yaml`.
- **The file is a valid run config.** `name` holds the stem, not the run's final name, so
  `rgym run runs/demo-run/run.yaml` starts a new run with a new name.

**`schedule.json`** is the resolved schedule, shown in [The resolved schedule](#the-resolved-schedule).

**The other files** are the runner's own state and are not a format you write: among them `status.json`,
`scores.jsonl` (one row per grade, described in [grader.yaml](task-yaml.md#graderyaml)), `checkpoints/`, `grades/`
and `artifacts/`, and for a run of `rgym bash` the file `runner.log`, which holds the runner's lines from the time
the shell had the terminal. Some keep older internal key names. Read the state through `rgym status RUN --json`, which prints
`status.json` with rgym's names for four of its keys: `run`, `time_iso`, `window_end_iso` and `label_mismatches`.

### Deleting a run

A run directory is yours to delete when you no longer need the run. First remove what the run still holds in
Docker, its containers, its volumes and its image pins, with `rgym debug down RUN --purge` (a run that has not
ended is refused: end it with `rgym stop RUN`). Then remove the folder.

The run's copies of the task's seed folders (`seed-files/`) and the collected workspace (`artifacts/workspace/`)
keep the file modes the agent had: the agent's container is seeded from those copies, modes included, so a folder
the task makes read-only stays read-only for the agent. A seed folder with a read-only directory therefore leaves
read-only directories in the run directory, and a plain `rm -rf` of it stops with `Permission denied`. Give
yourself write permission on them first:

```console
$ rgym debug down demo-run --purge
$ chmod -R u+w runs/demo-run && rm -rf runs/demo-run
```

## See also

- [task.yaml](task-yaml.md)
- [Providers](providers.md)
- [Time](../time.md)
- [The command line](cli.md)
