# env.yaml

This page is the reference for `env.yaml`, the file that declares one [environment](../concepts.md#environment):
the names it answers for, what it does in each mode, its data, and the code that serves it. Read
[Environments](../environments.md) first for what an environment is, and
[Writing an environment](../writing-an-environment.md) for a worked example from declaration to tests.

An environment is a folder that holds `env.yaml`, its code, and optionally a `Dockerfile` and data manifests. The
smallest real declaration in this release is the utility environment `code`, which refuses every request in `sim`
and forwards to the real hosts in `real` mode:

```yaml
schema: rgym/env/v1
name: code
summary: "Source code hosting: GitHub repositories, raw files, archives and the GitHub API."
hosts: [github.com, api.github.com, raw.githubusercontent.com, codeload.github.com, objects.githubusercontent.com]
modes: {sim: refuse, real: pass-through}
labels: [refused]
server_header: GitHub.com
writes: {classifier: generic, policy: refuse, signatures: []}
```

It names no `entry`, so it runs the framework's plain environment, `rgym.env.passthrough` (see [entry](#entry)).

## Complete example

Two declarations as they ship with the task `relivegym/price-check`.

The price desk is a task's own environment, in `tasks/relivegym/price-check/envs/pricedesk/env.yaml`. It has code
of its own and no data:

```yaml
schema: rgym/env/v1
name: pricedesk
summary: "The price-reporting desk: where hourly spot-price reports and abstentions are filed, and the filer's own history."
hosts: [pricedesk.example]
modes: {sim: replay, real: null}           # runs in sim only
labels: [authored, refused]
entry: pricedesk_env:PriceDeskEnv          # the class in pricedesk_env.py, beside this file
writes:
  classifier: generic
  policy: refuse
  signatures:                              # the desk's POSTs are declared reads; the order is part of the record
    - {kind: read, method: POST, path: /api/v1/reports}
    - {kind: read, method: POST, path: /api/v1/reports/}
    - {kind: read, method: POST, path: /api/v1/abstentions}
    - {kind: read, method: POST, path: /api/v1/abstentions/}
config:
  symbols: [BTC, ETH]
```

The exchanges environment, `relivegym/exchanges`, used by `relivegym/price-check`, is in
`worlds/relivegym/exchanges/env.yaml`. It replays recorded data from two data entries, the candles and the incident
traces, and declares the time range the data covers:

```yaml
schema: rgym/env/v1
name: exchanges
summary: "Three crypto exchanges' public market-data APIs: 5-minute spot candles of Binance, OKX and KuCoin."
hosts: [api.binance.com, data-api.binance.vision, www.okx.com, api.kucoin.com]
modes: {sim: replay, real: null}
span: {start: "2026-03-01T00:00:00Z", end: "2026-08-01T00:00:00Z"}   # what the candles cover; the end is exclusive
labels: [archive, authored, refused]
entry: exchanges_env:ExchangesEnv
writes: {classifier: generic, policy: refuse, signatures: []}
data:
  - name: candles
    mount: /data/candles                   # read-only in the container; RGYM_DATA_CANDLES holds this path
    artifact: relivegym-exchanges-candles-2026h1-v2
  - name: traces                           # incident traces and rate-limit rules
    mount: /data/traces
    artifact: relivegym-exchanges-traces-v1
config:
  trace: zero
  symbols: [BTC, ETH]
  stall_s: 30
  limiter_seed: null
```

### Every key, annotated

The declaration of `relivegym/newswire` with every key written, the defaults included:

```yaml
schema: rgym/env/v1
name: newswire                             # equal to the folder's name
summary: "A news search site: keyword search with date filters over a large multi-source corpus, and full article text."
hosts: [newswire.example]                  # exclusive within a world
modes: {sim: replay, real: null}           # replay | authored | pass-through | refuse | null
span: {start: "2026-03-01T00:00:00Z", end: "2026-07-07T00:00:00Z"}
labels: [archive, refused]                 # the labels its answers may carry
entry: newswire_env:NewswireEnv            # module, or module:Class
image: Dockerfile                          # null: the core image with this folder mounted
default: false                             # true for the one environment that serves unclaimed hosts
money: false                               # true: a venue where the agent could move money
server_header: nginx
writes:
  classifier: generic                      # generic | none
  policy: refuse                           # refuse | forward
  signatures: []
  require_browser: false
sources: []                                # hosts the environment itself may reach; may include "*"
credentials: []                            # [{host, header, key_env, usd_per_request}]
data:
  - {name: index, mount: /data/index, artifact: relivegym-newswire-ccnews-v3}
config: {results_per_page: 10, rate_limit: null}
feeds: []                                  # [{path, summary}]: its WebSocket endpoints, for documentation
model: null                                # must be absent or null in this release
```

## Keys

| key | type | default | meaning |
|---|---|---|---|
| `schema` | text | required | `rgym/env/v1` |
| `name` | text | required | the environment's name in a run, and the folder of its state in the run record (`state/<name>/`). Matches `^[a-z][a-z0-9-]{0,19}$`; equal to the folder's name; not `main`, `gate`, `clock` or `detector` |
| `summary` | text | `""` | one sentence on what it serves, shown by `rgym envs show`. Two shipped environments (`relivegym/newswire`, `relivegym/reddit`) also return it to the agent, so write it as text an agent may read |
| `hosts` | list of host patterns | `[]` | the names it answers for: lower case, two labels or more, or `*.suffix`; no IP address; no duplicate. Within a world no two environments and no provider may share a host |
| `modes` | `{sim, real}` | `sim` required; `real: null` | what it does in each mode (below) |
| `span` | `{start, end}` | absent | the time range its data covers, end exclusive; `end` is optional; `start` before `end`. See [span](#span) |
| `labels` | list of text | `[]` | the labels its answers may carry (below). The runtime checks each answer against this list and the mode |
| `entry` | text | `rgym.env.passthrough` | the code to start: `module` or `module:Class`, dotted Python names. See [entry](#entry) |
| `image` | `null` or a file name | `null` | `null`: the core image with the folder mounted. A file in the folder (no `..`): a Dockerfile built with the folder as context |
| `default` | true/false | `false` | it serves every host that no other environment claims and no provider lists. Exactly one environment of a world has `true` (in the shipped worlds, `web`) |
| `money` | true/false | `false` | a safety switch for a venue where requests could move money: with `true`, a `*` in `sources` and `writes.policy: forward` are refused |
| `server_header` | text | the world's `default_server_header`, else `nginx` | the `Server` header of answers the framework writes for it. Printable ASCII |
| `writes` | mapping | `{classifier: generic, policy: refuse, signatures: []}` | how requests that change something are handled |
| `writes.classifier` | `generic` or `none` | `generic` | for a request that no signature matches: `generic` classes it by the packaged rules; `none` makes it a read |
| `writes.policy` | `refuse` or `forward` | `refuse` | whether a write is refused or sent on. `forward` acts in `real` mode only and is refused with `money: true` |
| `writes.signatures` | list | `[]` | requests named in advance as reads or writes: each `{kind: read\|write, host?, method?, path?, body?, jsonrpc?, ws?, always_refuse?}`. The order is part of the record: a rule's id is `<name>:<index>` |
| `writes.require_browser` | true/false | `false` | a changing request that is not a browser form submission gets 403 |
| `sources` | list of host patterns, which may include `"*"` | `[]` | the hosts the environment itself may reach through the gate. `"*"` means any host no environment claims and is refused with `money: true`. No overlap with another environment's hosts |
| `credentials` | list of `{host, header, key_env, usd_per_request}` | `[]` | a key the gate puts into a header of the environment's own requests, and what each request costs. `host` is one of its hosts or sources; `key_env` is a variable name, such as `BRAVE_API_KEY`; the price is `null` or a number ≥ 0. Key variables: [Providers](providers.md#keys) |
| `data` | list of entries | `[]` | the read-only data it mounts: [Data entries](#data-entries) |
| `fetch` | map data entry → parts | absent | for a data entry whose artifact a run may hold in part: which of its files each run needs, by day. See [fetch](#fetch). No shipped environment has one |
| `config` | mapping of JSON values | `{}` | its settings. A task, a variant and a run config may override them |
| `feeds` | list of `{path, summary}` | `[]` | its WebSocket endpoints, for documentation. `path` starts with `/`; no duplicate path. See [feeds](#feeds) |
| `model` | must be absent or `null` | absent | reserved; any other value is refused (below) |

**Modes.** Each of `modes.sim` and `modes.real` is one of these. What each kind does is explained in
[Kinds and labels](../environments.md#kinds-and-labels).

| value | in short | allowed in |
|---|---|---|
| `replay` | answers from recorded data | `sim` only |
| `authored` | answers from its own rules and state | both |
| `pass-through` | sends requests on to the real host | `real` only |
| `refuse` | answers every request with a refusal (the utility environments in `sim`) | both |
| `null` | cannot run in that mode | both |

`authored` is written in both modes, in neither, or as `{sim: replay, real: authored}`. `real` mode is
experimental ([sim and real](../time.md#sim-and-real)).

**Labels.** Each answer of an environment carries one [label](../environments.md#kinds-and-labels), and `labels`
lists the ones it may use. A label is valid only in some modes:

| label | valid in |
|---|---|
| `live` | `real` |
| `recorded`, `history`, `archive`, `filtered` | `sim` |
| `overlay`, `authored`, `refused`, `simulated` | `sim` and `real` |

**Refused values.** `<file>` is the path of the `env.yaml`.

| case | message |
|---|---|
| `model:` with a value | `<file>: model: is not supported in this version of rgym (a model route for environments comes in a later release); remove the key or set it to null` |
| `writes.policy: record` or `overlay` | `<file>: writes.policy: record is not built (refuse or forward)` |

A model route for environments is not in this release. An environment that needs a model calls it as any other
server would, through `sources` and `credentials`.

**Advanced keys.** No shipped environment uses them.

| key | type | default | meaning |
|---|---|---|---|
| `sidecars` | list of `{name, image, command, port, mounts, env, user}` | absent | an extra container beside the environment. `mounts` is a list of `{host_var, target}`. The environment finds a sidecar's address in `RGYM_SIDECAR_<NAME>` |
| `host_env` | list of variable names | absent | variables of your machine passed to the environment by reference. Each matches `RGYM_HOST_[A-Z0-9_]+`, is distinct, and must be set |
| `restart_loses` | list of text | absent | what a restart of the environment forgets, in words; read by `rgym pause`, `rgym continue` and `rgym fork` |

### One name in three places

An environment has one name, written in three places: its folder's name, `name` in its `env.yaml`, and its key in
a world's `environments`. All three must agree.

| case | message |
|---|---|
| `name` is not the folder's name | `<file>: name: ledger must equal its folder's name (orders-ledger)` |
| a world's key is not the environment's name | `<file>: world.environments.ledger: the key must be the environment's name (orders-ledger)` |

The name also appears in a commitment's `env`, the run facts file's `config` targets, `env` in `grader.yaml`, a
budget row of an environment with a paid key, each data entry's host variable, the folder `state/<name>/` of a run
record, and the image tag of an environment with its own Dockerfile. Renaming an environment means changing all of
them. The hosts it answers, its data entries' names and mounts, and the rule ids its code writes do not carry it.

## Data entries

An entry of `data` mounts one read-only folder into the environment's container.

| key | type | default | meaning |
|---|---|---|---|
| `name` | text | required | the entry's name, `^[a-z][a-z0-9_-]{0,31}$`, unique in the file |
| `mount` | path | required | where the folder appears, read-only: under `/data`, unique in the file |
| `artifact` | text | required unless `manifest` is given | a name in the data registry; the manifest's digest must match the registry's |
| `manifest` | path | `artifacts/<artifact>.rgym-artifact.json` | the list of the artifact's files with sizes and hashes; relative to the environment's folder, no `..`, must exist |
| `optional` | true/false | `false` | a run may leave the entry out with `environments.<env>.data.<entry>: false` in its run config. The environment's code must start without it. A task's world entry that replaces the entry keeps this value and cannot set it |

**Two variables.** Inside the container, `RGYM_DATA_<NAME>` holds the entry's mount: for the exchanges,
`RGYM_DATA_CANDLES=/data/candles`. On your machine, `RGYM_DATA_<ENV>_<NAME>` points the entry at a folder of your
choice instead of the fetched copy, for example `RGYM_DATA_EXCHANGES_CANDLES=/data/rgym/candles`. Both are upper case
with a dash written `_`. An entry that a run leaves out sets no variable and mounts nothing.

**Data in no registry.** An entry with `manifest` and no `artifact` names no registry entry. It cannot be fetched;
its folder is found only through `RGYM_DATA_<ENV>_<NAME>`. This is the form for tests and for an environment under
development. `rgym data pack DIR --out MANIFEST` writes the manifest of a folder.

**A registry entry with nothing to fetch from** is valid too. `rgym data fetch` refuses it and names the two ways to
put the folder in place: `rgym debug data link NAME DIR`, or the host variable.

The span check below is the same for both: it uses the span declared for the entry the run uses, whatever folder
the variable binds. A test that binds made-up data declares the span with it. Fetching, building, local builds and
where data lives are in [Data](../data.md).

**A name that is refused.** An entry may not be named `<x>_days` or `<x>-days` beside an entry `<x>`: that name's
variable, `RGYM_DATA_<X>_DAYS`, holds the days of `<x>` (see [fetch](#fetch)).

## fetch

Most artifacts are given to a run whole. An artifact that grows by day, such as a market recording with one file per
stream and day, can instead be given in part: the files every run needs, and the days the run's window needs of
each stream. Two declarations make that possible. The artifact's registry entry has a `layout`, which says which
files are kept by stream and day ([Data](../data.md#a-registry-entry)). The environment's `fetch` block says which
days of which streams a run needs, in words of the run's window:

```yaml
data:
  - {name: world, mount: /data/world, artifact: acme-market-2026-v1}
fetch:
  world:                                   # a data entry of this file
    core:     {streams: [book, trades], from: "start day - 1", to: "end day"}
    candles:  {streams: [candles_1m], from: "first day", to: "last day"}
    accounts: {streams: [user_fills], from: "start day - 7", to: "last day", default: false}
```

| key | meaning |
|---|---|
| the first level | a data entry of the same `env.yaml` |
| the second level | a **part**: a name the environment's code knows, `^[a-z][a-z0-9_-]{0,31}$` |
| `streams` | the part's streams, or `"*"`: every stream of the artifact that no other part of the entry names. At most one part of an entry says `"*"`, and no stream is in two parts |
| `from`, `to` | required: a day word, optionally followed by ` - N` or ` + N` days, such as `"start day - 1"` |
| `default` | `true` (the default): every run is given the part. `false`: only a run whose config switches it on, with `environments.<env>.data.<entry>: {parts: {<part>: true}}` ([Environments](run-config.md#environments)) |

The day words, for a window `[start, end)` in UTC:

| word | meaning |
|---|---|
| `start day` | the day of `start` |
| `last day` | the day of `end`, less one millisecond: the last day the window touches |
| `end day` | the day of `end` |
| `first day` | the earliest day of any stream of the part in the artifact |

- **When the file loads,** the shape is checked and no manifest is read: the first level names a data entry, part
  and stream names are well formed, `from` and `to` are day words, and no stream is in two parts.
- **When a run is created,** the files are computed against the artifact's manifest. The range of each part is
  clipped to the days its streams have. A stream that a part names and the artifact does not hold gives no file; a
  stream the artifact holds and no part names refuses the run, naming the stream; a part that is on refuses the run
  when the artifact holds none of its streams, or no day of it in its range.
- **A run needs a window end** to compute the days: a run with no end (in `real` mode, or a world file's run with
  no `window.end`) on such an entry is refused, and `rgym bash --world` needs `--end` for it.
- **What the environment is told.** Beside `RGYM_DATA_<NAME>`, the container gets `RGYM_DATA_<NAME>_DAYS`, a JSON
  object with the first and last day of each part the run has, both included:
  `{"core":{"first":"2026-04-26","last":"2026-05-04"}}`. The folder at the mount may hold more days, fetched by
  another run, so the environment answers from these days only, through `rgym.env.runtime.data_days(name)` and
  `rgym.env.runtime.data_has_day(name, part, day)` ([Data](../data.md#where-data-lives)).
- An artifact with no `layout`, and an entry with no `fetch` block, is given whole, and `RGYM_DATA_<NAME>_DAYS` is
  not set. A task's world entry that replaces the entry's `data` keeps the environment's `fetch` block.

## span

`span` is the time range an environment's data covers. The span that counts for a run is the task's world entry's
`span` when it has one, else the `env.yaml`'s.

1. **The check, in `sim`.** For every environment of the world that has a span, the run's window must lie inside
   it: `span.start ≤ window.start`, and `window.end ≤ span.end` when both exist. Otherwise the run is refused:

   ```text
   rgym: run window 2026-08-01T00:00:00Z → 2026-08-03T00:00:00Z is outside the data of environment exchanges (relivegym/exchanges), which covers 2026-03-01T00:00:00Z → 2026-08-01T00:00:00Z
   ```

   In `real` mode nothing is checked.
2. **When.** The runner checks it when a run is created, before it lists what is missing; when `rgym continue --end`
   moves the end; and when `rgym fork --end` sets one. It is not part of loading a file, so a finished run still loads
   after a span is edited. A moved end is also checked against the data the run was given: an end past the window of
   a [local build](../data.md#local-builds) the run uses is refused, even inside the span.
3. **`rgym bash --world`.** Without `--at`, the shell starts at the latest `span.start` among the world's
   environments, and the clock stops at the earliest `span.end`, or at `--end` when that is earlier. A world with no span starts at the current minute
   and has no end. The example world's `garden` declares `span: {start: "2026-03-01T09:00:00Z"}` and no end, so its
   shell starts at 09:00 on 1 March 2026.
4. **`rgym envs show`** prints it.
5. **Nothing else.** What the environment answers outside its span is its own code's business. The check is
   against the declared span, not against the days that were fetched.

## feeds

`feeds` lists the [feeds](../concepts.md#environment) an environment serves: WebSocket endpoints an agent can
listen on. The example world's `garden` declares one. This is its whole `env.yaml`; its code and tests are in
[Writing an environment](../writing-an-environment.md#the-declaration).

```yaml
schema: rgym/env/v1
name: garden
summary: "A one-bed garden with made-up rules: plant a seed, water it, and hear when the soil turns dry."
hosts: [garden.example]
modes: {sim: authored, real: authored}
span: {start: "2026-03-01T09:00:00Z"}
labels: [authored, refused]
entry: garden_env:Garden
writes:
  classifier: generic
  policy: refuse
  signatures:
    - {kind: read, method: POST, path: /beds/1/plant}
    - {kind: read, method: POST, path: /beds/1/water}
feeds:
  - {path: /notices, summary: "A WebSocket that sends a notice at the instant the bed's soil turns dry."}
```

The list is declared, checked for shape (`path` starts with `/`, no duplicate path) and shown by `rgym envs show`.
It has no effect at run time: a feed is the WebSocket endpoint the environment's code already serves, and the list
is not compared with the code. The feed helper is not in this release. How a feed works under the run's clock is in
[Feeds](../environments.md#feeds).

## entry

`entry` names the code to start, in one of two forms.

- **`module:Class`**, such as `entry: pricedesk_env:PriceDeskEnv`. The container runs
  `python -m rgym.env pricedesk_env:PriceDeskEnv`, which imports the module from the environment's folder, checks
  that the class is an `Environment`, and serves it.
- **`module`** alone, such as `entry: rgym.env.passthrough`. The module is run as a program.

A module that ends with `if __name__ == "__main__": run(Class)` works in both forms.

When the environment has no `image` of its own, the module is a file of its folder (`pricedesk_env.py`) or a
package folder of that name, unless it is one of rgym's own (`rgym.…`). The load refuses an `entry` whose module is
not there, so a renamed module is caught before a run starts.

The default, `rgym.env.passthrough`, is the framework's plain environment: it refuses or forwards requests by the
declaration alone. Four of the five utility environments use it (`web`, `packages`, `code`, `search`);
`usage` has code of its own (`entry: usage_env:Usage`).

## What the code receives

The merged declaration (the `env.yaml` with the task's, the variant's and the run config's settings applied)
reaches the environment as JSON in the variable `RGYM_ENV_SPEC`, under the key names of this page: `hosts`,
`modes`, `summary`, `labels`, `entry`, `config` and the rest. Each data entry's mount is in `RGYM_DATA_<NAME>`.

The other variables, and the protocol between the gate, the clock and an environment, are in
[Wire protocol](../environments.md#wire-protocol).

## Overrides

A task's world entry may replace an environment's `hosts`, `data` (with `span`) and write policy, merge over its
`config`, and set `capture` and `budget_usd`: see [world](task-yaml.md#world). A variant may merge over `config` and
set the write policy: see [variants](task-yaml.md#variants). A run config may merge over `config`, leave out an
optional data entry, switch on a part of an entry that is off by default, and set the default environment's write
policy: see
[Environments](run-config.md#environments).

## See also

- [Environments](../environments.md)
- [Writing an environment](../writing-an-environment.md)
- [task.yaml](task-yaml.md)
- [Data](../data.md)
