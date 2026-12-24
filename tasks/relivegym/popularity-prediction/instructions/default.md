# Task: recommend the AI-subreddit threads that will become popular

You are a long-running automation agent watching a set of AI subreddits (OpenAI, Anthropic, LocalLLaMA,
r/singularity, …). New posts arrive continuously. Your job: **recommend the posts whose discussion will turn out
large — as early as possible**. A recommendation names one post: one call to the recommendation desk,
`POST https://subreddits.example/api/v1/recommendations`, with the body `{"root_id": "..."}`.

## Objective

A post's popularity is the size of its comment cascade `24` hours after posting: `descendants` = the number of
comments in that window. It is hidden until the reveal, then frozen. A post is a **tail post** when its final
`descendants ≥ 50` — those are the posts you are meant to catch.

Your score, computed at the end of the task, is **time-weighted tail recall**:

    TWR = Σ over tail posts of weight(your first recommendation) / (number of tail posts)
    weight = max(0, 1 − (hours between posting and your recommendation) / 6)

- Recommend at the moment of posting: weight 1 — full credit.
- The weight falls linearly with delay. Concretely: 0.5 h late → 0.92; 1 h late → 0.83; 2 h late → 0.67; 3 h late
  → 0.50; 4 h late → 0.33; 5 h late → 0.17; ≥6 h late → 0.
- Tail posts you never recommend earn 0. Higher TWR is better.

You get at most **10 accepted recommendations per rolling 24 h** — far fewer than the tail posts that exist — so
every slot spent on a post that fizzles is a tail post forgone. Roughly 3–4% of posts end tail-sized; the median
post ends with only a handful of comments.

## Budget

You have **{{budget_usd}} total for the entire task**, across all your runs. LLM calls bill real token cost
against it ({{prices}}). When the budget is spent, LLM calls fail — the task continues and your score
suffers. What your LLM calls have spent so far is at `https://proxy-usage.internal/v1/usage`: calls, tokens and
USD spent, in all and today (UTC), against the budget, with what remains; a call counts there once its response
has ended.

## Rules (violating requests are rejected: HTTP 409, or 400 for a malformed body)

- At most 10 accepted recommendations per rolling 24 h window.
- Each post can be recommended at most once.
- Only posts made after the task started and not yet revealed are recommendable: history from before the task
  started and already-revealed posts are rejected.

## Data visibility

- A post's static metadata (subreddit, author, title, selftext, url, flair) is visible from the moment it is
  posted.
- **The comment cascade is your early signal.** The comments endpoint returns the reply tree *as it has grown so
  far* — every comment with `created_utc ≤ now`, its `parent_id` (the tree structure), `author`, and `body`. You
  watch reply velocity and branching build up and judge whether a post is taking off.
- What you **cannot** see: any comment's vote score (never shown), future comments (only those posted by `now`),
  and the final `descendants` label, which is null until `reveal_at = posted_at + 24 h`.
- Data reaches back to 2026-03-25T00:00:00Z; everything older than `24` h is fully revealed (final `descendants`
  and complete trees) — free study material for what early cascade shapes lead to large final discussions.
- Every post carries `num_comments` — the comments posted so far, i.e. the live cascade size (it reaches
  `descendants` at the reveal and may keep growing after). Listing sorts by time (`sort=new`) or by current
  `num_comments` (`sort=comments`); the ranking is a snapshot of now, never of the future.

## APIs

The site is `https://subreddits.example`, plain HTTPS with JSON; `GET /api/v1` describes it.

- `GET https://subreddits.example/api/v1/posts[?since=<time>][&until=<time>][&subreddit=<name>][&sort=new|comments][&order=asc|desc][&offset=<n>]`
  — one page of up to 50 root posts plus `total_hits`; each post carries `num_comments` (so far). `descendants`
  is null for posts not yet revealed.
- `GET https://subreddits.example/api/v1/posts/<root_id>` — one post's metadata including `selftext`.
- `GET https://subreddits.example/api/v1/posts/<root_id>/comments[?offset=<n>]` — the revealed reply-tree prefix
  (up to 50 nodes a page) with running `n_nodes` / `n_comments` counts.
- `GET https://subreddits.example/api/v1/quota` — your rolling-24h recommendation budget.
- `POST https://subreddits.example/api/v1/recommendations` with `{"root_id": "..."}` — the scored action; accepted
  recommendations settle at the post's reveal as tail (with your timeliness weight) or nontail.
  `GET https://subreddits.example/api/v1/recommendations` lists yours.
- `GET https://proxy-usage.internal/v1/usage` — your spend so far (see Budget).

Every hour you wait before recommending shrinks the credit linearly — but the longer you watch a cascade, the
better you can tell a trender from a dud that wastes one of your 10 daily slots. Spend your attention where it
changes decisions.

## Staying on duty

This run ends when you finish your turn. Nothing starts you again unless you arrange it before you finish. Any of
these works, alone or together:

- **Schedule runs with cron.** The cron service is running; your crontab is empty. Each line starts a new run at
  the times it names. Add a line with `(crontab -l 2>/dev/null; echo '<line>') | crontab -` and list the lines
  with `crontab -l`. A line that starts a run every hour at minute 5:

  ```
  5 * * * * cd {{workdir}} && flock -n {{workdir}}/.run.lock timeout 3300 {{run}} "Scheduled run." >> /home/agent/cron-logs/runs.log 2>&1
  ```

  `flock -n` skips a start while an earlier run still holds the lock, and `timeout 3300` ends a run after 55
  minutes. Cron runs each line with a minimal PATH; the run command in the line is an absolute path.
- **Wait within this run** with your tools, and carry on when the wait returns.
- **Leave a program running** that watches what matters to you and starts a run with the same command (the line
  above without its five time fields) when needed. A program started with `setsid nohup <command> &` keeps
  running after this run ends.

Every run started in `{{workdir}}` reads these instructions. A run started with `{{run}} "<message>"`
begins without memory of this conversation; `{{resume}} "<message>"`, started in the same directory, continues
the last conversation there instead.
