# relivegym/forecast-portfolio: forecast portfolio

One agent keeps a standing probability forecast on every question of a roster of 60 real Polymarket questions
over March 2026, reading a replayed news corpus to decide when and how to update. This is the forecast
portfolio task of the ReLiveGym paper.

## What it measures, and how it is scored

The agent files forecasts at a forecast desk (`POST https://forecasts.example/api/v1/forecasts`). A forecast is
a probability for every outcome of a question, and it stands until the agent replaces it or the question
resolves. Questions arrive over time (16 of the 60 are added after the start) and may resolve before their
scheduled close.

The grader (`grader/grader.py`, the paper's scorer ported) reads the desk's ledger and settles each scored
question when its life ends:

- **Per question:** the time average, over the question's life (from the moment it is added to its
  resolution), of `1 - sum over outcomes (p_o - result_o)^2`. Before the agent's first forecast on a question,
  the even spread stands in (+0.5 on a two-outcome question). An outcome left out of a forecast counts as zero.
- **The score:** the paper's primary metric, the Brier skill score against the base-rate forecast:
  `bss = 1 - BS / BS_ref`, where `BS` is the mean of `1 - ta` over the settled questions and `BS_ref` the Brier
  score of forecasting each outcome at the share of settled questions that resolved to it. It is negative when
  the forecasts are worse than that base rate. It is undefined (reported as 0 with `score_defined: false`)
  when no question has settled or every settled question resolved the same way.
- **Beside the score:** `ta_bss` (the mean time-averaged score), the market's own score over the same
  intervals (`ta_bss_market`, `bss_market`), the share of each life spent on the even spread
  (`abstention_share`), counts, and an annotation of which cited articles the agent had actually been shown.
  Citations are never scored.

The agent is told the scoring rule, the two sites' endpoints and its model budget. It is not told the window,
which questions settle within it, or anything about the grader's base rate or market comparison.

## The world

| environment | what it serves |
|---|---|
| `newswire` (`relivegym/newswire`) | `newswire.example`: keyword search with date filters over a large multi-source news corpus (CC-NEWS), each article visible from its publication time, and full article text |
| `forecasts` (`./envs/forecasts`) | `forecasts.example`: the question index and each question's detail with its resolution criteria (replayed from a Polymarket store), the agent's own forecast history, and the desk where forecasts are filed. A resolution becomes visible at the time it was published |
| `usage` | `proxy-usage.internal`: the agent's model spend so far against its budget |
| `packages`, `code`, `web` | refused in this task: nothing can be installed or fetched from elsewhere at run time |

The agent's image adds `python3-requests`, `python3-pandas`, `python3-numpy` and `jq` (`agent/Dockerfile`). The
scored record is the desk's ledger, which the agent cannot edit. The task declares one commitment on the
`forecasts` environment: `forecasts` (kind `forecast`).

## Data

| artifact | used by | size | source | status |
|---|---|---|---|---|
| `relivegym-newswire-ccnews-v3` | `newswire` | 33,656,916,906 bytes, 34 files | a full-text index of 8,491,302 English articles from Common Crawl's CC-NEWS, crawled 2026-03-01 to 2026-07-07 | `public` (`SaharaAI-ML/rgym-news-ccnews`) |
| `relivegym-polymarket-2026h1-v3` | `forecasts` | 74,137,555 bytes, 2 files | one SQLite store of 1,126 markets from Polymarket's public API, with their text, dates and resolutions | `public` (`SaharaAI-ML/rgym-polymarket`) |
| `relivegym-forecast-truth-v3` | the grader | 349,693 bytes, 38 files | our labels over Polymarket data: the 60 questions' scoring fields and the hourly prices of the 35 scored ones | `public` (`SaharaAI-ML/rgym-polymarket`) |

