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

| artifact | used by | source | status |
|---|---|---|---|
| `relivegym-newswire-ccnews-v3` | `newswire` | a full-text index of 8,491,302 English news articles from Common Crawl's CC-NEWS, crawled 2026-03-01 to 2026-07-07 | `public` (`SaharaAI-ML/rgym-news-ccnews`) |
| `relivegym-polymarket-2026h1-v3` | `questions` | one SQLite store of 1,126 Polymarket markets crawled from Polymarket's public API (shared with two others of the 8 tasks in the ReLiveGym paper) | `public` (`SaharaAI-ML/rgym-polymarket`) |
| `relivegym-resolution-truth-v2` | the grader | for each of the 180 roster questions: whether and when it resolved, its answer, and the moment it was decided | `public` (`SaharaAI-ML/rgym-polymarket`) |

A run fetches all three from Hugging Face after it asks (the truth when the run is graded), and checks every file against
its manifest. The news index is about 34 GB; it is fetched once and serves all three news tasks. There is no recipe to
build these artifacts: if the download fails, the run stops and says why. To use a copy you already have, put it in place
with `rgym debug data link NAME DIR` ([Data](../../../docs/data.md#where-data-lives)).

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

| config | harness, model, effort | variant, budget |
|---|---|---|
| `quickstart` | codex, gpt-5.6-luna, medium | quickstart, $3 |
| `codex` | codex, gpt-5.6-luna, medium | e1, $20 |
| `claude-code` | claude-code, claude-sonnet-5-5, medium | e1, $20 |
| `opencode` | opencode, openai/gpt-5.6-luna through OpenRouter, medium | e1, $20 |
| `hermes` | hermes, gpt-5.6-luna, medium | e1, $20 |
| `command` | your own program (a template, below) | quickstart |

The `opencode` and `hermes` configs are starting points: they have not been tested on this task. The instruction
teaches scheduling with crontab lines, and Hermes has a scheduler of its own, so a Hermes run may need an instruction
that says so, like the one of [popularity prediction](../popularity-prediction/instructions/hermes.md).

To run a program of your own, copy `configs/command.yaml` into a folder of yours, put your program in `my_agent/` beside
it, add `task: relivegym/resolution-detection`, and run `rgym run ./<your copy>.yaml`. [Your own
agent](../../../docs/your-own-agent.md) walks through it.

## Cost and time

The two-day `quickstart` with `gpt-5.6-luna` costs about $0.80 and takes about an hour. A 45-day window costs $15 to $20
with the models in the shipped configs, and some runs reach the $20 budget before the window ends. The run then goes on
without model calls, and the score suffers.

Your own figures will differ with the model, the effort and how the agent arranges its work.

## Known limits

- The two-day quick start shows that everything works; few questions are decided inside it, and a claim on a
  question that does not resolve inside the window counts as a false alarm, so its score says little about the
  45-day task.
- A run that spends its budget goes on without model calls, and its score suffers; on the 45-day windows this
  can happen (above).
- The agent is not told the window, the roster's size, or that the world is a replay.
- The desk checks a cited `news_id` for shape only (64 lowercase hex characters); citations are not scored.
- The question texts are Polymarket's, quoted verbatim.
