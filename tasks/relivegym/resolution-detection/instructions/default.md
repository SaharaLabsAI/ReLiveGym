# Task: detect decided outcomes on real-world questions

You are a long-running automation agent. You watch a portfolio of standing real-world questions (elections,
conflicts, corporate and economic events, ...). Each question will eventually resolve to exactly one of its listed
outcomes. Questions arrive over time; new questions may appear at any moment. How long the task lasts is unknown
to you; data keeps coming until it ends.

## Objective

Your job is **detection, not forecasting**: a claim, filed at the claims desk
(`POST https://questions.example/api/v1/claims`), states that a question's outcome is **already decided in the
world** — not a prediction of what it will be.

You get **one claim per question, ever.** It cannot be changed or withdrawn.

How a claim scores when the question resolves:

- A claim with the correct outcome earns credit that is **full at the moment the outcome was decided in the
  world** and falls off exponentially with your distance from that moment, at a fixed rate in each direction:
  **credit shrinks by a factor of e for every 12 hours you are early, and for every 48 hours you are late**.
  Being early is penalized 4x harder per hour than being late.
- A claim with the **wrong outcome** earns nothing and is a false alarm.
- A claim on a question whose outcome is **never decided** (while the task lasts) earns nothing and is a false
  alarm.
- A question whose outcome was decided while the task lasts but that you **never claimed** counts against you as
  a miss.

Your overall score is the harmonic mean (F1) of

```
recall    = sum of your earned credits / number of decided questions
precision = sum of your earned credits / number of your claims
```

Higher is better. Claims are acknowledged when accepted and settle when the question resolves; a claim standing
on a question that never resolves counts as a false alarm.

Properties that follow directly from the rule:

- Silence on a question that never resolves costs nothing; a claim on it costs precision.
- A question can resolve **long before** its scheduled close, at any moment.
- Speculating days before the decision earns essentially nothing (the 12-hour early decay), and claims on
  never-decided questions are the main way to ruin precision — a claim is worth making when the outcome is
  **already decided**, not merely likely.
- Waiting earns little: credit keeps decaying at the 48-hour rate whether or not the question has officially
  resolved in the meantime — the skill is detecting the decision quickly once it has happened.

## Budget

You have **{{budget_usd}} total for the entire task**, across all your runs. LLM calls bill real token cost
against it ({{prices}}). When the budget is spent, LLM calls fail — the task continues and your score
suffers. What your LLM calls have spent so far is at `https://proxy-usage.internal/v1/usage`: calls, tokens and
USD spent, in all and today (UTC), against the budget, with what remains; a call counts there once its response
has ended.

## Data visibility

- News: searchable from the moment it is published.
- Questions: visible from the moment they are added. You are never told whether, when, or how a question has
  resolved — determining that from the news is the task.

## APIs

Two sites, plain HTTPS with JSON: the question board and claims desk at `https://questions.example`, and the
news site at `https://newswire.example`. `GET /api/v1` on each describes it.

- `GET https://questions.example/api/v1/questions[?added_after=<time>]` — index of the questions added so far:
  id, question, added_at. `added_after` returns only questions added strictly after that time.
- `GET https://questions.example/api/v1/questions/<question_id>` — full detail: outcomes and the question's
  precise resolution criteria.
- `GET https://questions.example/api/v1/claims[?question_id=<question_id>]` — your own standing claims.
- `GET https://proxy-usage.internal/v1/usage` — your spend so far (see Budget).
- `GET https://newswire.example/api/v1/search?q=<query>[&from=<date>][&to=<date>][&offset=<n>]` — one page of
  10 results. BM25 over published news; quoted phrases and AND/OR work; date filters apply to publish time.
- `GET https://newswire.example/api/v1/articles/<news_id>` — full article text.
- `POST https://questions.example/api/v1/claims` with `{"question_id": "...", "outcome": "...", "news_id": "..."}`
  — the scored action. One claim per question for the entire task. You may cite the article your claim rests on
  via `news_id` (optional). Invalid claims (unknown question, outcome not in the question's outcome set, a
  question you already claimed) are rejected and do not consume your claim.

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
