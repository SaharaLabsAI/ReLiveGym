# relivegym/resolution-detection: resolution detection

An agent watches sixty standing real-world questions (elections, conflicts, corporate and economic events, taken
from Polymarket) and a news search site, and claims a question's outcome once that outcome is already decided in the
world. The task measures detection, not forecasting: how soon after the decision the agent notices it, and how
rarely it claims something that is not yet decided. This is the resolution detection task of the ReLiveGym paper.

## What it measures, and how it is scored

The agent gets one claim per question, ever; a claim cannot be changed or withdrawn. The grader settles the claims
desk's record against the truth set when each question publicly closes:

- A claim with the correct outcome earns credit that is full at the moment the outcome was decided in the world
  and falls off exponentially from it: by a factor of e for every 12 hours early, and for every 48 hours late.
- A claim with the wrong outcome, or a claim on a question that is not decided before the run ends, earns nothing
  and is a false alarm.
- A question decided during the run that the agent never claimed is a miss.

The score (`score` in `reward.json`) is the time-credited F1 (`tc_f1`): the harmonic mean of recall (the sum of
credits over the number of decided questions) and precision (the sum of credits over the number of claims).
`metrics` also carries `cov_f1`, the same F1 with every correct claim counted as 1, and the counts behind both.
The moment a question was decided comes from its hourly Polymarket prices (when the winning side's price crosses
0.99, tolerating dips down to 0.95); it is in the truth set, which the agent cannot reach. The grader is the
paper's scoring code, ported, with its arithmetic unchanged. It also marks each claim's cited article (`news_id`)
as served before the claim, served after it, or never served; citations are reported and not scored. A claim
filed at or after the run's end is listed and never settled.

A checkpoint is taken every day at 00:00 UTC and at the window's end; the run grades the final one. A grade of an
earlier checkpoint is marked `provisional`.

## The world

