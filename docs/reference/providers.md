# Providers

This page explains how a run reaches a model: the provider presets that ship with rgym, where rgym reads your keys,
how budgets cap spend, how prices are set, and how to point a run at an endpoint of your own. Read
[the gate](../concepts.md#gate) in the concepts first.

A **provider** is a company or server that answers model calls. A **provider preset** is the file that tells the
[gate](../concepts.md#gate) how to reach one provider: which host names the agent calls, where the gate forwards,
which paths are allowed, which key to add, and what each model costs. rgym ships three: `openai`, `anthropic` and
`openrouter`.

**The agent never holds your key.** A harness in the agent's container calls the provider's usual host, such as
`api.openai.com`, with a placeholder key. The gate answers that name, checks the request against the preset, adds
your key, meters the spend against the run's budget and forwards the request. Your key lives only in the gate's
container. No harness is configured with a provider address.

A task names the providers its agent may use in `world.models` of its `task.yaml`, instead of copying a price
table. The price check, for example, says `models: [openai, anthropic, openrouter]`.

## Presets

| preset | hosts | allowed paths | key variable (scheme) | tool kinds | priced models |
|---|---|---|---|---|---|
| `openai` | `api.openai.com` | `POST /v1/responses`, `POST /v1/chat/completions` | `OPENAI_API_KEY` (bearer) | function, custom | gpt-6.3-astra, gpt-6.2-sol, gpt-6-astra, gpt-6.1-sol, gpt-6-luna, gpt-5.6-luna, gpt-5.6-terra, gpt-5.6-sol, gpt-5.4, gpt-5.4-mini |
| `anthropic` | `api.anthropic.com` | `POST /v1/messages`, `POST /v1/messages/count_tokens` | `ANTHROPIC_API_KEY` (x-api-key) | custom | claude-haiku-4-5, claude-haiku-4-5-20251001, claude-sonnet-5-5 |
| `openrouter` | `openrouter.ai` | `POST /api/v1/chat/completions` | `OPENROUTER_API_KEY` (bearer) | function | openai/gpt-5.6-luna |

The prices below are the values rgym meters with. They were not checked against the providers' price pages:
compare them with your provider's page, and [override a row](#prices) that differs.

The `openai` preset as it ships:

```yaml
schema: rgym/provider/v1
name: openai
api: openai
hosts: [api.openai.com]
target: https://api.openai.com
base_path: /v1
allow:
  - {method: POST, path: /v1/responses}
  - {method: POST, path: /v1/chat/completions}
key: {env: OPENAI_API_KEY, scheme: bearer}
tool_types: [function, custom]
service_tiers: [auto, default]
server_header: cloudflare
store_bodies: full
unpriced: refuse
prices:
  gpt-6.3-astra: {input: 8.00,  cached_input: 0.40,  output: 40.00, cache_write: 10.00,
                  long_context: {above: 272000, input: 16.00, cached_input: 0.80, output: 60.00, cache_write: 20.00}}
  gpt-6.2-sol:   {input: 2.00,  cached_input: 0.10,  output: 10.00, cache_write: 2.50,
                  long_context: {above: 272000, input: 4.00, cached_input: 0.20, output: 15.00, cache_write: 5.00}}
  gpt-6-astra:   {input: 10.00, cached_input: 1.00,  output: 50.00}
  gpt-6.1-sol:   {input: 2.00,  cached_input: 0.10,  output: 10.00}
  gpt-6-luna:    {input: 0.10,  cached_input: 0.01,  output: 0.50}
  gpt-5.6-luna:  {input: 0.20,  cached_input: 0.02,  output: 1.20}
  gpt-5.6-terra: {input: 2.00,  cached_input: 0.20,  output: 12.00}
  gpt-5.6-sol:   {input: 5.00,  cached_input: 0.50,  output: 30.00}
  gpt-5.4:       {input: 2.50,  cached_input: 0.25,  output: 15.00}
  gpt-5.4-mini:  {input: 0.75,  cached_input: 0.075, output: 4.50}
```

The `anthropic` preset as it ships:

```yaml
schema: rgym/provider/v1
name: anthropic
api: anthropic
hosts: [api.anthropic.com]
target: https://api.anthropic.com
base_path: /v1
allow:
  - {method: POST, path: /v1/messages}
  - {method: POST, path: /v1/messages/count_tokens}     # forwarded, never billed
key: {env: ANTHROPIC_API_KEY, scheme: x-api-key}
tool_types: [custom]
service_tiers: [auto, standard_only]
server_header: cloudflare
store_bodies: full
unpriced: refuse
prices:
  claude-haiku-4-5:          {input: 1.00, cached_input: 0.10, cache_write_5m: 1.25, cache_write_1h: 2.00, output: 5.00}
  claude-haiku-4-5-20251001: {input: 1.00, cached_input: 0.10, cache_write_5m: 1.25, cache_write_1h: 2.00, output: 5.00}
  claude-sonnet-5-5:         {input: 2.00, cached_input: 0.20, cache_write_5m: 2.50, cache_write_1h: 4.00, output: 10.00}
```

The `openrouter` preset as it ships:

```yaml
schema: rgym/provider/v1
name: openrouter
api: openai
hosts: [openrouter.ai]
target: https://openrouter.ai
base_path: /api/v1
allow:
  - {method: POST, path: /api/v1/chat/completions}
key: {env: OPENROUTER_API_KEY, scheme: bearer}
tool_types: [function]
service_tiers: [auto, default]
server_header: cloudflare
store_bodies: full
unpriced: refuse
prices:
  openai/gpt-5.6-luna: {input: 0.20, cached_input: 0.02, output: 1.20}
```

**Which harness can use which provider.** A built-in [harness](../harnesses.md) calls fixed hosts. It can use a
provider whose first host is one of them, whatever the provider is called. `rgym harnesses show NAME` prints a
harness's row.

| harness | the hosts it calls |
|---|---|
| `codex` | `api.openai.com` |
| `claude-code` | `api.anthropic.com` |
| `opencode` | `api.openai.com`, `openrouter.ai`, `api.anthropic.com` |
| `hermes` | `api.openai.com` |
| `command` | any provider of the task: your program decides |

A run whose model belongs to a provider the harness cannot call is refused:

```text
harness codex cannot call provider anthropic, which answers api.anthropic.com (it calls api.openai.com)
```

## Keys

Model access is by API key. Signing in with a consumer plan of a model provider is not supported.

| variable | used by |
|---|---|
| `OPENAI_API_KEY` | the `openai` preset |
| `ANTHROPIC_API_KEY` | the `anthropic` preset |
| `OPENROUTER_API_KEY` | the `openrouter` preset |
| `BRAVE_API_KEY` | the `search` environment. In `sim` mode that environment refuses every request, so only a `real` run uses it |

**A key of rgym's own.** For a variable `N`, the variable `RGYM_UPSTREAM_N`, when it is set and not empty, is used
in its place. So `RGYM_UPSTREAM_OPENAI_API_KEY` gives rgym a key of its own while `OPENAI_API_KEY` in your shell
serves your other tools:

```console
$ export RGYM_UPSTREAM_OPENAI_API_KEY=<your key>
```

**Where rgym looks, in order:**

1. `RGYM_UPSTREAM_N` in your shell;
2. `RGYM_UPSTREAM_N` in `.env`;
3. `N` in your shell;
4. `N` in `.env`.

`.env` is the file of that name in the folder where you run `rgym`. From it rgym takes only the variables it uses:
names that start with `RGYM_`, and the key variables that the run's providers and environments declare. A `.env`
for the quick start holds one line:

```text
OPENAI_API_KEY=<your key>
```

**Which keys a run needs:** the key of each provider the run keeps (see [budgets](#budgets)), and the key of each
environment with a paid key. When one is missing, the run is refused:

```text
OPENAI_API_KEY is not set (provider openai). Export it, or put it in .env in this folder
```

**Where the value goes.** Into the gate's container only, by name. The compose file and the run record hold the
variable's name, never its value. The gate adds the key to the requests it forwards to the provider's `target`, and
a task, a run config shipped with it or an environment's `credentials` can name that address and the variable. So
before a run is made, and in a dry run, rgym lists each variable with the address it goes to and who names it.
Read that list before you run a task from someone you do not know. The agent's container holds no real key. The images of the four built-in harnesses
carry the placeholder their harness needs. The agent base image carries none, so a program run by the `command`
harness passes any non-empty key itself, and the gate puts your key in its place ([your own agent](../your-own-agent.md)).

## Budgets

A **budget** is a cap in US dollars for one provider. A run config sets it under `budgets`, one row per provider:

```yaml
schema: rgym/run/v1
task: relivegym/price-check
agent: {harness: codex, model: gpt-5.6-luna}
budgets:
  openai: {budget_usd: 3, budget_usd_per_day: 3}   # $3 in total, and at most $3 per UTC day of the run's clock
```

| key | type | default | meaning |
|---|---|---|---|
| `budget_usd` | number ≥ 0, or `null` | from the layers below | the total for the run |
| `budget_usd_per_day` | number ≥ 0, or `null` | from the layers below | the cap for each UTC day on the run's clock; at 00:00 UTC on that clock the day's spend starts again at zero |

The gate enforces both.

**Which providers a run keeps.** Only a kept provider reaches the gate, needs its key and takes a budget.

| the run | providers kept |
|---|---|
| names a model (the agent's, or a wake's) | the provider of each model named: the one whose prices name it, or `agent.provider`. On a task (or a world file) that lists no provider, the run is refused: the harness's first call would fail inside the run |
| names no model, and gives `agent.provider` | that provider |
| names no model and no provider, under `command` (and `rgym bash`) | every provider of the task whose key is set; the ones left out are printed. With no key set, none: the run starts, and one line says the agent can call no model |
| names no model and no provider, under a built-in harness (`rgym run TASK --harness codex` with no `--model`) | the providers of the task that the harness can call ([the table above](#presets)) and whose key is set; one line names the ones left out, and why. The run is refused when the harness can call no provider of the task, and when no provider it can call has its key set. With `--dry-run`, which needs no key, the second case is a warning |

The refusals of the last row and of a model on a task with no provider. `<file>` is the run config's path; when the
model or the harness comes from a flag, the place is the flag instead (`--model: gpt-5.6-luna is on no provider …`):

```text
<file>: agent.model: gpt-5.6-luna is on no provider of this task (world.models is empty)
<file>: agent.harness: harness codex drives a model, and this task lists no provider (world.models is empty)
<file>: agent.harness: harness claude-code cannot call provider openai, which answers api.openai.com (it calls api.anthropic.com)
no key of a provider that harness opencode can call is set: openai (OPENAI_API_KEY), openrouter (OPENROUTER_API_KEY). Export one of them, or put it in .env in this folder
```

The third line comes once for each provider of the task. The fourth names every key that would do, so that it is
not read as needing all of them; with one such provider, the run gets the usual "is not set" message below.

**Where a provider's budget comes from, highest first:**

1. `--budget USD` on the command line, which sets both the total and the daily cap of every kept provider;
2. the provider's row in the run config's `budgets`;
3. the variant's `defaults.budget_usd` and `defaults.budget_usd_per_day`;
4. the task's `defaults.budget_usd` and `defaults.budget_usd_per_day`.

- **The default applies to each kept provider.** A run that keeps two providers can spend up to twice the default.
  The first line of `rgym run` prints each provider's budget.
- **No budget, no run.** A preset carries no budget. A kept provider with no total from any layer is refused:

  ```text
  no budget for provider openai: give --budget USD, or budgets.openai.budget_usd in the run config
  ```

- **A row for a provider the run does not keep** is refused.
- **An environment with a paid key** has a row of its own, keyed by the environment's name, with `budget_usd` only:
  `search: {budget_usd: 2}`. A task may not give a provider and an environment the same name.
- **A fork** keeps its parent's budgets unless `rgym fork --budgets` lays others over them; spend goes on from the
  parent's ([the command line](cli.md#rgym-fork)).

**What the agent sees.** A task can give the agent the `usage` environment, which answers
`GET https://proxy-usage.internal/v1/usage` with the calls, tokens and US dollars spent, in all and today (UTC on the
run's clock), against the budget. When a budget is spent, the gate refuses the agent's further model calls to that
provider as the provider answers an account with no credit: HTTP 429 with the code `insufficient_quota` for an
OpenAI-shaped provider, HTTP 400 `invalid_request_error` with Anthropic's low-credit text for `anthropic`. A spent
environment budget is answered with HTTP 429. The run itself goes on to its window end; what a refused call means
for the score is the task's business, and its task card says so (for example
[the price check](../../tasks/relivegym/price-check/README.md)).

## Prices

A price row gives US dollars per million tokens, with the keys `input`, `cached_input` and `output`. Some providers
charge more than these three:

| provider | key | meaning |
|---|---|---|
| `api: anthropic` | `cache_write_5m`, `cache_write_1h` | required: input tokens written to the prompt cache, kept for five minutes or an hour |
| `api: openai` | `cache_write` | optional: input tokens written to the prompt cache; without it they cost what `input` says |
| `api: openai` | `long_context` | optional: `{above, input, cached_input, output}`, and `cache_write` when the row has it. A request with more than `above` input tokens is charged at these prices, all of it |

A model with no row is refused, unless the provider says `unpriced: allow`: then calls to it go through unmetered, no
budget is ever reached, and `rgym run` says so in one line.

**Layers.** A provider's final form is built from up to four places, each over the one before:

1. the preset packaged with rgym;
2. the task: `world.providers.<name>` in `task.yaml`;
3. your folder: `~/.config/rgym/providers/<name>.yaml` (set `RGYM_CONFIG_DIR` to use another folder than
   `~/.config/rgym`);
4. the run config: `providers.<name>`.

- `prices` merge model by model: a row replaces a row, and other rows stay. Any other key replaces the one below.
- Under a preset's name, a layer may change `prices`, `allow`, `tool_types`, `service_tiers`, `store_bodies`,
  `unpriced`, `server_header` and `key`. It may not change `hosts`, `target`, `api` or `base_path`. A provider that
  answers other names or forwards elsewhere needs a name of its own, or is a [stand-in](#your-own-endpoint):

  ```text
  <file>: world.providers.openai.target: a layer cannot change where the openai preset forwards; give the provider a name of its own, or use stands_in_for
  ```

- A layer that names a provider no lower layer has must be complete ([the provider file](#the-provider-file)).

**Add or correct a price** without waiting for a release, in your folder. This file adds one model to the `openai`
preset and leaves its other rows as they are:

```yaml
# ~/.config/rgym/providers/openai.yaml
schema: rgym/provider/v1
name: openai
prices:
  my-new-model: {input: 1.0, cached_input: 0.1, output: 4.0}
```

**A recorded run keeps its prices.** The effective run config, `run.yaml` in the run directory, holds each kept
provider whole. When rgym opens the run again (to resume, fork, grade or view it), it reads the providers from that
file only, so a later change to a preset or to your folder does not change a run that exists
([the run directory](run-config.md#the-run-directory)).

The same holds for a run directory that someone else gave you: rgym trusts the run directory it opens again. Its
`run.yaml` says where each key goes, and its record names the folders of your machine that the run's data is
mounted from. So resuming, continuing, forking or grading such a run would send your keys to the addresses its
`run.yaml` names. Open a run directory you received with `rgym watch` only ([Security](../../SECURITY.md)).

## Your own endpoint

An OpenAI-compatible server of your own can **stand in** for a preset. The agent keeps calling the preset's host
(`api.openai.com` for Codex), and the gate forwards the request to your server instead.

```yaml
schema: rgym/run/v1
task: relivegym/price-check
agent: {harness: codex, model: my-model, provider: my-endpoint}
providers:
  my-endpoint:
    stands_in_for: openai                 # the agent still calls api.openai.com; the gate forwards to url
    url: https://llm.example.org/v1       # the endpoint's base address, as its documentation gives it
    key: {env: MY_ENDPOINT_KEY}           # or key: none for a server that takes no key
    prices: {my-model: {input: 0.50, cached_input: 0.05, output: 2.00}}
budgets: {my-endpoint: {budget_usd: 5}}
```

| key | meaning |
|---|---|
| `stands_in_for` | a provider in the task's `world.models`. The stand-in takes its hosts, allowed paths, tool kinds and API shape |
| `url` | the endpoint's base address, `https://…` or `http://…`, with its path. A request for `<base_path>/x` of the preset goes to `<url>/x`. `localhost`, `127.x` and `0.0.0.0` are refused: the gate forwards from its own container, where each of them is the gate and not your machine |
| `key` | `{env, scheme}`, or `none` for no key |
| `prices` | required for the model the run uses, unless `unpriced: allow` is written; then spend is not metered and no budget is ever reached |

- **A stand-in is used only by a run that names it,** with `agent.provider` or `--provider`. For that run it replaces
  the preset it stands in for.
- **You can keep it as a file** in your folder, `~/.config/rgym/providers/my-endpoint.yaml`, with the schema line and
  `name: my-endpoint` added, and name it from any run.

**Which harness an endpoint can serve.** An endpoint serves a harness only if it serves the path that harness calls.

| harness | stands in for | the endpoint must serve |
|---|---|---|
| `codex` | `openai` | `POST <url>/responses` |
| `hermes` | `openai` | `POST <url>/responses` |
| `opencode` | `openrouter` | `POST <url>/chat/completions` |
| `claude-code` | `anthropic` | `POST <url>/messages` in Anthropic's shape, which an OpenAI-compatible server does not speak |
| `command` | any provider of the task | the paths your program calls, among the preset's allowed ones |

So a server that serves only chat completions serves a program run by `command`, and OpenCode standing in for
`openrouter`. It does not serve Codex or Hermes. Codex is the harness this has been tested with.

An `http://` address on your own machine is untested: the gate runs in a container of its own and may not reach it.

## The provider file

A provider file declares one provider. You write one to add a provider of your own, in your folder or under
`world.providers` in a task. Each preset in [presets](#presets) is a complete provider file; the keys are these.

| key | type | default | meaning |
|---|---|---|---|
| `schema` | text | required | `rgym/provider/v1` |
| `name` | text | the file's name | the provider's name: what `world.models`, `budgets` and `agent.provider` say |
| `api` | `openai` or `anthropic` | `openai` | the shape of requests and answers, for metering |
| `hosts` | list | required | the names the agent calls; the gate answers them |
| `target` | URL | required | where the gate forwards: `https://host[:port]`, or `http://<service>:8080` for a service of the task |
| `base_path` | path | `/v1` | the path under which the API lives; used when another endpoint stands in |
| `allow` | list of `{method, path}` | required | the only requests forwarded; exact paths |
| `key` | `{env, scheme}` or `none` | required | the variable that holds the key, and where the gate puts it: `bearer` (`Authorization: Bearer`) or `x-api-key`. `none`: no key is added |
| `tool_types` | list | `[function, custom]` | the tool kinds a request may carry |
| `service_tiers` | list | `[auto, default]` | the service tiers a request may ask for |
| `server_header` | text | required | the `Server` header of answers the gate writes itself |
| `store_bodies` | `full` or `hash_only` | `full` | how the run record keeps the calls |
| `unpriced` | `refuse` or `allow` | `refuse` | a model with no price is refused, or let through unmetered |
| `prices` | map model → row | `{}` | US dollars per million tokens (see [prices](#prices)) |
| `stands_in_for` | text | none | a stand-in only: the provider it replaces (see [your own endpoint](#your-own-endpoint)) |
| `url` | URL | none | a stand-in only: the endpoint's base address |

In a run config's `providers.<name>` and a task's `world.providers.<name>`, the same keys are written without
`schema` and `name`.

**A task that brings a whole provider of its own.** A test task can answer the agent's model calls with a scripted
mock model that runs as a service of the task. This excerpt of such a task's `task.yaml` declares a provider `mock`
that answers `api.openai.com` and forwards to that service, so Codex can use it with no key:

```yaml
world:
  models: [mock]
  providers:
    mock:
      api: openai
      hosts: [api.openai.com]
      target: http://mockllm:8080
      base_path: /v1
      allow: [{method: POST, path: /v1/responses}]
      key: none
      server_header: cloudflare
      prices: {rgym-mock: {input: 1.0, cached_input: 0.1, output: 10.0}}
  services:
    mockllm: {module: rgym.services.mockllm, files: {scripts/sleep_date.json: /etc/rgym/script.json}, env: {RGYM_MOCK_MODEL: rgym-mock}}
```

Because it has a name of its own, the mock can never pass as `openai` and take that preset's prices. Two providers
of one task may not answer the same host:

```text
<file>: world.models: openai and mock both answer api.openai.com
```

## See also

- [The run config](run-config.md): where `budgets`, `providers` and `agent.provider` sit in a run.
- [The command line](cli.md): `--budget`, `--provider`, and the messages rgym prints.
- [Harnesses](../harnesses.md): the four built-in harnesses and the models they call.
- [Your own agent](../your-own-agent.md): calling a model from a program of your own.
