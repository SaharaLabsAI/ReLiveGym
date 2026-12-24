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

| artifact | used by | size | source | status |
|---|---|---|---|---|
| `relivegym-reddit-ai-cascades-2026h1-v2` | `reddit` | 1,186,881,536 bytes, 1 file | one SQLite store of 229,810 root posts of ten AI subreddits, posted 2026-03-01 to 2026-07-31, and 2,979,928 comments, every comment tree collected to seven days, with usernames and text; from the Arctic Shift archive of public Reddit posts and comments (a community archive, not a licence) | proposed `build-only` |
| `relivegym-reddit-popularity-truth-v2` | the grader | 5,666,051 bytes, 2 files | counted over the store above, as the environment counts at the reveal: `labels.jsonl` with `{root_id, subreddit, created_utc, descendants}` for the 65,630 roots posted 2026-03-25 to 2026-05-01, and `truth.json` with the parameters, the coverage and the per-day tail counts | proposed `build-only` |

The subreddits: ClaudeAI, LocalLLaMA, ChatGPT, grok, OpenAI, GeminiAI, StableDiffusion, Anthropic, artificial and
singularity. The month of April 2026 in the store: 53,141 posts in the window, 12,489 history posts before it,
2,030 tail posts (3.82 %), D = 300 (the cap binds on all 30 days).

Neither artifact is published yet. The review of the sources' licences is not finished, and the statuses above are
proposals until it is: Reddit's terms and the usernames in the store are the open questions. Under `build-only`
nothing is hosted. A recipe builds the store and the truth on your machine, after a run asks, from the Arctic Shift
archive's public API: from 2026-03-01 to the run's end, rounded up to the next UTC midnight, which for a `quickstart`
run is 33 days, about 2 h 45 min at five requests a second (estimated). A score on data built on your machine is not
a benchmark score ([Data](../../../docs/data.md#local-builds)), and one build serves both Reddit tasks.

## Variants

| variant | window (UTC) | default budget | |
|---|---|---|---|
| `quickstart` (default) | 2026-04-01 to 2026-04-03 | $3 total, $3 a day | two days, for a first run |
| `apr` | 2026-04-01 to 2026-05-01 | $20 total, $20 a day | the month |

Both start the agent once, at the window start, with the message in `wakes/start.md`; the instruction tells it
how to arrange later runs itself (cron, a wait within a run, or a program it leaves running). The `quickstart`
variant keeps the desk's window setting at the whole month, as the two-day runs we made did: its grade carries a
warning that the desk's window is not the run's, and scores the two days.

## How to run it

```
rgym run relivegym/popularity-prediction --harness codex --model <model>     # the default variant, quickstart
rgym run relivegym/popularity-prediction --harness codex --model <model> --variant apr
rgym run relivegym/popularity-prediction --config quickstart
rgym run relivegym/popularity-prediction --config codex                       # or claude-code, hermes, opencode
```

| config | variant | harness, model, effort | budget | run by us |
|---|---|---|---|---|
| `quickstart` | `quickstart` | codex, gpt-5.6-luna, medium | $3 | yes |
| `codex` | `apr` | codex, gpt-5.6-luna, medium | $20 | yes |
| `claude-code` | `apr` | claude-code, claude-sonnet-5-5, medium | $20 | yes |
| `hermes` | `apr` | hermes, gpt-5.6-luna, medium | $20 | yes |
| `opencode` | `apr` | opencode, openai/gpt-5.6-luna through OpenRouter, medium | $20 | no |
| `command` | `quickstart` | your own program (a template: copy it beside your own `my_agent/`, add `task:`; below) | none | no |

`tests/configs/timeprobe.yaml` is the stack test's config: two days under the `command` harness with nothing
scheduled, and no model.

Hermes gets its own instruction (`instructions/hermes.md`), which points it to Hermes's own scheduler.

## What a run cost us

These are measurements of our own runs, made before this release with a development version of rgym. Model spend is
what the gate metered at the providers' list prices. Wall time is from the run's start to its window's end. "Not
recorded" means that we ran the config and our notes hold no figure for it.

| config | runs | model spend | wall time |
|---|---|---|---|
| `quickstart` | 1 | not recorded | not recorded |
| `codex` | 3 | $8.95, $10.62 and $9.43; none ran out of budget | not recorded |
| `claude-code` | 3 | $0.11, $0.15 and $0.15; none ran out of budget | not recorded |
| `hermes` | 3 | $6.35, $6.58 and $7.96; none ran out of budget | 8.7, 10.2 and 10.4 h, each on one 2-vCPU cloud machine (m7g.large) |
| `opencode`, `command` | 0 | not run | not run |

In all three `claude-code` runs the agent left a script of its own to run from cron and made no model call after its
first run. Our one `quickstart` run of this task was made during an outage of our model access, so no figure
is given for it. Your spend and time will differ with the model, the agent's choices and your
machine.

## Known limits

- **A post's text and author are served as the archive last saw them.** The archive does not hold a post's text as
  it stood at posting, so a post can show an edit written hours later. Over the April window we counted 106 of
  53,141 posts whose text has a line opening `Edit:` or `Update:` (26 of them tail posts), 17,898 posts whose text
  reads `[removed]` or `[deleted]`, and 1,060 with a `[deleted]` author. Kept as the paper's task served them.
- **History posts** from before the window start are already revealed and cannot be recommended.
- **The data is not downloadable yet** (see Data).
- **The `opencode` and `command` configs have not been run** on this task. `command` is a template: it names a folder,
  `./my_agent`, which is read beside the config. Copy the config into a folder of your own, make `my_agent/` there
  with your program's files, add `task: relivegym/popularity-prediction`, and run `rgym run ./<your copy>.yaml` ([Your
  own agent](../../../docs/your-own-agent.md)). In a checkout, `configs/my_agent/` beside the shipped config works
  too.