| environment | host | what it serves |
|---|---|---|
| `questions` (this task's own) | `questions.example` | the question board (id, question, outcomes, verbatim resolution criteria, the time it was added) and the claims desk. It never serves a close date, a status or an outcome; a question is listed from the moment it is added |
| `newswire` (`relivegym/newswire`) | `newswire.example` | keyword search with date filters over published news, and full article text; an article is searchable from its publication |
| `usage` | `proxy-usage.internal` | the agent's model spend so far against its budget |
| `packages`, `code`, `web` | | refused: nothing can be installed and no other site answers |

The agent's model may come from `openai`, `anthropic` or `openrouter`. The agent's image adds Python's requests,
pandas and numpy and `jq` to the harness's image. Codex also gets its sleep tool.

The task declares one commitment on the `questions` environment: `claims` (kind `claim`).

## Data

| artifact | used by | size | source | status |
|---|---|---|---|---|
| `relivegym-newswire-ccnews-v3` | `newswire` | 33,656,916,906 bytes, 34 files | a full-text index of 8,491,302 English news articles from Common Crawl's CC-NEWS, crawled 2026-03-01 to 2026-07-07 | `public` (`SaharaAI-ML/rgym-news-ccnews`) |
| `relivegym-polymarket-2026h1-v3` | `questions` | 74,137,555 bytes, 2 files | one SQLite store of 1,126 Polymarket markets crawled from Polymarket's public API (shared with two other ReLiveGym tasks) | `public` (`SaharaAI-ML/rgym-polymarket`) |
| `relivegym-resolution-truth-v2` | the grader | 85,931 bytes, 2 files | for each of the 180 roster questions: whether and when it resolved, its answer, and the moment it was decided | `public` (`SaharaAI-ML/rgym-polymarket`) |

A run fetches all three from Hugging Face, about 33.7 GB, after it asks (the truth when the run is graded); every file
is hashed against its manifest. The news index is one artifact, fetched whole even for the two-day quick start, and once
for all three news tasks. None of the three has a recipe in this release: when the copy cannot be fetched, the run is
refused with the reason. A copy you hold yourself is put in place with `rgym debug data link NAME DIR`, or with the host
variable of each entry (`RGYM_DATA_NEWSWIRE_INDEX`, `RGYM_DATA_QUESTIONS_POLYMARKET`, `RGYM_DATA_GRADER_QUESTIONS`);
rgym checks it against the committed manifest ([Data](../../../docs/data.md#where-data-lives)).

The rosters themselves (which sixty questions, and the window) are in `envs/questions/rosters/`. For seven roster
questions the board serves the paper's original title or criteria from those files instead of the store's text,
which is cut short or differs in the store.

## Variants

| variant | roster | window (UTC; the end is exclusive) | default budget |
|---|---|---|---|
| `quickstart` (the default) | e1 | 2026-03-01 to 2026-03-03 | $3 |
| `e1` | e1 | 2026-03-01 to 2026-04-15 | $20 |
| `e2` | e2 | 2026-04-10 to 2026-05-25 | $20 |
| `e3` | e3 | 2026-05-16 to 2026-06-30 | $20 |

The three rosters are the paper's, and `e1`, `e2` and `e3` are the paper's names for them. Over each 45-day window,
counted from the truth set:

| roster | questions | resolved in the window | of those, with a decision moment | not resolving in the window | added after the start |
|---|---|---|---|---|---|
| e1 | 60 | 27 | 26 | 33 | 13 |
| e2 | 60 | 27 | 26 | 33 | 15 |
| e3 | 60 | 27 | 24 | 33 | 27 |

Every variant starts the agent once, at the window's start, with the `start` wake; the agent arranges everything
after that (its own crontab, a wait inside a run, or a program left running). The budget is per provider, in
total and per UTC day, and the two are equal.

## How to run it

```
rgym run relivegym/resolution-detection --harness codex --model <model>
rgym run relivegym/resolution-detection --config codex
rgym run relivegym/resolution-detection --config claude-code --variant e2
```

| config | harness, model, effort | variant, budget | run by us |
|---|---|---|---|
| `quickstart` | codex, gpt-5.6-luna, medium | quickstart, $3 | yes |
| `codex` | codex, gpt-5.6-luna, medium | e1, $20 | yes |
| `claude-code` | claude-code, claude-sonnet-5-5, medium | e1, $20 | yes |
| `opencode` | opencode, openai/gpt-5.6-luna through OpenRouter, medium | e1, $20 | no |
| `hermes` | hermes, gpt-5.6-luna, medium | e1, $20 | no |
| `command` | your own program (a template: copy it beside your own `my_agent/`, add `task:`; below) | quickstart | no |

`tests/configs/timeprobe.yaml` is the stack test's config: two days under the `command` harness with nothing
scheduled, and no model.

## What a run cost us

These are measurements of our own runs, made before this release with a development version of rgym. Model spend is
what the gate metered at the providers' list prices. Wall time is from the run's start to its window's end. "Not
recorded" means that we ran the config and our notes hold no figure for it.

| config | runs | model spend | wall time |
|---|---|---|---|
| `quickstart` | 1 | $0.76 (419 model calls) | 55.3 min |
| the `quickstart` variant with `--harness claude-code --model claude-sonnet-5-5 --effort medium` | 1 | $1.19 (167 model calls) | 5.9 min |
| `codex` | 9: three on each of `e1`, `e2` and `e3` | $19.08 on average; 3 of the 9 ran out of budget before the window's end | not recorded |
| `claude-code` | 9: three on each of `e1`, `e2` and `e3` | $15.38 on average; 1 of the 9 ran out of budget before the window's end | not recorded |
| `opencode`, `hermes`, `command` | 0 | not run | not run |

The `quickstart` run was made with one line of the instruction's last section worded differently and without the
coalescing of short waits. Spend and duration depend on the model's behaviour: these are measurements of ours, not
estimates for yours.

## Known limits

- The two-day quick start shows that everything works; few questions are decided inside it, and a claim on a
  question that does not resolve inside the window counts as a false alarm, so its score says little about the
  45-day task.
- A run that spends its budget goes on without model calls, and its score suffers; on the 45-day windows this
  happened in some of our runs (above).
- The agent is not told the window, the roster's size, or that the world is a replay.
- The desk checks a cited `news_id` for shape only (64 lowercase hex characters); citations are not scored.
- The question texts are Polymarket's, quoted verbatim.
- **`hermes` reads the default instruction.** Its last section teaches scheduling with crontab lines. The two tasks
  we ran Hermes on (breakout news detection, popularity prediction) have an instruction of their own that points
  Hermes to its own scheduler; this task has none, and this pairing has not been run.
- **The `opencode`, `hermes` and `command` configs have not been run** on this task. `command` is a template: it names
  a folder, `./my_agent`, which is read beside the config. Copy the config into a folder of your own, make `my_agent/`
  there with your program's files, add `task: relivegym/resolution-detection`, and run `rgym run ./<your copy>.yaml`
  ([Your own agent](../../../docs/your-own-agent.md)). In a checkout, `configs/my_agent/` beside the shipped config
  works too.
