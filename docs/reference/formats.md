# File formats: common rules

This page lists the files rgym reads and writes, and the rules that hold for all of them: the schema line, times,
paths, and how a file that does not load is reported. Read [Concepts](../concepts.md) first for the words; each
format has its own reference page, linked from the table below.

## The formats

rgym reads six kinds of file. Each starts with a `schema:` line that says which format it is.

| file | schema line | declares | reference |
|---|---|---|---|
| `env.yaml` | `schema: rgym/env/v1` | one [environment](../concepts.md#environment) | [env.yaml](env-yaml.md) |
| `task.yaml` | `schema: rgym/task/v1` | a [task](../concepts.md#task), with its world in a `world:` section | [task.yaml](task-yaml.md) |
| `world.yaml` | `schema: rgym/world/v1` | a world with no task, for `rgym bash --world` | [world.yaml](task-yaml.md#worldyaml) |
| a run config (any name ending in `.yaml`) | `schema: rgym/run/v1` | one [run](../concepts.md#run) | [The run config](run-config.md) |
| a provider file | `schema: rgym/provider/v1` | one model provider | [Providers](providers.md#the-provider-file) |
| `grader/grader.yaml` | `schema: rgym/grader/v1` | the truth data a task's grader mounts | [grader.yaml](task-yaml.md#graderyaml) |

Which of them you write depends on what you do. To run a shipped task you need none: `rgym run` takes a task's name
and a few flags. The first file most people write is a run config. You write `task.yaml`, `world.yaml` and
`env.yaml` when you build a task or an environment of your own, and a provider file only to add a price or your own
endpoint.

rgym also writes two files into every run directory, `runs/<run name>/`. You read them; you do not write them.

| file | schema | holds |
|---|---|---|
| `run.yaml` | `rgym/run/v1` | the effective run config: every layer applied and every default written out. It is itself a valid run config |
| `schedule.json` | `rgym/schedule/v1` | the resolved schedule: the crontab as installed and every start and restart command |

Both are described in [The run directory](run-config.md#the-run-directory).

## Common rules

1. **YAML.** Every file is YAML as a safe loader reads it (PyYAML's `safe_load`), in UTF-8.
2. **The schema line is required.** A file without one is refused, whatever else it holds. A file whose version is
   newer than your rgym reads is refused too (see [Schema versions](#schema-versions)).
3. **An unknown key is an error.** The message names the key, its level, the file, and the keys that level accepts.
4. **Every problem is reported at once.** One load lists every problem it finds, in file order, so you fix a file
   in one pass.
5. **Times** are RFC 3339 with an offset: `"2026-03-01T00:00:00Z"` or `"2026-03-01T00:00Z"`. A date alone, such as
   `2026-03-01`, is refused, in a window and in a span alike. Every end is exclusive: a window that ends at
   `2026-03-03T00:00:00Z` does not include that instant. rgym writes times back in UTC with `Z`.
6. **Durations** are a whole number and a unit: `30m`, `3h`, `2d`. `checkpoints.every` also takes seconds, `s`.
7. **A rate** is a pair `[numerator, denominator]`: seconds on the run's clock per second of wall time. `[1, 1]` is
   wall speed.
8. **Paths.** A relative path is read against the folder of the file that holds it: the task's folder for
   `task.yaml`, the run config's folder for a run config. An absolute path is taken as given. There are two
   exceptions:
   - **`task:` in a run config.** A path written `"task:wakes/start.md"` is read against the folder of the run's
     task. This is how a run config kept outside a task names one of the task's files.
   - **A data manifest** is read against the environment's folder, also when a task's world entry names it.
9. **Names** are lower case and follow fixed patterns, listed in [Name patterns](names.md#name-patterns).

### Words that look alike

| word | where | meaning |
|---|---|---|
| `start` | `window.start` | the first instant of the run's window |
| `start` | `agent.schedule.start` | the list of commands started when the run begins |
| `start` | a wake, and a wake message, of the 8 tasks in the ReLiveGym paper | the name of their one wake at the beginning of a run |
| resume | `rgym resume RUN` | bring a stopped run back and attach the runner to it |
| continue | `rgym continue RUN` | let a paused run go on |
| `{{resume}}`, `resume_command` | the agent's instruction | the command with which an agent continues its harness's last session |
| config | `config:` in `env.yaml`, a world entry, a variant or a run config | an environment's settings |
| run config | a file; `--config NAME` | the declaration of a run |
| run facts file | `assets.run_file` | a JSON file of the run's facts, written for the agent |
| world | `world:` in `task.yaml`; a `world.yaml`; `world_file:` in a run config | the set of environments. The folder `worlds/` holds environments grouped by data family |

## Schema versions

The schema line has the shape `rgym/<format>/v<version>`. This release reads version 1 of each format:
`rgym/env/v1`, `rgym/task/v1`, `rgym/world/v1`, `rgym/run/v1`, `rgym/provider/v1` and `rgym/grader/v1`. A file of
a later version may use keys that yours does not know, so it is refused with a message that says what to
install. `<file>` stands for the path of the file at fault.

| case | message |
|---|---|
| no schema line | `<file>: schema: is required (rgym/task/v1)` |
| another format's line | `<file>: schema rgym/env/v1 is an environment file; a task file says rgym/task/v1` |
| a newer version, in a file of yours or of rgym | `<file>: schema rgym/task/v2 is newer than this rgym reads (rgym/task/v1, rgym 0.1.2). Upgrade rgym: pip install --upgrade "git+https://github.com/SaharaLabsAI/ReLiveGym"` |
| a newer version, in a file from a [content package](names.md#content-packages) | `<file>: schema rgym/task/v2 is newer than this rgym reads (rgym/task/v1, rgym 0.1.2). The file is from acme-worlds 0.2.0. Upgrade rgym, or install the acme-worlds release for rgym 0.1.2` |

In the upgrade line, `<tag>` is the release you upgrade to; releases are tags of the git repository. rgym is not
published on PyPI. Install it from the git URL above. `acme-worlds` is a made-up package name.

## Messages

A message about a file names the file in a header line, then one problem per line: the place in the file, written
with the keys you wrote, what is wrong, and what is accepted.

```console
$ rgym run ./tasks/mygroup/mytask --harness codex --model gpt-5.6-luna --dry-run
rgym: tasks/mygroup/mytask/task.yaml does not load:
  - world.environments.exchanges: unknown key env (known: use, hosts, config, writes, capture, budget_usd, data, span)
  - variants.s001.window.end: must be later than window.start
$ echo $?
2
```

- **Exit code 2** means the input is wrong: a file that does not load, an unknown name, or flags that do not go
  together. Every exit code is in [The command line](cli.md#conventions).
- **An unknown key gets no other hint.** rgym keeps no table of older key names: the list of accepted keys is the
  hint.
- **A path that does not exist** is reported with the folder it was read against:
  `<file>: agent.assets.files[0]: ./my_agent does not exist (read against tasks/relivegym/price-check/configs)`.
- **Warnings do not stop a run.** rgym prints a line and goes on for: a placeholder that looks like a misspelt one,
  or one left as written in a wake message; a model with no price that is let through unmetered; an `agent.image`
  used in place of the derived image; providers left out, because their key is not set or because the harness
  cannot call them; a name in the current folder that hides one of rgym's; settings of the task that the run
  changes; and a part of a data entry that the run switches on.

Example warnings:

```text
rgym: environment web comes from ./envs/web, not from rgym
rgym: this run changes settings of the task: exchanges.limiter_seed
```

**What is checked when.** A file's own shape is checked when it is loaded. Rules across files (that no two
environments share a host, that a world has one default environment, budgets, providers) are checked when a run is
built from the files. Keys, budgets, a missing harness image and the window against the environments' spans are
checked before rgym lists what is missing, so a run that would be refused never asks to fetch or build; the data
itself is checked when the run is created. So a file can load and the run still be refused, for example when its
window leaves an environment's span.

The messages for each refused case are in the key references and in [Refusals](cli.md#refusals).

## Check a file without starting anything

Three commands check files with no Docker and no data.

```console
$ rgym run relivegym/price-check --config quickstart --dry-run
$ rgym tasks show relivegym/price-check
$ rgym envs show relivegym/exchanges
```

- `rgym run … --dry-run` builds the effective run config from every layer, prints it with the resolved schedule,
  and exits. A missing key is a warning there, not a refusal. It works the same with a file of yours:
  `rgym run ./my-run.yaml --dry-run`.
- `rgym tasks show TASK` prints the task as rgym loads it: environments, variants with their windows, defaults, the
  shipped configs with the command that runs each, and the grader.
- `rgym envs show ENV` prints an `env.yaml` as loaded, with its span and feeds.

All three load every file they touch, so a file that does not load gives the message above and exit code 2.

## See also

- [task.yaml](task-yaml.md)
- [env.yaml](env-yaml.md)
- [The run config](run-config.md)
- [The command line](cli.md)
