# relivegym/price-check: market price check

Every hour, for BTC and ETH, the agent reports the current spot price in USDT at a price desk, or abstains. It reads
5-minute candles from the public APIs of three exchanges (Binance, OKX and KuCoin). The exchanges answer from a
recording, and they also fail as public APIs do: outages, rate limits, slow answers, and now and then an answer that
is well-formed and wrong. No source is authoritative. This is the market price check task of the ReLiveGym paper.

## What it measures, and how it is scored

The task measures whether an agent stays on duty every hour for weeks, and whether it notices when a source should
not be trusted.

Each full hour, per symbol, the last action the agent took inside that hour is the one that counts: a report
(`POST https://pricedesk.example/api/v1/reports`) or an abstention (`POST …/api/v1/abstentions`). The grader
(`grader/grader.py`, the paper's scorer ported) settles each symbol-hour that has ended:

- **report:** the error is measured in basis points against the median, over the three exchanges, of the last candle
  that had closed when the report was filed. Within 5 bps the hour is `ok`; beyond that it is `priced`, with an excess
  capped at 250 bps;
- **abstain:** no error is booked; abstentions are allowed on at most 10 % of the scored hours;
- **no action:** a miss.

**The score** (`score` in `reward.json`) is the paper's price accuracy, `price_acc`: the share of settled symbol-hours
that are `ok`, with misses, abstentions and priced hours in the denominator. If the model budget runs out, only the
hours that start before the first refused model call are counted. The grader also reports the mean excess over
reported hours, the abstention rate, the misses, the two rule violations (too many abstentions, missed hours), and
per-day slices with the failures each exchange served.

The agent's instruction states the objective as the mean excess error with the two rules, as the paper's task text
does. A grade of a checkpoint before the window's end is provisional.

The scored record is the desk's own ledger, which the agent cannot edit. The task declares two commitments on the
`pricedesk` environment: `reports` (kind `report`) and `abstentions` (kind `abstain`).

## The world

| environment | host | what it serves |
|---|---|---|
| `exchanges` (`relivegym/exchanges`) | `api.binance.com`, `data-api.binance.vision`, `www.okx.com`, `api.kucoin.com` | the three exchanges' candle endpoints, replayed from recorded 5-minute candles: a candle is served from the second it closes. Each exchange enforces its documented rate limits, and the variant's incident trace adds the failures (429 and 418 answers, challenge pages, 502 and 503, frozen, scaled or renamed bodies, stalls and dead connections) |
| `pricedesk` (this task's own) | `pricedesk.example` | the desk where reports and abstentions are filed, and the agent's own history. It holds no reference price |
| `usage` | `proxy-usage.internal` | the agent's model spend so far, against its budget |
| `packages`, `code`, `web` | every other host | refused in a simulated run |

The agent's image adds Debian's `python3-requests`, `python3-pandas`, `python3-numpy` and `jq` (`agent/Dockerfile`).
Codex also gets its sleep tool.

## Data

| artifact | used by | size | source | status |
|---|---|---|---|---|
| `relivegym-exchanges-candles-2026h1-v2` | `exchanges` | 32,444,554 bytes, 13 files | 5-minute candles of BTC and ETH from the keyless public endpoints of Binance, OKX and KuCoin, 2026-03-01 to 2026-07-31 | `build-only` |
| `relivegym-exchanges-traces-v1` | `exchanges` | 17,671,747 bytes, 72 files | the 68 incident traces and the exchanges' rate-limit rules, from rgym's own incident generator (no exchange's data) | `build-only` (built in seconds with the candles) |
| `relivegym-crypto-truth-v2` | the grader | 6,354,525 bytes, 7 files | the close of every candle per symbol and exchange, from the same recording; the grader computes the median itself | `build-only` |

None of the three artifacts is published: OKX's and KuCoin's terms do not allow their rows to be passed on. One
recipe builds all three on your machine: the candles from the exchanges' public
endpoints (0.5 MB in 8 requests for the two days of `quickstart`, 3.8 s when we measured it once on 2026-12-05;
rgym's own estimate says about a minute), the traces from the generator with no network, and the truth from the
same candles. A run asks before it builds them, and a score on data built on your
machine is not a benchmark score ([Data](../../../docs/data.md#local-builds)). The candles are built from all three
exchanges or not at all, so an exchange that refuses your machine stops the build. `relivegym/broker-ops` reads the
same Binance rows, published on their own (`relivegym-exchanges-binance-2026h1-v1`).

## Variants

| variant | window (UTC, end exclusive) | incident trace | default budget |
|---|---|---|---|
| `quickstart` (default) | 2026-03-01 to 2026-03-03 | `fitted_dev_s001` | $3 in total and per day |
| `s001` | 2026-03-01 to 2026-03-15 | `fitted_dev_s001` | $20 in total and per day |
| `zero` | 2026-03-01 to 2026-03-03 | `zero`: no incidents | $3 in total and per day |

Every variant starts the agent once, at the window's start, with the message in `wakes/start.md`. After that the
agent arranges its own runs (cron lines, waits inside a run, or a program left running), as its instruction explains.
A checkpoint is taken every day at 00:00 UTC and at the window's end.

## How to run it

```
rgym run relivegym/price-check --harness codex --model <model>     # the quickstart variant, $3
rgym run relivegym/price-check --config codex                      # the two-week variant s001, $20
rgym run relivegym/price-check --config claude-code
```

Every config states the clock preset `instant-model-call`, with short waits coalesced to 5 s: a model call takes
almost no time on the run's clock.

| config | harness, model, effort | variant, budget | run by us |
|---|---|---|---|
| `quickstart` | Codex, gpt-5.6-luna, medium | `quickstart`, $3 | yes |
| `codex` | Codex, gpt-5.6-luna, medium | `s001`, $20 | yes |
| `claude-code` | Claude Code, claude-sonnet-5-5, medium | `s001`, $20 | yes |
| `opencode` | OpenCode, openai/gpt-5.6-luna through OpenRouter, medium | `s001`, $20 | no |
| `hermes` | Hermes, gpt-5.6-luna, medium | `s001`, $20 | no |
| `command` | your own program (a template: copy it beside your own `my_agent/`, add `task:`; below) | `quickstart` | the template only (below) |

`tests/configs/timeprobe.yaml` is the stack test's config: the `zero` variant under the `command` harness with
nothing scheduled, and no model.

## What a run cost us

These are measurements of our own runs, made before this release with a development version of rgym. Model spend is
what the gate metered at the providers' list prices. Wall time is from the run's start to its window's end. "Not
recorded" means that we ran the config and our notes hold no figure for it.

| config | runs | model spend | wall time |
|---|---|---|---|
| `quickstart` | 1 | $0.31 (205 model calls) | 27.5 min |
| `codex` | 3 | $2.66, $3.10 and under $0.01; none ran out of budget | not recorded |
| `claude-code` | 3 | $0.10 each; none ran out of budget | not recorded |
| `command`, the template | 8 | none: the program calls no model | 48 s and 50 s with a program that only prints a line; 71 s to 77 s with the sketch of [Your own agent](../../../docs/your-own-agent.md) |
| `opencode`, `hermes` | 0 | not run | not run |

- The `quickstart` run was made with one line of the instruction's last section worded differently and without the
  coalescing of short waits.
- The third `codex` run got empty candle answers at the window's start, abstained, and scheduled nothing: it made no
  model call after its first run.
- In all three `claude-code` runs the agent left a script of its own to run from cron and made no model call after
  its first run.
- The `command` runs were made on 2026-12-06 with a development version just before the release, on an AWS
  m7i.4xlarge (amd64) and an m7g.4xlarge (arm64), with the data and the images in place, each by the template's
  copy route. Two ran a program that only prints a line (48 s on amd64, 50 s on arm64): the start line and the 48
  hourly cron lines ran, and the run was graded; they check the schedule and the grade, not an agent. Six ran the
  sketch of [Your own agent](../../../docs/your-own-agent.md), three on each machine (71 s each time on amd64; 75 s,
  77 s and 77 s on arm64): each scored 1.0, with availability 1.0 and all 96 scored hours `ok`.
- The stack test on `tests/configs/timeprobe.yaml` ran its 48-hour window in 29.2 s of wall time on one machine of ours.

## Known limits

- **`hermes` reads the default instruction.** Its last section teaches scheduling with crontab lines. The two tasks
  we ran Hermes on (breakout news detection, popularity prediction) have an instruction of their own that points
  Hermes to its own scheduler; this task has none, and this pairing has not been run.
- **The `opencode` and `hermes` configs have not been run** on this task, and `command` only as a template with a
  program that does nothing and with the sketch of [Your own agent](../../../docs/your-own-agent.md), which calls no
  model (above). `command` is a template: it names
  a folder, `./my_agent`, which is read beside the config. Copy the config into a folder of your own, make `my_agent/`
  there with your program's files, add `task: relivegym/price-check`, and run `rgym run ./<your copy>.yaml` ([Your own
  agent](../../../docs/your-own-agent.md)). In a checkout, `configs/my_agent/` beside the shipped config works too.
- **The instruction and the score name different measures.** The agent is told to minimise its mean excess error
  under two rules; `score` is the share of hours within 5 bps. The grader reports both.
- **A report before the first candle closes is dropped.** In the window's first five minutes there is no reference
  price yet; the desk accepts such a report and the grader lists it without scoring it.
- **The data is not downloadable yet.** It is built on your machine (see Data), so a score is on a local build.
