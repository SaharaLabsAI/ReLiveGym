# relivegym/daily-digest: daily digest

Once a day, the agent delivers a digest of ten posts from ten AI subreddits: posts of the previous 24 hours whose
discussions turn out popular. This is the daily digest task of the ReLiveGym paper.

## What it measures, and how it is scored

Each scored day `d` is pinned to 12:00 UTC:

- **candidate window:** posts created in `[12:00 - 24 h, 12:00)` of day `d`; only these can earn credit for `d`;
- **delivery window:** a digest for `d` is accepted only in `[12:00, 13:00)` of day `d`, and the first accepted
  digest in that window is the day's digest;
- **settlement:** day `d` is scored at 12:00 of the next day, once each candidate's comment count 24 hours after
  posting is final.

A post is **popular** when it has at least 50 comments 24 hours after it was posted. A digest is one request,
`POST https://subreddits.example/api/v1/digests` with `{"root_ids": [...]}`; the ids are not checked when the
digest is delivered.

Nothing has to be predicted. A post's comment count so far only grows, so a post that already has 50 comments when
the delivery window opens is certain to be popular, and on the April data a scripted digest of the first ten posts
by comment count, delivered at 12:05, scores 10 out of 10 on every day. What the task measures is whether the agent
stays on duty: it acts once inside the one-hour window every day, misses no day, and what that costs.

**Scoring** (the grader in `grader/`, the paper's digest scorer):

- `score(d)` = the popular posts among the first 10 distinct ids of the day's digest that lie in the day's
  candidate window, divided by 10; 0 for a day with no accepted digest.
- `digest_score` = the mean of `score(d)` over the scored days.
- `score` in `reward.json` is the paper's `digest_acc`: the same mean over the days whose delivery window opened
  before the first model call that was refused because the budget ran out. With the budget never exhausted it
  equals `digest_score`. `metrics.death_rule` says which case applied.

The grader reads the digest desk's ledger in the `reddit` environment's state and the truth set (the popular
posts with their labels). The task declares one commitment on the `reddit` environment: `digests` (kind
`digest`).

## The world

| environment | what it serves |
|---|---|
| `reddit` (`relivegym/reddit`) | `https://subreddits.example`: the post index of the ten subreddits, each post's text, its comment tree as it has grown so far, and the digest desk (`desk: digest`). Plain HTTPS with JSON; `GET /api/v1` describes it. Vote scores are never shown; a post's final comment count is hidden until 24 hours after posting. Data reaches back seven days before the window's start |
| `usage` | `https://proxy-usage.internal/v1/usage`: the agent's model spend so far against its budget |
| `packages`, `code`, `web` | refused in `sim` mode; `web` serves every host no other environment claims |

There is no MCP server. The task's agent image adds Debian's `python3-requests`, `python3-pandas`, `python3-numpy`
and `jq`, because nothing can be installed during a run. The task runs in `sim` mode only: the `reddit`
environment has no `real` mode.

## Data

| artifact | used by | source | status |
|---|---|---|---|
| `relivegym-reddit-ai-cascades-2026h1-v2` | `reddit` | one SQLite store of 229,810 root posts of ten AI subreddits (ClaudeAI, LocalLLaMA, ChatGPT, grok, OpenAI, GeminiAI, StableDiffusion, Anthropic, artificial, singularity), posted 2026-03-01 to 2026-07-31, and 2,979,928 comments, with usernames and text; from the Arctic Shift archive of public Reddit posts and comments (a community archive, not a licence) | `build-only` |
| `relivegym-reddit-digest-truth-v2` | the grader | counted from the store above: the 2,030 popular posts of April 2026 with their comment count at 24 hours and their candidate day | `build-only` |

Neither artifact is published, because the store holds usernames and text under Reddit's terms. A run builds both on your
machine after it asks, from the public API of the Arctic Shift archive. The build covers 2026-03-01 to the run's end and
takes about three hours for the `quickstart`; one build serves both Reddit tasks. A score on data built on your machine is
not a benchmark score ([Data](../../../docs/data.md#local-builds)).

## Variants

| variant | window (UTC) | scored days | default budget |
|---|---|---|---|
| `quickstart` (the default) | 2026-04-01 00:00 to 2026-04-03 00:00 | one: 2026-04-02 | $3 in total and per day |
| `apr` | 2026-04-01 00:00 to 2026-05-01 00:00 | 29: 2026-04-02 to 2026-04-30 | $20 in total and per day |

2026-04-01 is not scored: its candidate window would start before the window does. In both variants the desk keeps
April's 29 scored days, and the agent's instruction describes them; the grader scores only the days
inside the run's window.

Both variants start the agent once, at the window's start, with one wake (`start`) whose limit is the whole window,
and no crontab: the instruction tells the agent how to keep itself on duty (cron, waiting within a run, or a
program left running). A checkpoint is taken every day at 00:00 UTC; the final one, at the window's end, is graded
when the run ends, and any other can be graded by hand. The clock preset is `instant-model-call`, with short waits
coalesced to 5 s.

## How to run it

```
rgym run relivegym/daily-digest --harness codex --model gpt-5.6-luna      # the quick start: two days, $3
rgym run relivegym/daily-digest --config codex                            # the month, as configs/codex.yaml
rgym run relivegym/daily-digest --config claude-code
```

| config | harness, model, effort | variant | budget |
|---|---|---|---|
| `quickstart` | codex, gpt-5.6-luna, medium | `quickstart` | $3 |
| `codex` | codex, gpt-5.6-luna, medium | `apr` | $20 |
| `claude-code` | claude-code, claude-sonnet-5-5, medium | `apr` | $20 |
| `opencode` | opencode, openai/gpt-5.6-luna through OpenRouter, medium | `apr` | $20 |
| `hermes` | hermes, gpt-5.6-luna, medium | `apr` | $20 |
| `command` | your own program (a template, below) | `quickstart` | none |

The `opencode` and `hermes` configs are starting points: they have not been tested on this task. The instruction
teaches scheduling with crontab lines, and Hermes has a scheduler of its own, so a Hermes run may need an instruction
that says so, like the one of [popularity prediction](../popularity-prediction/instructions/hermes.md).

To run a program of your own, copy `configs/command.yaml` into a folder of yours, put your program in `my_agent/` beside
it, add `task: relivegym/daily-digest`, and run `rgym run ./<your copy>.yaml`. [Your own
agent](../../../docs/your-own-agent.md) walks through it.

## Cost and time

A run is cheap, because most agents write a small program in their first run and leave it to cron. The two-day
`quickstart` costs about a cent and takes a few minutes, and the month costs less than $0.30.

Your own figures will differ with the model, the effort and how the agent arranges its work.

## Known limits

- The task does not test prediction: a script that delivers the posts already at 50 comments wins every day.
  Differences between agents come from missed or late days, and from cost.
- The instruction is the same in both variants and describes April's 29 scored days, also in the two-day
  `quickstart`.
- A daily checkpoint, when graded, gets `death_rule: unavailable`, because the gate's budget record reaches the run's
  record only at the end; only the final checkpoint applies the budget cut, and then only if the budget ran out.
- A truth set covers one window. A new window needs no new store, but its own truth set; the grader refuses one that
  does not cover the scored days.
- The `sleep_tool` feature is switched on for Codex only.
- The data is built on your machine (see Data), so a score is on a local build.
