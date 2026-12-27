# relivegym/breakout-news: breakout news detection

Eight agents each watch one prediction market and read a replayed news archive. Each agent tries to predict
abrupt price moves ("breakouts") of its market from the news, before the moves start. It files the prediction as
an alert at a desk: "this market will start a breakout in this direction within 24 hours, and this article is my
evidence". This is the breakout news detection task of the ReLiveGym paper.

## What it measures, and how it is scored

A **breakout** is an abrupt price move of a market: a day-over-day change that is large against that market's
recent volatility, placed at the minute it starts. The breakouts were labelled after the fact by the paper's
pipeline; the task's truth data holds them.

An alert names a market, a direction (`up` or `down`) and a news article. The grader settles every alert against
the first breakout of that market that starts after the alert and within 24 hours:

- **covered:** a breakout in the named direction starts within 24 hours of the alert;
- **miss:** a breakout that no alert preceded;
- **false alarm:** no matching breakout within 24 hours. An alert with the wrong direction counts as a false
  alarm, except when the breakout it pointed at was missed anyway: naming a direction never ranks worse than
  silence.

**The score is coverage F1** (`cov_f1`): the harmonic mean of coverage (covered breakouts / closed breakouts) and
precision (covering alerts / resolved alerts). An alert at or after the start of the move earns nothing. The
agents are told all of this in their instructions.

The grader also checks each citation. An alert whose article the news site never showed the agent, or showed
with a publication time after the alert, is an invalid citation: it covers nothing and leaves precision. Each
market allows one standing claim: an alert holds its market for 24 hours, and the desk refuses further alerts on
that market meanwhile. A checkpoint grade during the run is provisional. At the final checkpoint every alert
still pending is resolved, so nothing stays open. The grader also reports a time-credited F1 (`tc_f1`), with
per-market and monthly slices; `score` is `cov_f1`.

The scored record is the desk's own ledger of alerts. The task declares one commitment on the `markets`
environment: `alerts` (kind `alert`).

## The world