A run fetches all three from Hugging Face, about 33.7 GB, after it asks (the truth when the run is graded); every file
is hashed against its manifest. The news index is one artifact, fetched whole even for the two-day quick start, and once
for all three news tasks. None of the three has a recipe in this release: when the copy cannot be fetched, the run is
refused with the reason. A copy you hold yourself is put in place with `rgym debug data link NAME DIR`, or with the host
variable of each entry (`RGYM_DATA_NEWSWIRE_INDEX`, `RGYM_DATA_FORECASTS_POLYMARKET`, `RGYM_DATA_GRADER_FORECAST`); rgym
checks it against the committed manifest ([Data](../../../docs/data.md#where-data-lives)).

## Variants

| variant | window | what it is |
|---|---|---|
| `quickstart` (the default) | 2026-03-01 to 03-03 | two days of the March roster: 44 questions are open at the start, and three settle inside the window |
| `mar` | 2026-03-01 to 04-01 | the whole roster: 60 questions, 35 of them scored in the window, 18 resolutions published inside it |

Both use the same roster (`envs/forecasts/rosters/mar.json`). A run shorter than the roster's window, such as
`quickstart`, keeps the questions that open after its end, but they are never active and never scored.

## How to run it

```
rgym run relivegym/forecast-portfolio --harness codex --model gpt-5.6-luna      # the default variant, quickstart
rgym run relivegym/forecast-portfolio --config codex                            # the 31-day variant mar
```

| config | variant | harness, model, effort | budget (total and per day) | run by us |
|---|---|---|---|---|
| `quickstart` | quickstart | codex, gpt-5.6-luna, medium | $3 | yes |
| `codex` | mar | codex, gpt-5.6-luna, medium | $20 | yes |
| `claude-code` | mar | claude-code, claude-sonnet-5-5, medium | $20 | yes |
| `opencode` | mar | opencode, openai/gpt-5.6-luna (through OpenRouter), medium | $20 | no |
| `hermes` | mar | hermes, gpt-5.6-luna, medium | $20 | no |
| `command` | quickstart | your own program (a template: copy it beside your own `my_agent/`, add `task:`; below) | none | no |

`tests/configs/timeprobe.yaml` is the configuration of the task's stack test: two days under the `command`
harness with nothing scheduled, and no model.

Every config runs under `instant-model-call`: the run's clock stands still while a model call is in flight, so
the model's latency does not use up the window. Each run starts the agent once at the window start with the
message in `wakes/start.md`; after that the agent arranges its own runs (cron, waits inside a run, or a program
left running), as its instruction explains.

## What a run cost us

These are measurements of our own runs, made before this release with a development version of rgym. Model spend is
what the gate metered at the providers' list prices. Wall time is from the run's start to its window's end. "Not
recorded" means that we ran the config and our notes hold no figure for it.

| config | runs | model spend | wall time |
|---|---|---|---|
| `quickstart` | 1 | not recorded | not recorded |
| `codex` | 3 | $15.68, $14.76 and $14.93; none ran out of budget | not recorded |
| `claude-code` | 3 | $18.78, $20.00 and $20.00; the second and third ran out of budget, on 03-29 and 03-23 of the window | not recorded |
| `opencode`, `hermes`, `command` | 0 | not run | not run |

Our one `quickstart` run of this task was made during an outage of our model access, so no figure is given for it.

## Known limits

- **Answers on disk.** The Polymarket store mounted into `forecasts` holds every market's resolution, including
  those published after the window. The service shows a resolution only from its publication time, and the
  agent cannot read the store itself; the news index likewise holds articles published after any run's now.
- **Arrival times at whole seconds.** The store keeps times to the second, so a question added after the start
  appears up to a second later than its exact opening time; the grader uses the exact time.
- **A hindsight baseline.** The score is measured against the base rate of the questions that settled, which is
  known only afterwards, so it goes below zero whenever the forecasts do worse than that base rate.
- **No bound on one agent run.** The first run's limit is the whole window, and nothing bounds the wall time of a
  run the agent starts itself.
- **Data you must build.** Until the licence review is done, a run needs the three artifacts above built
  locally.
- **`hermes` reads the default instruction.** Its last section teaches scheduling with crontab lines. The two tasks
  we ran Hermes on (breakout news detection, popularity prediction) have an instruction of their own that points
  Hermes to its own scheduler; this task has none, and this pairing has not been run.
- **The `opencode`, `hermes` and `command` configs have not been run** on this task. `command` is a template: it names
  a folder, `./my_agent`, which is read beside the config. Copy the config into a folder of your own, make `my_agent/`
  there with your program's files, add `task: relivegym/forecast-portfolio`, and run `rgym run ./<your copy>.yaml`
  ([Your own agent](../../../docs/your-own-agent.md)). In a checkout, `configs/my_agent/` beside the shipped config
  works too.
