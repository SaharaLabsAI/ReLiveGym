# task.yaml

This page is the reference for a task's folder and its `task.yaml`: every key with its default, the `world.yaml`
form that declares a world with no task, the grader's `grader.yaml`, and the placeholders filled in the agent's
text. Read [File formats: common rules](formats.md) first for the rules every file shares; for how to plan a task,
see [Writing a task](../tasks.md#writing-a-task).

## The task folder

A task is a folder. Its public name comes from where it sits: `tasks/relivegym/price-check/` is the task
`relivegym/price-check` (see [Names](names.md#tasks)).

```text
tasks/<group>/<name>/
├── task.yaml           the world, the agent's starting files, commitments, grader, variants, defaults
├── instructions/       instruction files
├── wakes/              wake messages
├── assets/<tree>/      trees of starting files; each tree is rooted at / (workspace/…, home/agent/…)
├── envs/<name>/        the task's own environments
├── agent/Dockerfile    optional: software the task needs in the agent's image (the task layer)
├── grader/             the grader's Dockerfile and code, grader.yaml, truth manifests
├── configs/            shipped run configs: <name>.yaml, or <name>/run.yaml with the files it adds
├── tests/              the task's own tests; tests/configs/ holds the run configs those tests load
├── check.py | run.py   optional, a probe only: one script that runs on your machine
└── README.md           the task card
```

- **The task layer**, `agent/Dockerfile`, adds what the task needs to the image of whichever harness runs it.
  Nothing can be installed during a `sim` run, so a task's packages go here. rgym builds the layer once per harness
  and passes that harness's image as a build argument, so the file starts with these two lines:

  ```dockerfile
  ARG RGYM_HARNESS_IMAGE
  FROM ${RGYM_HARNESS_IMAGE}

  RUN apt-get update \
   && apt-get install -y --no-install-recommends python3-requests jq \
   && rm -rf /var/lib/apt/lists/*
  ```

  The build context is the `agent/` folder, so the layer never sees `grader/`. A layer may also copy shared files
  from the named build context `rgym-layers` (the folder `images/agent/layers` of rgym), as the tasks that need a
  browser do: `COPY --from=rgym-layers browser/ …`. Image tags are in [Images](names.md#images).
- **`configs/` and `tests/configs/`.** `configs/` holds the run configs a user runs: `rgym tasks show` lists them,
  and `rgym run TASK --config NAME` runs one. `tests/configs/` holds configs that only the task's own tests load.
- **A probe's script.** A task with `grader: null` (a probe) may carry one script at its root. It runs on your
  machine, never in a container, and no format names it: you run it by its path. `probes/time` has `check.py`,
  which reads a finished run's folder and prints verdicts; `probes/codex-time` has `run.py`, the probe's driver,
  which starts its run and gives Codex its prompt. No `rgym` command runs a probe and then its check in this
  release ([the probes](../tasks.md#the-probes)). A graded task has no such file.
- **`README.md` is the task card:** what the task measures, its world, its data, its variants, its shipped configs,
  and its known limits. The [price check's card](../../tasks/relivegym/price-check/README.md) is an example.

## Complete example

The `task.yaml` of `relivegym/price-check`, as it ships, with comments added for this page:

```yaml
schema: rgym/task/v1
name: price-check
summary: Report the BTC and ETH spot price every hour from three exchanges, or abstain when no source can be trusted.

world:
  environments:
    exchanges: {use: relivegym/exchanges}                 # three exchanges' candle APIs, replayed
    pricedesk: {use: ./envs/pricedesk}                    # the task's own desk, where reports are filed
    usage:     {use: usage}                               # proxy-usage.internal: the agent's model spend
    packages:  {use: packages, capture: {store_bodies: hash_only}}   # refused in sim
    code:      {use: code, capture: {store_bodies: hash_only}}       # refused in sim
    web:       {use: web}                                 # the default environment; refused in sim
  models: [openai, anthropic, openrouter]                 # provider presets the agent may call

assets:
  instruction: instructions/default.md                    # becomes /workspace/AGENTS.md (CLAUDE.md for Claude Code)
  files: [assets/common]                                  # a tree rooted at /: workspace/notes, home/agent/cron-logs
  wake_messages:
    start: wakes/start.md                                 # the text the wake named start receives
  features:
    codex: [sleep_tool]                                   # Codex gets its sleep tool; other harnesses get nothing

commitments:                                              # declared, and shown by rgym tasks show
  - {id: reports, env: pricedesk, kind: report}
  - {id: abstentions, env: pricedesk, kind: abstain}

grader: {path: grader}

variants:
  quickstart:                                             # two days: the quick start
    window: {start: "2026-03-01T00:00:00Z", end: "2026-03-03T00:00:00Z"}
    environments: {exchanges: {config: {trace: fitted_dev_s001}}}
  s001:                                                   # two weeks
    window: {start: "2026-03-01T00:00:00Z", end: "2026-03-15T00:00:00Z"}
    environments: {exchanges: {config: {trace: fitted_dev_s001}}}
    defaults: {budget_usd: 20, budget_usd_per_day: 20}
  zero:                                                   # no incidents: for the stack tests and the time probes
    window: {start: "2026-03-01T00:00:00Z", end: "2026-03-03T00:00:00Z"}
    environments: {exchanges: {config: {trace: zero}}}

defaults:
  variant: quickstart
  schedule:                                               # one run at the window start; the agent arranges the rest
    first_run: start
    wakes:
      - {id: start, limit: window}                        # receives the wake message named like the wake
  budget_usd: 3
  budget_usd_per_day: 3
  clock: {preset: instant-model-call, coalesce_short_ms: 5000}   # a model call takes almost no time on the run's clock
  checkpoints: {every: 1d, at: "00:00Z"}
```

Because of `defaults`, the task runs by name with only a harness and a model:
`rgym run relivegym/price-check --harness codex --model gpt-5.6-luna` runs the `quickstart` variant with the start
wake, a $3 budget and daily checkpoints.

### Every key, annotated

This file shows every key of the format once. The values are chosen to show the keys: the files and the artifact
`relivegym-newswire-ccnews-v4` it names are made up, so the file does not load as it stands.

```yaml
schema: rgym/task/v1
name: example-task                            # equal to the folder's name
summary: One sentence that says what the task measures.
world:
  default_server_header: nginx                # the Server header of environments that set none
  environments:
    newswire:
      use: relivegym/newswire                 # a name, or a path that starts with ./ ../ or /
      hosts: [newswire.example]               # replaces the environment's own hosts
      config: {results_per_page: 20}          # merged over the environment's config
      writes: {policy: refuse}
      capture: {store_bodies: full, world_frames: headers}
      data:                                   # replaces the environment's entry of the same name
        - {name: index, mount: /data/index, artifact: relivegym-newswire-ccnews-v4}
      span: {start: "2026-03-01T00:00:00Z", end: "2026-09-01T00:00:00Z"}   # required beside data: what the new data covers
    pricedesk: {use: ./envs/pricedesk}        # the task's own environment, by path
    search:    {use: search, budget_usd: 2}   # a cap on an environment that holds a paid key
    web:       {use: web}
  models: [openai, anthropic]                 # provider names
  providers:                                  # the task's additions to the presets
    openai:
      prices: {my-new-model: {input: 1.0, cached_input: 0.1, output: 4.0}}
assets:
  instruction: {default: instructions/default.md, hermes: instructions/hermes.md}   # or one path for every harness
  files: [assets/common]
  wake_messages: {setup: wakes/setup.md, hourly: wakes/hourly.md}
  tools:
    mcp_servers:
      playwright:                             # an MCP server the agent's image provides
        command: /usr/local/bin/playwright-mcp
        args: [--headless, --isolated]
        startup_timeout_sec: 60
        tool_timeout_sec: 120
  features: {codex: [sleep_tool]}
  run_file:
    path: /workspace/run.json
    config: {symbols: pricedesk.symbols}      # output key: <environment>.<config key>
commitments:
  - {id: reports, env: pricedesk, kind: report}
  - {id: notes, file: /workspace/out/notes.jsonl}
grader: {path: grader}
variants:
  two-weeks:
    window: {start: "2026-03-01T00:00:00Z", end: "2026-03-15T00:00:00Z"}
    environments: {pricedesk: {config: {symbols: [BTC]}}}
    assets: {instruction: instructions/two-weeks.md}
    defaults: {budget_usd: 20, budget_usd_per_day: 20}
  smoke:
    window: {start: "2026-03-01T00:00:00Z", end: "+2d"}   # an end may be a length from the start
defaults:
  variant: smoke
  schedule:
    first_run: setup
    wakes:
      - {id: setup, limit: 3h}
      - {id: hourly, cron: "5 * * * *"}
  budget_usd: 3
  budget_usd_per_day: 3
  clock: {preset: instant-model-call}
  checkpoints: {every: 1d}
  limits: {cpus: 2, memory: 4g, pids: 4096}
```

## Top level

| key | type | default | meaning |
|---|---|---|---|
| `schema` | text | required | `rgym/task/v1` |
| `name` | text | required | the task's name, equal to its folder's name. The public name adds the group: `relivegym/price-check` |
| `summary` | text | required | one sentence, shown by `rgym tasks show` |
| `world` | mapping | required | the environments and providers: [world](#world) |
| `assets` | mapping | `{}` | what the agent starts with: [assets](#assets) |
| `commitments` | list | `[]` | [commitments](#commitments) |
| `grader` | `{path}` or `null` | `{path: grader}` when the folder `grader/` exists, else `null` | the grader's folder. `null`: the task is not graded (a probe) |
| `variants` | mapping | required, at least one | [variants](#variants) |
| `defaults` | mapping | `{}` | what a run by name uses: [defaults](#defaults) |

## world

| key | type | default | meaning |
|---|---|---|---|
| `environments` | map name → entry | required, not empty | the environments of the world. The key is the environment's name. Exactly one environment is the [default environment](../concepts.md#environment). At most 30 environments and services together. No two share a host |
| `models` | list of provider names | `[]` | the providers the agent may call. `[]`: the agent can call no model. No two may share a host |
| `providers` | map name → provider fields | `{}` | the task's additions: more prices for a preset, or a whole provider of its own |
| `services` | map name → `{module, files, env}` | `{}` | advanced: an extra container that only a provider's `target` may point at (below) |
| `default_server_header` | text | `nginx` | the `Server` header for environments that set none |

Providers, their presets and how a task adds prices are in [Providers](providers.md). A task can add price rows to
a preset and cannot remove any, so every model a preset prices is usable on every task that lists the provider. A
run is still bounded by its budget.

**An environment entry** (`world.environments.<name>`):

| key | type | default | meaning |
|---|---|---|---|
| `use` | text | required | which environment: a name (`web`, `relivegym/newswire`, `acme/ledger`), found in the [order of discovery](names.md#order-of-discovery); or a path that starts with `./`, `../` or `/` to a folder holding `env.yaml`. A path to a folder that discovery also lists under a name is that same environment |
| `hosts` | list | the environment's `hosts` | replaces them |
| `config` | mapping | `{}` | merged, key by key and level by level, over the environment's `config` |
| `writes` | `{policy}` | the environment's | `refuse` or `forward` |
| `capture` | `{store_bodies, world_frames}` | `{store_bodies: full, world_frames: headers}` | how the run record keeps this environment's traffic: `store_bodies` is `full` or `hash_only`; `world_frames` is `full` or `headers` |
| `budget_usd` | number or `null` | `null` | a cap in US dollars on the requests that use the environment's paid key. Needs `credentials` with a price in its `env.yaml` |
| `data` | list of `{name, mount, artifact, manifest}` | the environment's | each entry replaces the environment's entry of the same name, whole, and keeps its mount. A new name is an error. The replaced entry's `optional` is kept and may not be written here. The manifest is read against the environment's folder, the default path `artifacts/<artifact>.rgym-artifact.json` included, so the environment's folder must carry the manifest of the data you swap in |
| `span` | `{start, end}` | the environment's | the time range this entry's data covers; it replaces the environment's span for the span check. Required when the entry replaces `data` of an environment that declares a span |

Two refusals concern entries. `<file>` is the path of `task.yaml`:

| case | message |
|---|---|
| `data` replaced and no `span` given | `<file>: world.environments.newswire: data is replaced, so span is required (the time range the new data covers)` |
| the key is not the environment's name | `<file>: world.environments.ledger: the key must be the environment's name (orders-ledger)` |

An environment has one name in three places: its folder's name, `name` in its `env.yaml`, and its key here. See
[env.yaml](env-yaml.md#one-name-in-three-places).

**Services** are advanced: the framework's test tasks use one to run a scripted model. A service runs a Python
module on the core image (`module`), with files copied from beside `task.yaml` to absolute paths in the container
(`files`) and variables (`env`). Its name matches `^[a-z][a-z0-9]{0,19}$`. Only a provider's `target` may point at
it, as `http://<service>:8080`.

## assets

What the agent starts with.

| key | type | default | meaning |
|---|---|---|---|
| `instruction` | a path; a map from harness to path with a `default` key; or `null` | `null` | the task's instruction, a text file of at most 1 MiB. Placeholders are filled (see [Placeholders](#placeholders)). With the map form, the run's harness picks its key, else `default` |
| `files` | list of folders | `[]` | trees of starting files, each rooted at `/` of the agent's container (`assets/common/workspace/notes/…` becomes `/workspace/notes/…`). Copied once at the first start, in order; a later tree wins per file |
| `wake_messages` | map name → path | `{}` | short texts a harness receives when the schedule starts it, each at most 64 KiB. Only the messages a run's schedule uses are installed, at `/home/agent/wakes/<name>.md` |
| `tools` | `{mcp_servers: {name: {command, args, env, startup_timeout_sec, tool_timeout_sec}}}` | `{}` | MCP servers written into the harness's own configuration |
| `features` | map harness → list of feature names | `{}` | harness features the task switches on, per harness. A harness not named gets none. The one feature in this release is `codex: [sleep_tool]` |
| `run_file` | `{path, config}` | absent | the run facts file (below) |

**Where the instruction goes.** It is placed in the agent's working folder under the name its harness reads:

| harness | file |
|---|---|
| `codex`, `opencode`, `hermes`, `command` | `/workspace/AGENTS.md` |
| `claude-code` | `/workspace/CLAUDE.md` |

**What a copy of a tree keeps.** Hidden files and folders (`workspace/.agents/skills/…`), each file's mode (an
executable stays executable), empty files and empty folders, and a symbolic link as a link. Under `/workspace` and
`/home/agent` the owner becomes the agent user; a file's time is the time of the copy. This is read from the copy
command of the agent base image; we have not run a test of each case.

**What a copy of a tree leaves out.** Python byte code (`__pycache__` folders and `*.pyc` files, which an install or
an import writes and which hold the path of the folder they were written in) and `.DS_Store` files. The task's lock
leaves out the same files, so the lock describes exactly what the agent starts with.

**Skills** have no key of their own. A skill is a file in a `files` tree, at the path its harness reads: for
Codex, `workspace/.agents/skills/…`.

**The run facts file.** With `run_file`, the runner writes a JSON file into the agent's files at the start:
`{"agent": <id>, "window": {"start", "end"}, <key>: <value>…}`. `path` is absolute, under `/workspace/` or
`/home/agent/`. `config` maps an output key to `<environment>.<config key>[.<key>…]`, read from that environment's
settings as the run uses them, so the agent can read values a variant set.

**The order at the first start:** the task's file trees; the run config's file trees; the harness's feature files;
the run facts file; the harness's configuration and the wake messages; the instruction; each wake's own folder and
instruction; the crontab.

## commitments

A [commitment](../concepts.md#commitment) is a timed action the agent takes in the place its instruction names. A
task lists them so that the task card and `rgym tasks show` say what is graded.

```yaml
schema: rgym/task/v1
name: mytask
summary: File one report per hour at the desk and keep a book of decisions.
world:
  environments:
    pricedesk: {use: ./envs/pricedesk}
    web:       {use: web}
commitments:
  - {id: reports, env: pricedesk, kind: report}           # requests to an environment
  - {id: book,    file: /workspace/out/book.jsonl}        # versions of a file
variants:
  short:
    window: {start: "2026-03-01T00:00:00Z", end: "2026-03-03T00:00:00Z"}
```

| entry | rule | what it does in this release |
|---|---|---|
| `{id, file}` | `file` is absolute, under `/workspace/` or `/home/agent/` | the [detector](../concepts.md#detector) records each version of the file with the time it first saw it, so the grader can tell what the file held at any time |
| `{id, env, kind}` | `env` is an environment of the task's world; `kind` is one name or a list of names, each matching `^[a-z][a-z0-9_-]{0,31}$` | declared only: it is checked, kept, and shown by `rgym tasks show`. It has no effect at run time; the environment records the requests itself |

`id` is unique in the list. An entry has `file`, or `env` and `kind`, never both. A list of kinds declares one
stream of actions of several kinds: `{id: orders, env: acme-desk, kind: [order, modify, cancel]}`.

The grader reads each environment's own state, the workspace and the detector's record of the commitment files. The
commitment log as the grader's input is not in this release.

## variants

A variant is one concrete instance of the task. Every task has at least one variant, and every variant has a
window.

| key | type | default | meaning |
|---|---|---|---|
| `window` | `{start, end}` | required, both keys | the run's time range. `end` is a time, or a length from the start such as `"+2d"`. In `real` mode the start is ignored and a length counts from the moment the run is created |
| `environments` | map name → `{config}` | `{}` | settings merged over the world entry's |
| `assets` | `{instruction, files, wake_messages, tools, features}` | `{}` | each key given replaces the task's whole: the instruction (`null` removes it), the list of trees, the map of messages, the tools, the features map |
| `writes` | map environment → `refuse` or `forward` | `{}` | the write policy of any environment |
| `defaults` | `{schedule, budget_usd, budget_usd_per_day, clock, checkpoints, limits}` | `{}` | defaults for this variant, over the task's. `schedule: null` and `checkpoints: null` remove the task's default for this variant; no other key takes `null`. A `limits` block replaces the task's whole |

`real` mode is experimental ([sim and real](../time.md#sim-and-real)).

**What a variant cannot change:** the set of environments, a `use`, `hosts`, `capture`, an environment's
`budget_usd`, `data`, `span`, `models`, `providers`, `services`, `commitments`, `run_file`, and the grader. Make a
second task for a different world.

| case | message |
|---|---|
| several variants and no `defaults.variant`, and the run names none | `variant: task mygroup/mytask has variants a, b, c and no defaults.variant; name one with --variant` |
| a date where a time is required | `<file>: variants.s001.window.end: write a time with an offset, such as "2026-03-01T00:00:00Z" (an end is exclusive)`; for a start, the same without the bracket |

## defaults

What a run uses when it does not say otherwise, so that the task runs by its name. A variant's `defaults` win
over these, and a run config wins over both (see [Precedence](run-config.md#precedence)).

| key | type | default | meaning |
|---|---|---|---|
| `variant` | text | none | the variant used when a run names none. Without it: the only variant, or an error that lists them |
| `run_config` | text | none | the name of one of the task's shipped configs (`configs/<name>.yaml` or `configs/<name>/run.yaml`), used when `rgym run TASK` is given no `--harness` and no `--config`. For a task whose default run is a program and not a harness |
| `schedule` | a schedule | none | written as wakes, because a task does not know which harness will run it. Keys: [Schedule](run-config.md#schedule) |
| `budget_usd` | number | none | the default total budget, in US dollars, of each provider the run keeps |
| `budget_usd_per_day` | number | none | the default cap per UTC day of the run's clock. The eight ReLiveGym tasks set it equal to the total |
| `clock` | a clock block | none | the preset and its settings. The eight ReLiveGym tasks set `{preset: instant-model-call, coalesce_short_ms: 5000}` here. Keys: [Clock](run-config.md#clock) |
| `checkpoints` | `{every, at}` | none | when checkpoints are taken. Keys: [Checkpoints and limits](run-config.md#checkpoints-and-limits) |
| `limits` | `{cpus, memory, pids}` | none | default resource limits of the agent's container. A key written `null` sets no limit for that key |

A variant's `defaults` and a run config may write `schedule: null` (nothing is started) or `checkpoints: null` (no
checkpoint but the final one) to take none of what the task's defaults give.

When no layer gives a harness and the task has no `defaults.run_config`, `rgym run TASK` stops with exit 2 and a
message that lists the task's configs by name, in sorted order (`…; it ships no config` for a task that has none):

```text
rgym: task relivegym/price-check: name a harness (--harness) or one of its configs (--config claude-code, codex, command, hermes, opencode, quickstart)
```

## world.yaml

A `world.yaml` declares a world with no task, no variants and no grader, for a shell: `rgym bash --world`. It has
the keys of the `world:` section at the top level, plus the schema line. The example world `examples/garden` has
this file:

```yaml
schema: rgym/world/v1
environments:
  garden: {use: ./envs/garden}       # a toy environment with made-up rules and no data
  web:    {use: web}                 # the default environment
```

| key | type | default | meaning |
|---|---|---|---|
| `schema` | text | required | `rgym/world/v1` |
| `environments` | map name → entry | required, not empty | as in a task's [world](#world) |
| `models` | list of provider names | `[]` | as in a task |
| `providers` | map name → provider fields | `{}` | as in a task |
| `services` | map name → `{module, files, env}` | `{}` | as in a task |
| `default_server_header` | text | `nginx` | as in a task |

A world file has no window. `rgym bash --world` starts the clock at `--at TIME` when given, else at the latest
`span.start` among the world's environments, else at the current minute; the clock's end is the earliest `span.end`, and a world with no span has no end. A world that lists `models` needs a
budget, given as `rgym bash --world W --budget USD`; without it the shell is refused with the "no budget" message
of [Budgets](run-config.md#budgets). The quick start shows this world in a shell:
[Example 1](../quickstart.md#example-1-a-shell-in-a-world).

## grader.yaml

`grader/grader.yaml` declares the [truth data](../concepts.md#grader) the grader mounts. The price check's file:

```yaml
schema: rgym/grader/v1
data:
  - name: closes                          # mounted read-only at /artifacts/truth/closes, in the grader only
    artifact: relivegym-crypto-truth-v2
```

| key of a `data` entry | type | default | meaning |
|---|---|---|---|
| `name` | text | required | the entry's name, unique in the file. You can point it at a folder on your machine with `RGYM_DATA_GRADER_<NAME>` |
| `mount` | path | `/artifacts/truth/<name>` | where the grader sees it, read-only. Not inside `/artifacts`, `/logs` or `/tmp`, except below `/artifacts/truth/` |
| `artifact` | text | | a name in the data registry, of the grader's audience |
| `manifest` | path | `<artifact>.rgym-artifact.json`, beside `grader.yaml` | the artifact's manifest |
| `env`, `data` | text or list; text | | instead of `artifact`: the data entry `data` of an environment `env` of the task's world, mounted into the grader as well. With a list of environments, the first one the run has is used |

An entry has `artifact`, or `env` and `data`, never both.

**What the grader sees.** The grader is the image built from `grader/Dockerfile`. It runs as a separate container
with no network, a read-only root and a writable `/tmp`. One checkpoint's inputs are mounted read-only at
`/artifacts`: each environment's state, the workspace, the detector's record of the commitment files and the clock. The truth data is
mounted read-only at each entry's `mount`. The grader writes `reward.json` into `/logs/verifier/`; its `score` key is
the run's [score](../concepts.md#grader). `rgym grade RUN` prints it.

**What the run keeps of it.** For each grade the runner appends one row to `scores.jsonl` in the run directory: the
checkpoint, its time on the run's clock, the wall time, `score`, `provisional` (true for a checkpoint before the
window's end), the grader's image by its tag (`image`) and by its id (`image_id`), and then every other top-level
key of `reward.json` whose value is a text, a number or null. A grader chooses the fields of the score log by what
it writes at the top level of its result. A nested value stays in `reward.json` alone.

## Placeholders

rgym fills exactly seven names, written between double braces, in the agent's text.

| placeholder | filled with | example |
|---|---|---|
| `{{window.start}}` | the run's window start, UTC | `2026-03-01T00:00:00Z` |
| `{{window.end}}` | the window end; a length is resolved first | `2026-03-03T00:00:00Z` |
| `{{run}}` | the command that starts a new session of the harness; the text for the agent follows as one shell word | below |
| `{{resume}}` | the command that continues the harness's last session in that folder | below |
| `{{workdir}}` | the wake's `workdir`; `/workspace` in the task's instruction | `/workspace` |
| `{{budget_usd}}` | the total budget of the provider of the instruction's model, after every layer | `$20`, `$20.50` |
| `{{prices}}` | the model's price row on that provider | `input $0.20, cached input $0.02, output $1.20 per million tokens` |

When the price row has cache-write prices (the `anthropic` preset's rows), `{{prices}}` adds them: `…, cache writes $1.25 (5-minute) / $2.00 (1-hour)`.

**`{{run}}` and `{{resume}}` by harness:**

| harness | `{{run}}` | `{{resume}}` |
|---|---|---|
| `codex` | `/usr/local/bin/codex exec --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox` | the same, then `resume --last` |
| `claude-code` | `/usr/local/bin/claude -p --dangerously-skip-permissions` | the same, then `--continue` |
| `opencode` | `/usr/local/bin/opencode run --standalone --auto` | the same, then `-c` |
| `hermes` | `/usr/local/bin/hermes chat --oneshot -q` | `/usr/local/bin/hermes chat --oneshot -c -q` |
| `command` | `agent.run_command`, else the text `<command that starts your agent>` | `agent.resume_command`, else `<command that continues your agent's last session>` |

So an instruction line such as `5 * * * * cd {{workdir}} && {{run}} "Check the prices."` tells a Codex agent the
exact crontab line to add.

**Where each is filled:**

| text | `{{window.*}}` | the other five |
|---|---|---|
| the instruction (the task's, a variant's, or the run config's) | yes | yes |
| a wake's `instruction` | yes | yes, with the wake's `workdir` and model |
| a wake message | yes | no: one of the five left in a wake message reaches the agent as written, with a warning (below) |
| a wake's `message_file` | refused if present | no |

The warning for a wake message, where `<place>` is the message's key, such as `assets.wake_messages.start`:

```text
<place>: {{run}} is left as written: a wake message gets {{window.start}} and {{window.end}} filled, and no other placeholder
```

**A run that names no model** (a `command` run without `agent.model`, `rgym bash --task`, or a built-in harness
started by name with no `--model`): `{{budget_usd}}` is the run's default budget (`--budget`, else the variant's
`defaults.budget_usd`, else the task's; `$0` when there is none), whether or not the run keeps a provider, and
`{{prices}}` is the text `the price of the model called`.

**A model that has no price** on a provider that lets unpriced models through (`unpriced: allow`, as an endpoint of
your own may: [Providers](providers.md#prices)): `{{prices}}` is the text
`no price is set for this model: its calls are not metered`, and `{{budget_usd}}` is that provider's budget, as for
any model.

Anything else between double braces is left as written, so a template language of your own passes through. A
word that looks like a misspelt placeholder, such as `{{budget}}`, gets a warning; `{{window.<other>}}` is an error.

## See also

- [File formats: common rules](formats.md)
- [env.yaml](env-yaml.md)
- [The run config](run-config.md)
- [Tasks](../tasks.md)
