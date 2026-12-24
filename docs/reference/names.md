# Names

This page explains how you refer to a task, an environment or a harness, where rgym looks for a name, how a separate
package adds names of its own, and how images are tagged. Read [concepts](../concepts.md) first for the words
task, environment, world and harness.

## Tasks

A task's name is `<group>/<name>`. The eight tasks of the ReLiveGym paper (<TO FILL: the paper's citation>) are in
the group `relivegym`, each in the folder `tasks/relivegym/<name>/` of rgym:

| the paper's name | rgym name |
|---|---|
| market price check | `relivegym/price-check` |
| web broker ops | `relivegym/broker-ops` |
| web filing tracking | `relivegym/filing-tracking` |
| popularity prediction | `relivegym/popularity-prediction` |
| daily digest | `relivegym/daily-digest` |
| breakout news detection | `relivegym/breakout-news` |
| forecast portfolio | `relivegym/forecast-portfolio` |
| resolution detection | `relivegym/resolution-detection` |

The probe tasks check the framework and the harnesses rather than an agent's skill
([the probes](../tasks.md#the-probes)):

| name | what it is |
|---|---|
| `probes/time-smoke` | a scripted mock model sleeps and reads the date; the framework's own tests use it |
| `probes/time` | a real harness's waits against the run's clock |
| `probes/browser` | a browser in the agent's container |
| `probes/codex-time` | Codex's own timers |

The differential probe, which compares a run in `real` mode with one in `sim` mode, is no task of its own: it is
`rgym debug probe REAL.yaml SIM.yaml` ([the command line](cli.md#rgym-debug)).

The example world is `examples/garden`, for `rgym bash --world` and a run config's `world_file`: a `world.yaml` with
two environments, its own `garden` and the default environment `web`. The garden is a toy with made-up rules and no
data ([writing an environment](../writing-an-environment.md#the-garden)).

## Environments

| name | folder | what they are |
|---|---|---|
| `web`, `packages`, `code`, `search`, `usage` | `envs/<name>/` | the utility environments; `web` is the default environment |
| `relivegym/newswire`, `relivegym/reddit`, `relivegym/exchanges`, `relivegym/edgar` | `worlds/relivegym/<name>/` | the ReLiveGym environments, which tasks share |
| `markets`, `forecasts`, `questions`, `pricedesk`, `portfolio`, `broker`, `echo`, `formsite` | `tasks/<group>/<task>/envs/<name>/` | a task's own environments; the task refers to each as `./envs/<name>` |
| `garden` | `examples/garden/envs/garden/` | the example's environment |

**One name in three places.** An environment's folder name, the `name` in its `env.yaml`, and its key in a world's
`environments` are the same. An `env.yaml` whose `name` differs from its folder's name is refused, and so is a world
entry whose key differs from the environment's name ([refusals](cli.md#refusals)).

**What carries an environment's name,** and so what you must change when you rename one:

- its folder, and `name` in its `env.yaml`;
- its key in a task's `world.environments`, and the same key in a variant's or a run config's `environments`;
- `env` in each commitment on it;
- a value in `assets.run_file.config` that reads one of its settings (`<environment>.<config key>`);
- `env` in the task's `grader/grader.yaml`;
- a `budgets` row, when the environment holds a paid key;
- the host variable of each of its data entries, `RGYM_DATA_<ENV>_<NAME>`: the environment's name and the entry's
  name in upper case, a dash written as an underscore;
- the folder of its state in a run record;
- its image tag, when it has its own Dockerfile ([images](#images)).

**What does not carry it:** the hosts the environment answers, the names and mounts of its data entries, and the ids
its code writes into a run record.

## Harnesses

| name | what it runs |
|---|---|
| `codex` | OpenAI's Codex |
| `claude-code` | Anthropic's Claude Code. The name has a dash; its instruction file is `/workspace/CLAUDE.md` |
| `opencode` | OpenCode |
| `hermes` | Hermes |
| `command` | your own program, started by the schedule you write; or nothing at all, as in `rgym bash` |

`command` takes a schedule in the base form only (`start`, `crontab`, `restart`), runs in an image built from the
agent base, and takes no features, effort or wakes ([your own agent](../your-own-agent.md#the-command-harness)).
Harnesses added by entry point are not in this release.

## Content packages

A **content package** is a Python distribution that adds tasks, environments and data entries to rgym without any
change to rgym. It registers folders under three entry-point groups: `rgym.envs`, `rgym.tasks` and `rgym.datasets`.
Every name it adds carries the entry point's name as a prefix: a package whose entry points are named `acme` adds
the task `acme/orders` and the environment `acme/ledger`.

A package's `pyproject.toml` names one folder per group, and its module says where each folder is:

```toml
[project]
name = "acme-content"
version = "1.0.0"

[project.entry-points."rgym.envs"]
acme = "acme_content:ENVS_DIR"
[project.entry-points."rgym.tasks"]
acme = "acme_content:TASKS_DIR"
[project.entry-points."rgym.datasets"]
acme = "acme_content:DATASETS_DIR"
```

```python
# acme_content/__init__.py
from pathlib import Path

RGYM_VERSIONS = ">=0.1.0,<0.2.0"        # the rgym versions this package works with
_HERE = Path(__file__).resolve().parent
ENVS_DIR = _HERE / "envs"               # envs/<name>/env.yaml      -> the environment acme/<name>
TASKS_DIR = _HERE / "tasks"             # tasks/<name>/task.yaml    -> the task acme/<name>
DATASETS_DIR = _HERE / "datasets"       # datasets/registry.yaml    -> the package's data registry
```

- **An entry point's value** is `module:attribute`. rgym imports the module and reads the attribute, which must be
  the absolute path of a folder on disk, as text or as a `pathlib.Path`. A package registers one, two or all three
  groups. The folders must be installed as files: rgym mounts them into containers and builds images from them, so
  the package's build must carry them as package data, hidden files and file modes included.
- **Name the attributes so that no folder of the package has the same name,** as `TASKS_DIR` above, not `tasks`.
  Python imports a folder that holds no `__init__.py` as a namespace module whenever some code asks for it (a test
  runner that collects the package, a tool that walks its modules), and then sets the package's attribute of the
  folder's name to that module, in place of the path. rgym takes such a module as the folder it stands for when
  the module spans exactly one folder, and refuses any other module.
- **The folders are the package's own.** Each folder lies inside the package: inside `acme_content/` above (for a
  module in a package of several levels, the outermost one; for a single-file module, the folder the file is in).
  A folder outside the package, or one of rgym's own `tasks/`, `envs/` and `worlds/`, is refused. A package that
  uses two prefixes gives each prefix folders of its own: one folder under two prefixes is refused for both.
- **The data registry.** The folder of the `rgym.datasets` entry point is named `datasets` and holds
  `registry.yaml` ([data](../data.md)). The manifests and the recipes its entries name are found under the folder
  that holds the datasets folder, `acme_content/` above. Artifact names carry no prefix. A package whose
  `registry.yaml` does not load is refused with the file's problem, so that the data of rgym and of other packages
  is still found.
- **Refused prefixes.** A prefix that rgym uses itself (`relivegym`, `probes`, `examples`, or the name of a utility
  environment) is refused. Two installed packages that register one prefix are both refused, with a message that
  names both. A package whose module does not import, whatever it raises, is refused too. Nothing is found under a
  refused prefix, and a name under it is refused with the reason; names of rgym and of other packages are found as
  before. `rgym tasks list` and `rgym envs list` print one line for each refused prefix, with the reason:
  `rgym: not listed: content package acme-content 1.0.0 (prefix acme) is not loaded: …`.
- **rgym versions.** A package states the range of rgym versions it works with, and rgym checks that range when it
  loads the package; a mismatch is refused with a message that names both versions. The range is written in the
  module its entry points name, as the text `RGYM_VERSIONS`: clauses joined by commas, each an operator (`>=`, `>`,
  `<=`, `<`, `==`, `!=`) and a version of one to four numbers. Only release numbers are compared, so the
  development version `0.1.0.dev0` counts as `0.1.0`. A module without `RGYM_VERSIONS` is taken to work with every
  version. The range is not a pip dependency. Do not list rgym under `dependencies`: rgym is not published on PyPI,
  so pip would look the name up there.
- **Install** a package with pip from its own git repository, at a tag, after rgym:

  ```console
  $ pip install "git+https://github.com/SaharaLabsAI/ReLiveGym@v0.1.0"
  $ pip install "git+https://git.example.org/acme/acme-content@v1.0.0"
  ```

- **Trust.** A content package is code you chose to install. Its environments run in containers behind the gate,
  like rgym's own, but its entry-point module is imported on your machine when rgym loads it. Install packages you
  trust, as you would any Python package.
- **When a package is loaded.** rgym reads the prefixes from the installed packages' metadata, which runs none of
  their code. A package's module is imported the first time the package is needed: when a name under its prefix is
  looked up, when a path leads into the package, when names are listed (`rgym tasks list`, `rgym envs list`, and
  the names offered for one that is not found), when `rgym data status` with no name or `rgym debug data gc` reads
  the data that every environment, task and grader declares, and, for a package with a data registry, when a data
  entry is looked up (artifact names carry no prefix, so every package's registry is read). A task of rgym's own or
  of your own folder that declares no data imports no package, and neither does `rgym harnesses list` or `rgym
  harnesses show`: the harnesses are rgym's own.

## Order of discovery

### A path or a name

One rule holds in `use:`, in a run config's `task:` and `world_file:`, and on the command line: a value that starts
with `./`, `../` or `/` is a **path** and is used as given; anything else is a **name** and is looked up. The command
line adds one case: an argument of `rgym run` that ends in `.yaml` or `.yml` is a run config file, whatever it starts
with.

```yaml
schema: rgym/world/v1
environments:
  garden: {use: ./envs/garden}    # a path, read against this file's folder
  web:    {use: web}              # a name, looked up as below
```

### Where a name is looked for

1. **The current folder:** `./tasks/`, `./envs/`, `./worlds/`, `./examples/`, `./datasets/`.
2. **Installed content packages,** by prefix.
3. **The set shipped inside rgym.**

The first match wins. A world's name, such as `examples/garden`, is looked for in the current folder and in rgym's
own set only: content packages give no example worlds. When a name found in the current folder also exists further
down, rgym prints one line, so
that a folder in your project never replaces one of rgym's environments without notice:

```text
rgym: environment web comes from ./envs/web, not from rgym
```

`rgym tasks list` and `rgym envs list` show such a folder with what it hides: `./envs/web (hides rgym's)`.

A folder that hides a name has that name, and so the image tag of the folder it hides ([images](#images)): your
`./worlds/acme/ledger` and the package's `acme/ledger` are both built as `rgym-world-acme-ledger:dev`. On one
machine the two therefore share one image, the one built last. Build again when you go from one to the other, or
give your copy a name of its own.

**How a folder gives names.** The folder `worlds/` holds single environments that any task can use, despite its
name; the first part of their names, `relivegym` in `relivegym/exchanges`, is their **family**, the source of their
data. A task's group, an environment's family and a content package's prefix are all the first part of a name.

| root | layout | name |
|---|---|---|
| `tasks/` | `tasks/<group>/<name>/task.yaml` | `<group>/<name>` |
| `tasks/` | `tasks/<name>/task.yaml` | `<name>` |
| `envs/` | `envs/<name>/env.yaml` | `<name>` |
| `worlds/` | `worlds/<family>/<name>/env.yaml` | `<family>/<name>` |
| `examples/` | `examples/<name>/world.yaml` | `examples/<name>`, for `rgym bash --world` |
| a package's tasks folder, entry point `p` | `<name>/task.yaml` | `p/<name>` |
| a package's environments folder, entry point `p` | `<name>/env.yaml` | `p/<name>` |

So a task of your own at `./tasks/mygroup/mytask/task.yaml` is `mygroup/mytask` when you run rgym from the folder
that holds `tasks/`, and `./tasks/mygroup/mytask` from anywhere. `rgym tasks list` and `rgym envs list` show where
each name comes from: `rgym`, a content package with its version, or the folder's path from the current folder
([listing](cli.md#listing)). A task's own environments (`tasks/<group>/<task>/envs/<name>/`) are not listed: they
have no name, and `rgym envs show ./tasks/<group>/<task>/envs/<name>` shows one by its path.

## Images

A task's **tag name** is its public name with the slash written as a period: `relivegym.price-check`. A task given by
a path takes its tag name from the path: `…/tasks/<group>/<name>` gives `<group>.<name>`, any other path `<name>`.
A path that leads into the tasks folder of an installed content package is that package's task, with its prefix.

| image | tag |
|---|---|
| the core image | `rgym-core` |
| the agent base image | `rgym-agent-base` |
| a built-in harness | `rgym-agent-<harness>`: `rgym-agent-codex`, `rgym-agent-claude-code`, `rgym-agent-opencode`, `rgym-agent-hermes` |
| a task's layer on a harness | `rgym-agent-<task tag>-<harness>`: `rgym-agent-relivegym.price-check-codex` |
| a task's layer on the agent base, for `command` | `rgym-agent-<task tag>-command` |
| an environment with its own Dockerfile | `rgym-world-<family>-<name>` when it has a family or a package prefix, else `rgym-env-<task tag>-<name>` |
| a grader | `rgym-grader-<task tag>` |

- **Local tags** end in `:dev`: `rgym build` makes `rgym-core:dev` ([rgym build](cli.md#rgym-build)).
- **A run uses the local tags only.** rgym 0.1.0 builds every image on your machine and pulls none.
- **Published images** live under `ghcr.io/saharalabsai`, such as `ghcr.io/saharalabsai/rgym-core`, tagged with the
  rgym version. The images published at `v0.1.0`: <TO FILL: the images published at the tag>. `rgym doctor` says
  whether this install has matching published images; nothing in 0.1.0 uses them.
- **The agent's image of a run** is `agent.image` when the run config gives one. Otherwise it is the task's layer on
  the harness when the task has `agent/Dockerfile`, else the harness's image. Under `command` it is the task's layer
  on the agent base, else the agent base.
- **An environment reached by a path** takes the name, and so the tag, that discovery gives its folder. A folder
  that discovery does not list is tagged `rgym-env-<task tag>-<name>`.

## Name patterns

Names are lower case, except a variant's.

| name of | pattern |
|---|---|
| an environment (the last part) | `^[a-z][a-z0-9-]{0,19}$` |
| a task or an example (the last part) | `^[a-z][a-z0-9]*(-[a-z0-9]+)*$`, at most 32 characters: words joined by single dashes |
| a group, a family, a content package's prefix | `^[a-z][a-z0-9]{0,19}$` |
| a provider, a commitment, a wake, a wake message, a data entry | `^[a-z][a-z0-9_-]{0,31}$` |
| a variant | `^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$` |
| a run | `^[a-z0-9][a-z0-9-]{0,39}$` |

A task's name holds no period, so two different tasks never share a tag name.

**How a run is named.** By default a run is named `<stem>-<YYYYMMDD>-<HHMM>`, with the wall-clock date and time at
which the run is created, in UTC. The stem is the run config's `name`, else the task's name without its group: a run of
`relivegym/price-check` is named `price-check-<YYYYMMDD>-<HHMM>`. A stem longer than 22 characters is cut, so that
the name stays within 40 characters. If a folder of that name exists in the runs folder, `-2`, `-3` and so on are
added. `--name NAME` gives the whole name instead, as in `--name demo-run`.

## See also

- [The command line](cli.md): the commands that take these names.
- [task.yaml](task-yaml.md): how a task names its environments and providers.
- [Writing an environment](../writing-an-environment.md): a new environment from folder to world.
- [Tasks](../tasks.md): what each task measures.