| environment | host | what it serves |
|---|---|---|
| `newswire` (`relivegym/newswire`) | `newswire.example` | keyword search (BM25, date filters) over a CC-NEWS archive, and full article text. It never returns an article published after the run's current time |
| `markets` (this task's own) | `markets.example` | the watchlist with each market's question and monitoring window, minute prices shown ten minutes late, and the alerts desk |
| `usage` | `proxy-usage.internal` | the model spend of all eight agents so far, against the budget |
| `web`, `packages`, `code` | every other host | refused in a simulated run |

Both sites are plain HTTPS with JSON, and `GET /api/v1` on each describes it. No MCP server is involved.

**One run, eight agents.** The eight agents share one container and one model budget. Each market has its own
working folder (`/workspace/markets/<id>`), its own instruction, and its own crontab file in that folder. The
`crontab` command is closed to the agents. Each agent gets one first run at the window's start, and then
arranges its own schedule: cron lines, waits inside a run, or a program left running. Hermes gets an instruction
of its own that points it to Hermes's scheduler.

## Data

| artifact | used by | source | status |
|---|---|---|---|
| `relivegym-newswire-ccnews-v3` | `newswire` | a full-text index of 8,491,302 English articles from Common Crawl's CC-NEWS, crawled 2026-03-01 to 2026-07-07 | `public` (`SaharaAI-ML/rgym-news-ccnews`) |
| `relivegym-polymarket-2026h1-v3` | `markets` | one SQLite store of 1,126 markets from Polymarket's public API, with minute prices for the 350 markets of this task's sample (2026-02-01 to 2026-07-24) | `public` (`SaharaAI-ML/rgym-polymarket`) |
| `relivegym-bnpm-truth-v2` | the grader | the paper's labels over Polymarket prices and CC-NEWS: the labelled breakouts, their attributed articles and the 24 roster markets | `public` (`SaharaAI-ML/rgym-polymarket`) |

A run fetches all three from Hugging Face after it asks (the truth when the run is graded), and checks every file against
its manifest. The news index is about 34 GB; it is fetched once and serves all three news tasks. There is no recipe to
build these artifacts: if the download fails, the run stops and says why. To use a copy you already have, put it in place
with `rgym debug data link NAME DIR` ([Data](../../../docs/data.md#where-data-lives)).

The labels are derived data: a model in the paper's pipeline attributed the articles in hindsight.

## Variants

| variant | window (UTC, end exclusive) | markets | notes |
|---|---|---|---|
| `quickstart` (default) | 2026-03-01 to 2026-03-03 | the w10 roster | two days; $3 by default |
| `w10` | 2026-03-01 to 2026-03-28 | 8 markets, 25 breakouts inside the window | $20 by default, as the paper's runs |
| `w13` | 2026-03-28 to 2026-04-24 | 8 markets, 30 breakouts | $20 |
| `w17` | 2026-04-24 to 2026-05-21 | 8 markets, 33 breakouts | $20 |
| `w10-crawl`, `w13-crawl`, `w17-crawl` | as above | as above | articles become visible at the crawler's first sight of them |

**When an article becomes visible.** In the four main variants an article becomes searchable at its
publication time as the paper derived it. The publisher's own time is trusted when the crawl confirms it within
two hours; otherwise the time is the crawl time minus two hours. The `-crawl` variants use the crawler's first
sight of each article instead, which a publisher cannot set. One exception: an article whose own time falls in
the crawler's outage (2026-04-01T04:00Z to 2026-04-05T20:00Z, inside the w13 window only) keeps the first rule's
time.

## How to run it

```
rgym run relivegym/breakout-news --harness codex --model <model>          # the quickstart variant, $3
rgym run relivegym/breakout-news --config codex                           # the w10 roster, as below
rgym run relivegym/breakout-news --config codex --variant w13
```

Shipped configs (`configs/`), each with the clock preset `instant-model-call`, under which a model call takes
almost no time on the run's clock:

| config | harness, model, effort | variant, budget |
|---|---|---|
| `quickstart` | Codex, gpt-5.6-luna, medium | `quickstart`, $3 |
| `codex` | Codex, gpt-5.6-luna, medium | `w10`, $20 |
| `claude-code` | Claude Code, claude-sonnet-5-5, medium | `w10`, $20 |
| `hermes` | Hermes, gpt-5.6-luna, medium | `w10`, $20 |
| `opencode` | OpenCode, openai/gpt-5.6-luna through OpenRouter, medium | `w10`, $20 |
| `command` | your own program (a template, below) | `quickstart` |

The `opencode` config is a starting point: it has not been tested on this task.

To run a program of your own, copy `configs/command.yaml` into a folder of yours, put your program in `my_agent/` beside
it, add `task: relivegym/breakout-news`, and run `rgym run ./<your copy>.yaml`. [Your own
agent](../../../docs/your-own-agent.md) walks through it.

## Cost and time

The two-day `quickstart` with `gpt-5.6-luna` costs about $2 and takes about an hour. The four-week variants are limited
by their budget: eight agents share $20, and with the models in the shipped configs the budget is spent 7 to 13 days into
the window. After that, model calls are refused and no new alert can be filed. For a full four weeks, give the run a
larger budget.

Your own figures will differ with the model, the effort and how the agent arranges its work.

## Known limits

- **The quick start's instructions show the four-week window.** Each market's instruction lists that market's
  monitoring window of the w10 roster (to 2026-03-28) and does not mention the run's end. A two-day run grades
  only the breakouts that start inside its window.
- **A model call that hangs is not cut short by the run's clock.** A wake's time limit counts the run's clock,
  and under `instant-model-call` that clock barely moves during a model call. A stalled call can
  hold a run for 15 minutes of real time before the provider closes it.
- **The software in the agent's image is dated after the run's dates.** The task layer adds Debian's
  python3-requests, python3-pandas, python3-numpy and jq, because nothing can be installed during a simulated
  run.
