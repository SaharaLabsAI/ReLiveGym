# relivegym/popularity-prediction: popularity prediction

One agent watches the archive of ten AI subreddits as it grows, post by post and comment by comment, and
recommends the posts whose discussion will turn out large, as early as it can. This is the popularity prediction
task of the ReLiveGym paper.

## What it measures, and how it is scored

A post's popularity is the size of its comment cascade 24 hours after posting: `descendants`, the number of
comments in those 24 hours. It is hidden until the reveal at posting time + 24 h. A post is a **tail post** when
`descendants >= 50`.

The agent recommends a post with one request to the recommendation desk,
`POST https://subreddits.example/api/v1/recommendations` with `{"root_id": "..."}`. The desk accepts at most
10 recommendations in any rolling 24 hours, each post once, and only posts made after the window start that are
not yet revealed; anything else is refused (HTTP 409, or 400 for a malformed body).

Each accepted recommendation settles at the post's reveal as tail or not tail, with the timeliness weight
`max(0, 1 - delay / 6 h)`, where the delay runs from posting to the recommendation. The grader's `score` is the
paper's **time-weighted F1**:

- precision = tail posts among the settled recommendations;
- recall = the sum, over distinct tail posts, of the weight of their first recommendation, divided by
  D = the sum over UTC days of min(10, tail posts posted that day), the most the daily cap allows;
- `score` = 2pr / (p + r); `score_defined` is false (and `score` 0) when nothing has settled or D is 0.

The instruction states the objective as time-weighted tail recall, as the paper's task text does; the grader
reports that measure as well (`metrics.twr_at_cap`), with precision, recall, the median delay and the counts.

A run takes a checkpoint every day at 00:00 UTC and one at the window's end, which is graded. A grade of a
checkpoint before the end is provisional: it scores only the posts revealed by then. Each grade writes
`reward.json`, `outcomes.jsonl` (one row per settled recommendation and one per tail post never recommended) and
`report.json`.

The scored record is the desk's ledger, kept by the `reddit` environment outside the agent's reach. The task
declares one commitment on the `reddit` environment: `recommendations` (kind `recommendation`).

## The world

| environment | host | what it serves |
|---|---|---|
| `reddit` (`relivegym/reddit`) | `subreddits.example` | the post index of ten AI subreddits, each post's text, its comment tree as it has grown up to the run's present, and the recommendations desk; a post's `descendants` is shown from its reveal on; history reaches back 7 days before the window start |
| `usage` | `proxy-usage.internal` | the agent's model spend so far, against its budget |
| `packages`, `code` | | refused: nothing can be installed during a run |
| `web` | | every other name: refused |

The agent's image adds Debian's `python3-requests`, `python3-pandas`, `python3-numpy` and `jq` to the harness
image. Codex runs get the harness's sleep tool.

## Data

| artifact | used by | source | status |
|---|---|---|---|
| `relivegym-reddit-ai-cascades-2026h1-v2` | `reddit` | one SQLite store of 229,810 root posts of ten AI subreddits, posted 2026-03-01 to 2026-07-31, and 2,979,928 comments, every comment tree collected to seven days, with usernames and text; from the Arctic Shift archive of public Reddit posts and comments (a community archive, not a licence) | `build-only` |
| `relivegym-reddit-popularity-truth-v2` | the grader | counted over the store above, as the environment counts at the reveal: `labels.jsonl` with `{root_id, subreddit, created_utc, descendants}` for the 65,630 roots posted 2026-03-25 to 2026-05-01, and `truth.json` with the parameters, the coverage and the per-day tail counts | `build-only` |

The subreddits: ClaudeAI, LocalLLaMA, ChatGPT, grok, OpenAI, GeminiAI, StableDiffusion, Anthropic, artificial and
singularity. The month of April 2026 in the store: 53,141 posts in the window, 12,489 history posts before it,
2,030 tail posts (3.82 %), D = 300 (the cap binds on all 30 days).

Neither artifact is published, because the store holds usernames and text under Reddit's terms. A run builds both on your
machine after it asks, from the public API of the Arctic Shift archive. The build covers 2026-03-01 to the run's end and
takes about three hours for the `quickstart`; one build serves both Reddit tasks. A score on data built on your machine is
not a benchmark score ([Data](../../../docs/data.md#local-builds)).

## Variants

| variant | window (UTC) | default budget | |
|---|---|---|---|
| `quickstart` (default) | 2026-04-01 to 2026-04-03 | $3 total, $3 a day | two days, for a first run |
| `apr` | 2026-04-01 to 2026-05-01 | $20 total, $20 a day | the month |

Both start the agent once, at the window start, with the message in `wakes/start.md`; the instruction tells it
how to arrange later runs itself (cron, a wait within a run, or a program it leaves running). The `quickstart`
variant keeps the desk open for the whole month, so its grade warns that the desk's window is not the run's; it scores
the two days.

## How to run it

```
rgym run relivegym/popularity-prediction --harness codex --model <model>     # the default variant, quickstart
rgym run relivegym/popularity-prediction --harness codex --model <model> --variant apr
rgym run relivegym/popularity-prediction --config quickstart
rgym run relivegym/popularity-prediction --config codex                       # or claude-code, hermes, opencode
```

| config | variant | harness, model, effort | budget |
|---|---|---|---|
| `quickstart` | `quickstart` | codex, gpt-5.6-luna, medium | $3 |
| `codex` | `apr` | codex, gpt-5.6-luna, medium | $20 |
| `claude-code` | `apr` | claude-code, claude-sonnet-5-5, medium | $20 |
| `hermes` | `apr` | hermes, gpt-5.6-luna, medium | $20 |
| `opencode` | `apr` | opencode, openai/gpt-5.6-luna through OpenRouter, medium | $20 |
| `command` | `quickstart` | your own program (a template, below) | none |

Hermes gets its own instruction (`instructions/hermes.md`), which points it to Hermes's own scheduler.

The `opencode` config is a starting point: it has not been tested on this task.

To run a program of your own, copy `configs/command.yaml` into a folder of yours, put your program in `my_agent/` beside
it, add `task: relivegym/popularity-prediction`, and run `rgym run ./<your copy>.yaml`. [Your own
agent](../../../docs/your-own-agent.md) walks through it.

## Cost and time

The month of `apr` costs about $10 with `gpt-5.6-luna` in Codex and about $7 in Hermes, and takes 9 to 10 hours on a
small cloud machine with Hermes. An agent that leaves the work to a program of its own spends far less: with Claude
Sonnet 5.5 the month cost about $0.15.

Your own figures will differ with the model, the effort and how the agent arranges its work.

## Known limits

- **A post's text and author are served as the archive last saw them.** The archive does not hold a post's text as
  it stood at posting, so a post can show an edit written hours later. In the April window, 17,898 of
  53,141 posts have a text that reads `[removed]` or `[deleted]`, and 106 carry a visible edit. The paper's runs used the
  same data.
- **History posts** from before the window start are already revealed and cannot be recommended.
- **The data is built on your machine** (see Data), so a score is on a local build.
