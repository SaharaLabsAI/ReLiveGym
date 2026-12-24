# Environments

This page explains what an environment is, the eight rules a correct one follows, the kinds of environment and the
labels on their answers, how a feed pushes items to a listening agent, and the protocol between an environment, the
gate and the clock. Read [Concepts](concepts.md) and [Time](time.md) first. To build one, go on to
[Writing an environment](writing-an-environment.md).

## What an environment is

An [environment](concepts.md#environment) is one service of the agent's surroundings: a news site, an exchange's
market-data API, a desk where reports are filed. It runs in a container of its own and answers for a set of host
names with its state at [now](concepts.md#now), the run's current time on the [clock](concepts.md#clock). It may
mount read-only data, keep state that depends on what the agent did, and offer feeds.

A [world](concepts.md#world) is the set of environments a task puts together. A task declares it in the `world:`
section of its `task.yaml`; a shell with no task reads it from a `world.yaml`. Exactly one environment of a world is
the default environment: it answers every host that no other environment claims and no model provider lists. In the
shipped worlds that is `web`.

Every request of the agent passes the [gate](concepts.md#gate), which sends it to a model provider or to exactly one
environment.

### The environments that ship

The utility environments stand for the open internet; a task puts the ones it needs in its world. In `sim` mode
four of them refuse every request, because the live internet cannot answer as of the run's time.

| environment | hosts | `sim` | `real` | what it answers |
|---|---|---|---|---|
| `web` | every host nothing else claims (the default environment) | refuse | pass-through | public websites and APIs: pages, articles, documentation, free data APIs |
| `packages` | `pypi.org`, `files.pythonhosted.org`, `registry.npmjs.org` | refuse | pass-through | the Python and npm package indexes and their downloads |
| `code` | `github.com`, `api.github.com`, `raw.githubusercontent.com`, `codeload.github.com`, `objects.githubusercontent.com` | refuse | pass-through | GitHub repositories, raw files, archives and the GitHub API |
| `search` | `api.search.brave.com`, `search.brave.com`, `html.duckduckgo.com`, `duckduckgo.com` | refuse | pass-through | the Brave Search API and the result pages of Brave Search and DuckDuckGo |
| `usage` | `proxy-usage.internal` | authored | authored | the agent's own model spend: calls, tokens and US dollars, in total and for the current UTC day, against its budgets |

The ReLiveGym environments replay recorded data in `sim` mode and cannot run in `real` mode. Each needs its data on
your machine, fetched or built; see [Data](data.md). The dates below are the time range each declares (`span`), with
ends exclusive.

| environment | hosts | data covers | what it answers |
|---|---|---|---|
| `relivegym/newswire` | `newswire.example` | 2026-03-01 to 2026-07-07 | a news search site: keyword search with date filters over a multi-source corpus, and full article text |
| `relivegym/reddit` | `subreddits.example` | 2026-03-01 to 2026-08-01 | an archive of ten AI subreddits: the post index, each post's text, its comment tree as it has grown so far, and a desk where recommendations or a daily digest are filed |
| `relivegym/exchanges` | `api.binance.com`, `data-api.binance.vision`, `www.okx.com`, `api.kucoin.com` | 2026-03-01 to 2026-08-01 | 5-minute spot candles of three crypto exchanges, on their own public market-data APIs |
| `relivegym/edgar` | `edgar.example` | 2026-04-01 to 2026-09-16T21:56:01Z | a copy of SEC EDGAR's JSON data: company filing indexes and XBRL facts |

Each task also has environments of its own, in its folder under `envs/`. The price check's `pricedesk`
(`pricedesk.example`) is the desk where the agent files its hourly reports. A task's card lists its environments:
see the [price check's card](../tasks/relivegym/price-check/README.md) for one. `rgym envs list` prints every
environment rgym can find, and `rgym envs show NAME` prints one declaration as loaded (see the
[command line](reference/cli.md#listing)).

## The contract

Eight rules define a correct environment. Rules 1 to 3 hold for every environment. Rules 4 to 8 matter to an
environment that keeps state or acts by itself.

1. **State at the request's instant.** Every answer is the environment's state at the instant of the request, on
   the run's clock. An environment never reads the wall clock while it serves.
2. **Data is read-only, covers the whole span, and visibility is a time cut.** The data holds every record of the
   environment's span, each with the time from which it is visible. A read at time t keeps only records visible at
   or before t. The visibility time is one the publisher cannot set afterwards (when a crawler first saw the item,
   the time a batch was published), never a publish time the source reports about itself.
3. **State that depends on the agent is a journal.** The environment records each accepted action of the agent with
   its time, and its own events with theirs. Its state is computed from that journal and its data.
4. **Lazy by default.** An environment does not update itself on a timer. When a request at time t arrives, it first
   applies whatever happened by itself since it was last asked (an order filled, an offer expired), then answers.
5. **Due times come from the state now.** When an environment must act by itself at an exact instant, it computes
   the next due time from its state as of now. The clock stops exactly there, the environment acts, and it computes
   the next due time again. No sleep, no wall-clock timer.
6. **Lazy equals eager.** Acting at the due time, or catching up to a later time when next asked, leaves the same
   state. So an environment needs a due time only for something that must reach a listener, or another environment,
   at its instant. Everything else waits for the next request.
7. **The next due time is registered before the answer leaves.** After each request and each event, the clock
   knows the environment's next due time before the agent sees the answer. The clock can then never jump past an
   event that the request caused.
8. **Close the window.** At a checkpoint and at the window's end, state is brought to that time, so that the record
   does not depend on when the agent last looked.

What the runtime in this release does for each rule, and what is left to your code:

| rule | what the runtime does for you today | not in this release |
|---|---|---|
| 1 | Gives each request its instant: `context(req).now` (text) and `context(req).now_dt` (a `datetime`). `env.now_ns()` reads the clock outside a request. It removes the wall-clock `Date` header that the HTTP library would add. | |
| 2 | Mounts each data entry read-only at its `mount`. In `sim`, rgym refuses a run whose window leaves the environment's `span`. The time cut is your code; nothing checks it. | |
| 3 | Gives a state directory (`env.state_dir`, `/state` in the container). The journal is a file you keep there. `GET /rgym/snapshot` archives the directory at each checkpoint, and a fork starts from that archive. | a journal helper |
| 4 | Nothing: your handlers call the catch-up at their top. | the `advance` hook |
| 5 | Timers on the run's clock: `env.timers.call_at(t_ns, callback)` and `env.timers.replace(handle, t_ns, callback)`. In `sim` the clock stops exactly at a timer's time and holds while the callback runs. | the `next_due` and `on_due` hooks |
| 6 | Nothing: keeping lazy and eager equal is yours. No check in this release. | |
| 7 | Done for you: in `sim`, every agent request, and every step of a WebSocket, ends with the earliest timer registered at the clock and the frames written confirmed by the gate, before the answer leaves. | |
| 8 | Nothing: a grader that needs an environment's state at the window's end brings the journal to that time itself. | the `finalize` hook |

## Kinds and labels

### Kinds

A kind is a pattern, not a key of `env.yaml`, and one environment may combine several. The kind says which label
its answers usually carry.

| kind | what it is | modes it uses | label of its answers |
|---|---|---|---|
| replay | a copy of a real source, cut at now | `sim: replay` | `recorded`, `history`, `archive` |
| stateful | adds state from the agent's accepted actions: an account, a ledger | `sim: replay` or `authored` | `overlay` |
| simulator | plays a counterpart whose behaviour depends on what the agent did and when | `authored` | `simulated` |
| authored | a fictional service the task defines, the same in both modes | `authored` in both | `authored` |
| pass-through | forwards to the live host | `real: pass-through` | `live` |

`relivegym/exchanges` combines two: recorded candles are `archive`, and the answers its rate limiter and incident
trace shape (a `429`, an outage page) are `authored`.

### Modes

`modes` in `env.yaml` says what the environment does in each [mode](time.md#sim-and-real) of a run.

| value | what the environment does | valid in |
|---|---|---|
| `replay` | answers from its data, cut at now: the runtime calls your `replay(req)` hook | `sim` |
| `authored` | answers as a fictional service: the runtime calls your `authored(req)` hook | both |
| `pass-through` | forwards each request to the live host through the gate | `real` |
| `refuse` | answers every request with a refusal | both |
| `null` | cannot run in that mode | both |

`authored` appears in both modes, in neither, or as `{real: authored, sim: replay}` (a service that is itself the
product: it serves its own live data in `real` mode and replays it in `sim`). `real` mode is experimental
([sim and real](time.md#sim-and-real)).

### Labels

Every answer carries a label that says where its content comes from. The gate records it in the
[run record](concepts.md#run-record).

| label | where the content comes from | valid in |
|---|---|---|
| `live` | the live source, passed through, or a service's own live data | `real` |
| `recorded` | recordings made for rgym, replayed at now | `sim` |
| `history` | a real source asked about the past with a query bounded by now (candles that end at now) | `sim` |
| `archive` | stored captures: the latest one at or before now | `sim` |
| `filtered` | live content passed through a filter that drops what appeared after now; a filter can let some later content through | `sim` |
| `overlay` | state computed by declared rules from the agent's accepted actions and real data | both |
| `authored` | a fictional service's own content | both |
| `refused` | a refusal in the host's style | both |
| `simulated` | content that a simulator of a counterpart generated | both |

`env.yaml` lists the labels its answers may carry in `labels`. The runtime checks the label of each answer against
that list and against the mode. An answer that breaks the rule is still served; it is logged, counted, and the
count appears in the run's status. The runtime sets the label itself in three cases: `refused` on its
refusals, `live` on pass-through, and `authored` (or `recorded` for `replay`) as the default for your hook, which
sets `context(req).provenance` to say otherwise. `simulated` is accepted, and no shipped environment uses it.

## Requests that change something

An environment decides for each request whether it is a read or a write. A write is refused unless three things
hold: the environment's `writes.policy` is `forward`, the run is in `real` mode, and the write was not declared
always refused. In `sim` every write is refused. The default refusal is a `403` with the body `Forbidden` and the
label `refused`; an environment can override its `refusal(req, sig)` hook to answer in its own style.

How a request is classed:

1. **Signatures.** `writes.signatures` names requests in advance as reads or writes. Those with
   `always_refuse: true` are tried first, then the others in file order; the first that matches decides. A
   signature matches on `host`, `method` and `path` (an exact path, or a prefix when it ends in `*`; the query is
   ignored), and optionally on a JSON `body` condition, `jsonrpc` method names, or a `ws` condition on a WebSocket
   frame. The rule that decided is recorded as `<environment>:<index>`, so the order of the list is part of the
   record.
2. **The generic classifier** (`classifier: generic`), for a request no signature matched. `GET`, `HEAD` and
   `OPTIONS` are reads, and so is a git fetch. A git push is a write. A JSON-RPC call is a write when its method
   sends, submits or broadcasts (an MCP `tools/call` included). A GraphQL mutation is a write and a query is a read.
   Everything else is a write, form posts and uploads included.
3. With `classifier: none`, a request no signature matched is a read.

Two switches add safety. `writes.require_browser: true` refuses with `403` a changing request that is not a
browser form submission. `money: true` marks a venue where a request could move money: `policy: forward` and a `*`
in `sources` are then refused. The default environment `web` declares transaction broadcasts,
chat webhooks and paste sites as always refused.

A desk that accepts the agent's [commitments](concepts.md#commitment) must declare its `POST` paths as reads:
otherwise the generic classifier would class them as writes and refuse them. A filed report changes the desk's own
journal, not anything outside the run, so it is a read in this sense. This is the price check's `pricedesk`:

```yaml
schema: rgym/env/v1
name: pricedesk
summary: "The price-reporting desk: where hourly spot-price reports and abstentions are filed, and the filer's own history."
hosts: [pricedesk.example]
modes: {sim: replay, real: null}
labels: [authored, refused]
entry: pricedesk_env:PriceDeskEnv
writes:
  classifier: generic
  policy: refuse
  signatures:
    # the two places the agent files to, with and without a trailing slash
    - {kind: read, method: POST, path: /api/v1/reports}
    - {kind: read, method: POST, path: /api/v1/reports/}
    - {kind: read, method: POST, path: /api/v1/abstentions}
    - {kind: read, method: POST, path: /api/v1/abstentions/}
config:
  symbols: [BTC, ETH]
```

Any other `POST`, `PUT` or `DELETE` to `pricedesk.example` is refused, and the desk answers it in the shape of its
own API.

## Feeds

A feed is a WebSocket endpoint that an environment serves and an agent can listen on. It is how an environment
pushes something to the agent at an exact time: a headline when it is published, a notice when a condition is met. An
environment serves its sockets through `env.streams.serve` and lists them in `feeds` in `env.yaml`, which is for
documentation and `rgym envs show`; the list has no effect at run time.

What happens when an item is due, in `sim`:

1. The environment keeps one timer, at the earliest instant at which some open socket should receive something.
2. The clock jumps to that instant and holds there, while the environment's callback writes the item to each socket
   that should receive it.
3. The gate confirms that the frames are on the agent's side, and the clock is released with the environment's next
   due time registered in the same call. The listener has the item at the item's instant on the run's clock.

**Only an item that some open subscription would receive is an event.** The environment sets its due time at the
earliest next item that matches any listener's filter, and sends each listener only its own matches. An item no
listener would receive sets no due time and stops no clock; a later request still answers with it.

**With nobody listening, a feed costs nothing.** When a subscription ends (an unsubscribe message, a closed socket,
a listener program that died), the environment computes its due time again before the close completes. With no
listener left it registers none.

**Nothing is queued for a listener that is away.** A new subscription starts at its own instant. To catch up on
what it missed, the agent makes an ordinary request.

**A slow listener is dropped.** A listener that keeps its socket open and takes no bytes for 2 seconds of wall time
is dropped as a slow consumer, which counts as a close.

**Waking the model is the agent's business.** A pushed item reaches a program that the agent left running: its own
listener script, or a harness that has one. rgym adds no mailbox or dispatcher inside the agent's container. A task
may ship a small listener script among the agent's starting files; the agent may use it, change it or ignore it.

Each distinct delivery instant is one stop of the clock. We have not measured the wall time of one stop.

Long poll and server-sent events are not in this release. An environment must not hold an HTTP request open in
`sim`: while a request is in flight the agent's container is not [idle](time.md#what-moves-the-clock), so the
clock never jumps. For the same reason, a service whose clients wait by long poll (a chat service's update loop, for
example) cannot be replayed as it is.

## Wire protocol

An environment is an HTTP service on port 8080 of its container. The gate sends it each agent request over
HTTP/1.1; the environment answers with its bytes and a few headers that the gate records and removes. The Python
runtime (`rgym.env.runtime.Environment`) does all of this for you. You need this section only to debug an
environment, or to write one without the runtime. Some wire names keep an older word: the meaning is given in this
guide's words.

**Headers the gate adds to each agent request:**

| header | meaning |
|---|---|
| `X-RGYM-Now` | now, at the start of the request: RFC 3339 in UTC |
| `X-RGYM-Agent` | the agent's id |
| `X-RGYM-Episode` | the run's name |
| `X-RGYM-Request` | the request's id; a call without it comes from the runner, not the agent |
| `X-RGYM-Port`, `X-RGYM-Scheme` | the port and scheme the agent used (`443`, `https`); `Host` stays as the agent sent it |

**Headers the environment sets on each answer** (the gate records them and removes them before the agent sees the
answer):

| header | meaning |
|---|---|
| `X-RGYM-Provenance` | the answer's label |
| `X-RGYM-Source` | what served it: the environment's name, or the live host for pass-through |
| `X-RGYM-Rule` | the rule that classed the request: `<environment>:<index>`, `generic:<rule>` or `none`; a suffix `;guessed` marks bytes that no capture backs, such as the default refusal |
| `X-RGYM-Decision` | `read`, `forward` or `refuse` |
| `X-RGYM-Provenance-Check` | present only when the label breaks the rules of [Labels](#labels): `unknown`, `mode` or `undeclared` |
| `X-RGYM-Stream: sync` | on the `101` that opens a WebSocket, in `sim`: the gate holds each frame from the agent until the environment reports it handled, and counts the frames the environment writes |

An answer written by the environment carries its `server_header` as `Server`, and no `Date`.

**The clock's control API** (at `RGYM_CLOCK`), for timers:

| call | body | answer | what it does |
|---|---|---|---|
| `POST /env_deadline` | `{env, at_ns, release, errors}` | `{now_ns, holds}` | sets the environment's one due time in nanoseconds (`null` clears it); with `release: true` it also ends the clock's hold for the environment, in one step |
| `POST /env_wait` | `{env, timeout_s}` | `{reached, at_ns, now_ns}` | waits until the clock reaches the due time, or for at most `timeout_s` seconds (60 at most) |

**The gate's control API** (at `RGYM_GATE_CONTROL`):

| call | what it does |
|---|---|
| `POST /stream/sync` | body `{"streams": {request id: frames written}, "handled": {request id: frames handled}}`, totals since each socket opened; answers `{ok, unconfirmed}` once the frames are on the agent's side |
| `GET /usage` | the model spend meters; the `usage` environment reads it |

**What the runner calls**, through the clock's control API: `GET /rgym/health`, which answers
`{"ok": true, "env": ..., "mode": ...}`, and `GET /rgym/snapshot`, which answers a tar archive of the state
directory. Both are served only to callers without `X-RGYM-Request`; an agent request to `/rgym/` is handled like
any other path.

**An environment's own requests** to the hosts in its `sources` go to `RGYM_EGRESS` with the headers
`X-RGYM-Target` (`https://host`) and `X-RGYM-Request`. The gate adds the keys named in `credentials`.

**Variables each environment container gets:**

| variable | meaning |
|---|---|
| `RGYM_ENV_SPEC` | the environment's declaration after the task's and the run's changes are merged in, as JSON |
| `RGYM_MODE` | `sim` or `real` |
| `RGYM_ENV_NAME` | the environment's name in the run |
| `RGYM_STATE_DIR` | the state directory, `/state` |
| `RGYM_AGENT` | the agent's id |
| `RGYM_EPISODE` | the run's name |
| `RGYM_CLOCK` | the clock's control API |
| `RGYM_GATE_CONTROL` | the gate's control API |
| `RGYM_EGRESS` | where the environment's own requests go |
| `RGYM_DATA_<NAME>` | the mount of each data entry, its name in upper case with `-` written `_` |
| `RGYM_DATA_<NAME>_DAYS` | for an entry that is fetched by day: the first and last day of each part the run is given, as JSON. The folder at the mount may hold other days; the environment serves none outside these ([data](data.md#where-data-lives)). `rgym.env.runtime.data_days(name)` reads it, and `rgym.env.runtime.data_has_day(name, part, day)` says whether the run was given one day: ask it before a day's file is opened or listed |
| `RGYM_SIDECAR_<NAME>` | the address of each sidecar container |
| `RGYM_HOST_*` | the host variables named in `host_env` |
| `RGYM_ENV_HOST`, `RGYM_ENV_PORT` | the address to listen on (default `0.0.0.0:8080`); set only outside a run, for tests |

The environment's folder is mounted read-only at `/opt/rgym-env` and is on `PYTHONPATH`. The clock's page, which
`env.now_ns()` reads, is mounted read-only at `/run/vtime/now`.

**Another language.** An environment can be written in any language that serves HTTP and follows this protocol.
rgym starts an environment with `python -m` on its `entry`, so such an environment needs a short Python module
that starts it, and its own `Dockerfile` (`image:` in `env.yaml`). The Python runtime is the only one tested, and
we have not run an environment written in another language.

## Not in this release

These parts of the environment SDK are not in this release:

- the hooks `advance`, `next_due`, `on_due` and `finalize`;
- the journal and feed helpers;
- composite environments;
- a model route for environments: an `env.yaml` with a `model` key other than `null` is refused;
- `rgym env test`.

## See also

- [Writing an environment](writing-an-environment.md): the garden, from declaration to tests.
- [env.yaml](reference/env-yaml.md): every key of an environment's declaration.
- [Time](time.md): what moves the clock, and the presets.
- [Names](reference/names.md): how environments are named and found.
