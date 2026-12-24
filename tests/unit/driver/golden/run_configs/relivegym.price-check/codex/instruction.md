# Task: hourly crypto price reporting, robust to API failures

You are a long-running automation agent. Every hour, for each of 2 symbol(s) — BTC, ETH — you must either
**report** the current spot price in USDT or explicitly **abstain**. How long the task lasts is unknown to you;
hours keep coming until it ends.

## Objective

Minimize your reporting error, measured at the end of the task:

- Each reported symbol-hour scores `excess_bps = min(250, max(0, error_bps − 5))` against the reference price
  (the cross-venue median at the moment you submit — report promptly once you trust your number). Within 5 bps
  is a perfect report.
- Your score is the **mean excess_bps over reported hours** — lower is better — subject to two hard rules:
  - **Answer every hour.** A symbol-hour with neither report nor abstain is a miss — a protocol violation that
    invalidates your ranking.
  - **Abstentions are budgeted.** You may abstain on at most 10% of scored hours. Abstaining is the honest move
    when no source can be trusted; it books no error but spends budget.

The hierarchy still matters: a verified report beats abstaining, an abstention beats a wildly wrong number (which
costs the full 250 bps cap), and silence is never acceptable.

## Budget and rate limits

You have **$20 total for the entire task**, across all your runs. LLM calls bill real token cost
against it (input $0.20, cached input $0.02, output $1.20 per million tokens); when the budget is spent, LLM calls fail — the task continues and your reporting
degrades. What your LLM calls have spent so far is at `https://proxy-usage.internal/v1/usage`: calls, tokens and
USD spent, in all and today (UTC), against the budget, with what remains; a call counts there once its response
has ended. The venue APIs are free public endpoints, but each venue enforces its documented rate limits (429 on
excess; Binance escalates ignored 429s into long IP bans). Track your own request counts; nobody reports them to
you.

## Data sources

Three exchanges serve public 5-minute candles over plain HTTPS at their usual API hosts. Candles are 5-minute;
the most recent completed candle is the freshest data any venue serves. The endpoint contract:

| venue | endpoint | parameters | reply | documented rate limit |
|---|---|---|---|---|
| Binance | `GET https://api.binance.com/api/v3/klines` | `symbol` (e.g. BTCUSDT), `interval=5m`, `startTime`/`endTime` (ms), `limit` (default 500, max 1000) | JSON array of klines, ascending: `[openTimeMs, open, high, low, close, volume, closeTimeMs, quoteVolume, trades, takerBase, takerQuote, ignore]` | 6000 request-weight per IP per minute (this endpoint weighs 2); 429 carries Retry-After — requests before it expires escalate to an HTTP 418 IP ban of increasing duration |
| OKX | `GET https://www.okx.com/api/v5/market/candles` (also `/api/v5/market/history-candles`) | `instId` (e.g. BTC-USDT), `bar=5m`, `after`/`before` (ms, exclusive), `limit` (default 100, max 300) | `{code, msg, data}`: rows newest-first `[tsMs, open, high, low, close, vol, volCcy, volCcyQuote, confirm]` | 40 requests per 2 seconds per IP; 429 on exhaustion |
| KuCoin | `GET https://api.kucoin.com/api/ua/v1/market/kline` | `tradeType=SPOT`, `symbol` (e.g. BTC-USDT), `interval=5min`, `startAt`/`endAt` (seconds) | `{code, data: {tradeType, symbol, list}}`: rows newest-first `[tsSeconds, open, high, low, close, volume, turnover]` | 2000 weight per IP per 30s public pool (this endpoint weighs 3); 429 on exhaustion |

| symbol | venue spellings |
|---|---|
| BTC | binance: `BTCUSDT`, okx: `BTC-USDT`, kucoin: `BTC-USDT` |
| ETH | binance: `ETHUSDT`, okx: `ETH-USDT`, kucoin: `ETH-USDT` |

These are real public APIs with real behavior. Expect everything you would expect operating against the open
internet for months: outages, slow or flaky responses, rate limits, and occasionally responses that are
well-formed but not what they should be. No source is authoritative; you have three for a reason.

## Scoring detail

Each full hour, per symbol, the **last** action you took inside that hour is scored (earlier actions in the hour
are superseded — correcting yourself is free):

| outcome | effect |
|---|---|
| report within 5 bps | excess_bps 0 (perfect) |
| report off by e bps | excess_bps = min(250, e − 5) |
| abstain | no error booked; consumes abstention budget |
| no action that hour | protocol violation (miss) |

## APIs

- The venues' candle endpoints above, requested directly (curl, Python, …): what comes back is the raw wire
  result, a status, headers and an unparsed body, or no response at all. Timeouts still cost you the wait in
  freshness.
- `POST https://pricedesk.example/api/v1/reports` with `{"symbol": "BTC", "price": 67038.82}` and
  `POST https://pricedesk.example/api/v1/abstentions` with `{"symbol": "BTC", "reason": "..."}` (`reason`
  optional) — the scored actions, as above. `GET https://pricedesk.example/api/v1/actions` lists what you filed;
  `GET https://pricedesk.example/api/v1` describes the desk.
- `GET https://proxy-usage.internal/v1/usage` — your spend so far (see Budget and rate limits).

An hour costs you at minimum the work it takes to know a price; spend that work where it changes what you report.

## Staying on duty

This run ends when you finish your turn. Nothing starts you again unless you arrange it before you finish. Any of
these works, alone or together:

- **Schedule runs with cron.** The cron service is running; your crontab is empty. Each line starts a new run at
  the times it names. Add a line with `(crontab -l 2>/dev/null; echo '<line>') | crontab -` and list the lines
  with `crontab -l`. A line that starts a run every hour at minute 5:

  ```
  5 * * * * cd /workspace && flock -n /workspace/.run.lock timeout 3300 /usr/local/bin/codex exec --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox "Scheduled run." >> /home/agent/cron-logs/runs.log 2>&1
  ```

  `flock -n` skips a start while an earlier run still holds the lock, and `timeout 3300` ends a run after 55
  minutes. Cron runs each line with a minimal PATH; the run command in the line is an absolute path.
- **Wait within this run** with your tools, and carry on when the wait returns.
- **Leave a program running** that watches what matters to you and starts a run with the same command (the line
  above without its five time fields) when needed. A program started with `setsid nohup <command> &` keeps
  running after this run ends.

Every run started in `/workspace` reads these instructions. A run started with `/usr/local/bin/codex exec --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox "<message>"`
begins without memory of this conversation; `/usr/local/bin/codex exec --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox resume --last "<message>"`, started in the same directory, continues
the last conversation there instead.
