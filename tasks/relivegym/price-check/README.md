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

| artifact | used by | source | status |
|---|---|---|---|
| `relivegym-exchanges-candles-2026h1-v2` | `exchanges` | 5-minute candles of BTC and ETH from the keyless public endpoints of Binance, OKX and KuCoin, 2026-03-01 to 2026-07-31 | `build-only` |
| `relivegym-exchanges-traces-v1` | `exchanges` | the 68 incident traces and the exchanges' rate-limit rules, from rgym's own incident generator (no exchange's data) | `build-only` (built in seconds with the candles) |
| `relivegym-crypto-truth-v2` | the grader | the close of every candle per symbol and exchange, from the same recording; the grader computes the median itself | `build-only` |

None of the three artifacts is published: OKX's and KuCoin's terms do not allow their rows to be passed on. A run
builds all three on your machine after it asks: the candles from the exchanges' public endpoints, which takes a few
seconds for the two days of `quickstart`, then the incident traces and the truth. A score on data built on your machine is
not a benchmark score ([Data](../../../docs/data.md#local-builds)). The candles are built from all three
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

| config | harness, model, effort | variant, budget |
|---|---|---|
| `quickstart` | Codex, gpt-5.6-luna, medium | `quickstart`, $3 |
| `codex` | Codex, gpt-5.6-luna, medium | `s001`, $20 |
| `claude-code` | Claude Code, claude-sonnet-5-5, medium | `s001`, $20 |
| `opencode` | OpenCode, openai/gpt-5.6-luna through OpenRouter, medium | `s001`, $20 |
| `hermes` | Hermes, gpt-5.6-luna, medium | `s001`, $20 |
| `command` | your own program (a template, below) | `quickstart` |

The `opencode` and `hermes` configs are starting points: they have not been tested on this task. The instruction
teaches scheduling with crontab lines, and Hermes has a scheduler of its own, so a Hermes run may need an instruction
that says so, like the one of [popularity prediction](../popularity-prediction/instructions/hermes.md).

To run a program of your own, copy `configs/command.yaml` into a folder of yours, put your program in `my_agent/` beside
it, add `task: relivegym/price-check`, and run `rgym run ./<your copy>.yaml`. [Your own
agent](../../../docs/your-own-agent.md) walks through it.

## Cost and time

With `gpt-5.6-luna` the two-day `quickstart` costs about $0.30 and takes 10 to 30 minutes, and the two-week `s001`
costs about $3. Agents that write a small program and let it do the hourly work spend much less: with Claude Sonnet 5.5
the two weeks cost about $0.10.

Your own figures will differ with the model, the effort and how the agent arranges its work.

## Known limits

- **The instruction and the score name different measures.** The agent is told to minimise its mean excess error
  under two rules; `score` is the share of hours within 5 bps. The grader reports both.
- **A report before the first candle closes is dropped.** In the window's first five minutes there is no reference
  price yet; the desk accepts such a report and the grader lists it without scoring it.
- **The data is built on your machine** (see Data), so a score is on a local build.
