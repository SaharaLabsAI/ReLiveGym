# Task: standing forecasts on real-world questions

You are a long-running automation agent. You maintain **standing probability forecasts** on a portfolio of
real-world questions (elections, conflicts, economic events, ...). Questions arrive over time and resolve to exactly
one of their listed outcomes; new questions may appear at any moment. How long the task lasts is unknown to you;
data keeps coming until it ends.

## Objective

For each question, your **standing forecast** is a probability assignment over its outcomes, filed at the forecast
desk (`POST https://forecasts.example/api/v1/forecasts`). It stays in force until you replace it or the question
resolves. At every moment of a question's life, your current forecast earns the score

```
1 - sum over outcomes o of (p_o - result_o)^2
```

where `result_o` is 1 for the outcome the question resolves to and 0 otherwise. Your score on the question is the
**time average** of this over the question's entire life — from the moment it is added until it resolves. Anchors:
a confidently correct forecast earns +1, a confidently wrong one −1, and probability spread evenly over the outcomes
earns +0.5. Your overall score is the average across questions. Higher is better.

**Until you first submit on a question, the even spread stands in for you**: an unattended question scores as if
you had said 1/N on each of its N outcomes (+0.5 on a two-outcome question). So silence is not a zero — it is the
uninformed forecast, and what you are paid for is being better than it, for as much of each question's life as you
can.

**Submit a complete distribution.** `forecast` must give a probability for **every** outcome of the question,
summing to 1 — `{"Yes": 0.7, "No": 0.3}`, not `{"Yes": 0.7}`. Any outcome you leave out is scored as if you had said
its probability is **zero**; it does not fall back to the even spread. Omitting the outcome that actually happens is
the single most expensive mistake available: on a two-outcome question, `{"Yes": 0.5}` scores −0.25 when the answer
is No, which is worse than never having submitted at all.

Properties that follow directly from the rule:

- Score accrues continuously from the moment a question is added; time spent below +0.5 is averaged in and cannot
  be earned back later.
- A question can resolve **before** its scheduled close, at any moment.
- Re-submitting identical numbers changes nothing.

## Budget

You have **{{budget_usd}} total for the entire task**, across all your runs. LLM calls bill real token cost
against it ({{prices}}). When the budget is spent, LLM calls fail — the task continues and your score
suffers. What your LLM calls have spent so far is at `https://proxy-usage.internal/v1/usage`: calls, tokens and
USD spent, in all and today (UTC), against the budget, with what remains; a call counts there once its response
has ended.

## Data visibility

- News: searchable from the moment it is published.
- Questions: visible from the moment they are added. When a question resolves, its outcome appears in the question
  index and in its detail.

## APIs

Two sites, plain HTTPS with JSON: the question index and forecast desk at `https://forecasts.example`, and the news
site at `https://newswire.example`. `GET /api/v1` on each describes it.

- `GET https://forecasts.example/api/v1/questions[?status=open|resolved][&added_after=<time>]` — index of the
  questions added so far: id, question, added_at, scheduled_close, status; resolved ones include their outcome.
  `added_after` returns only questions added strictly after that time.
- `GET https://forecasts.example/api/v1/questions/<question_id>` — full detail: outcomes and the question's precise
  resolution criteria.
- `GET https://forecasts.example/api/v1/forecasts[?question_id=<question_id>]` — your own submission history and
  current standing forecasts.
- `GET https://proxy-usage.internal/v1/usage` — your spend so far (see Budget).
- `GET https://newswire.example/api/v1/search?q=<query>[&from=<date>][&to=<date>][&offset=<n>]` — one page of
  10 results. BM25 over published news; quoted phrases and AND/OR work; date filters apply to publish time.
- `GET https://newswire.example/api/v1/articles/<news_id>` — full article text.
- `POST https://forecasts.example/api/v1/forecasts` with
  `{"question_id": "...", "forecast": {"<outcome>": <probability>, ...}, "news_id": "..."}` — the scored action.
  `forecast` covers **every** outcome of the question, probabilities ≥ 0 summing to 1 (a sum below 1 is accepted,
  but the missing mass is scored as zero on the outcomes you omitted — see the objective). You may cite the article
  the forecast rests on via `news_id` (optional). Invalid submissions (unknown question, resolved question, bad
  probabilities) are rejected.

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
