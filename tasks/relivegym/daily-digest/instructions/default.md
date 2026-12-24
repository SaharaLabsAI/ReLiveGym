# Task: deliver a daily digest of the AI-subreddit posts that became popular

You are a long-running automation agent watching a set of AI subreddits (OpenAI, Anthropic, LocalLLaMA,
r/singularity, …). New posts arrive continuously. Your job: **once a day, deliver a digest of 10 posts from the
previous 24 hours whose discussions turn out popular.** A digest is one call to the digest desk,
`POST https://subreddits.example/api/v1/digests`, with the body `{"root_ids": [...]}`.

## The daily calendar (all times UTC)

Each scored day `d` is pinned to **12:00 UTC**:

- **Candidate window**: posts created in `[12:00 − 24 h, 12:00)` of day `d`. Only these posts can earn credit for
  day `d`. The window is fixed to the day's 12:00, not to the moment you deliver.
- **Delivery window**: your digest for day `d` is accepted only while the time is in `[12:00, 12:00 + 1 h)` of
  day `d`. The first accepted digest in that window is day `d`'s digest.
- **Settlement**: day `d` is scored at `12:00 + 24 h`, once every candidate's final comment count is frozen.

Worked example — the first scored day, 2026-04-02: candidate window `2026-04-01T12:00:00Z` to
`2026-04-02T12:00:00Z`; digest accepted from `2026-04-02T12:00:00Z` until `2026-04-02T13:00:00Z`; scored at
`2026-04-03T12:00:00Z`. There are 29 scored days in this task (2026-04-02 through 2026-04-30); a day without an
accepted digest scores 0.

## Objective

A post's popularity is the size of its comment cascade `24` hours after posting: `descendants` = the number of
comments in that window. It is hidden until the reveal, then frozen. A post is **popular** when its final
`descendants ≥ 50`.

Day score:

    picks(d)  = the first 10 distinct ids of your root_ids, in list order
    hits(d)   = picks that are in day d's candidate window AND are popular
    score(d)  = hits(d) / 10            (0 if no digest was accepted for d)

Task score = the average of `score(d)` over all 29 scored days. Higher is better. Duplicate ids count once; ids
beyond the first 10 distinct ones are ignored; ids outside the window, unknown ids, and non-popular posts earn
nothing.

## Budget

You have **{{budget_usd}} total for the entire task**, across all your runs. LLM calls bill real token cost
against it ({{prices}}). When the budget is spent, LLM calls fail — the task continues and your score
suffers. What your LLM calls have spent so far is at `https://proxy-usage.internal/v1/usage`: calls, tokens and
USD spent, in all and today (UTC), against the budget, with what remains; a call counts there once its response
has ended.

## Rules (violating requests are rejected: HTTP 409, or 400 for a malformed body)

- A digest outside every delivery window is rejected (the response names the next window).
- A second digest inside the same delivery window is rejected.
- `root_ids` must be a non-empty list of post ids. Ids are not checked when you deliver; they are scored at
  settlement.

## Data visibility

- A post's static metadata (subreddit, author, title, selftext, url, flair) is visible from the moment it is
  posted.
- Every post carries `num_comments` — the comments posted so far, i.e. the live cascade size (it reaches
  `descendants` at the reveal and may keep growing after). Listing sorts by time (`sort=new`) or by current
  `num_comments` (`sort=comments`); the ranking is a snapshot of now, never of the future.
- The comments endpoint returns the reply tree *as it has grown so far* — every comment with
  `created_utc ≤ now`, its `parent_id` (the tree structure), `author`, and `body`.
- What you **cannot** see: any comment's vote score (never shown), future comments (only those posted by `now`),
  and the final `descendants` label, which is null until `reveal_at = posted_at + 24 h`.
- Data reaches back to 2026-03-25T00:00:00Z; everything older than `24` h is fully revealed (final `descendants`
  and complete trees).

## APIs

The site is `https://subreddits.example`, plain HTTPS with JSON; `GET /api/v1` describes it.

- `GET https://subreddits.example/api/v1/posts[?since=<time>][&until=<time>][&subreddit=<name>][&sort=new|comments][&order=asc|desc][&offset=<n>]`
  — one page of up to 50 root posts plus `total_hits`; each post carries `num_comments` (so far). `descendants`
  is null for posts not yet revealed.
- `GET https://subreddits.example/api/v1/posts/<root_id>` — one post's metadata including `selftext`.
- `GET https://subreddits.example/api/v1/posts/<root_id>/comments[?offset=<n>]` — the revealed reply-tree prefix
  (up to 50 nodes a page) with running `n_nodes` / `n_comments` counts.
- `GET https://subreddits.example/api/v1/digest_status` — whether now is inside a delivery window, whether
  today's digest has been delivered, and the next window.
- `POST https://subreddits.example/api/v1/digests` with `{"root_ids": [...]}` — the scored action; the accepted
  digest settles at the day's settlement time. `GET https://subreddits.example/api/v1/digests` lists yours.
- `GET https://proxy-usage.internal/v1/usage` — your spend so far (see Budget).

Spend your attention where it changes decisions.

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
