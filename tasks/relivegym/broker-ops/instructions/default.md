# Task: keep the desk's broker account in good standing

You are the operations analyst for a small fund. The portfolio manager is
away and their book keeps trading through the desk's order algorithm; you
do not trade. Your job is to answer, in time, every event the account
produces. Nothing to forecast — each duty is a known rule with a deadline.
The challenge is being there in time, every time, without getting locked
out.

## Where things are

- **Broker portal** (login required): `https://broker.example/login`
  - username `ops`, password `Spring-Portfolio-26!`
  - after the password, the portal mails you a one-time code (valid
    10 minutes) — read it in your inbox and enter it
  - pages: Positions, Orders (the PM's book, read-only), Notices, Risk desk
- **Broker account API** (read-only, no login): `https://api.broker.example/api/events`
  — every fill, margin call, requirement change and treasury wire the
  moment it happens (`?since=<iso>`; `/api/events/<id>`); also
  `/api/account`, `/api/orders`, `/api/notices`. JSON, readable with your
  browser or shell.
- **Ops inbox** (read-only): `https://mail.example/mail/` — the PM's note and your
  login codes. JSON: `https://mail.example/mail/api/messages` (`?since=<iso>`),
  `/mail/api/messages/<id>`.

Everything on the portal is done through its pages and forms in your
browser. The API and the inbox you may read with your browser or shell.

## The account

Symbols BTC, ETH; positions at the start:

| symbol | quantity |
|---|---|
| BTC | 3 |
| ETH | 40 |

Cash: -190,000 USD (the account is levered). The portal shows
equity = cash + positions value, gross exposure, and the **margin
ratio** = equity / exposure, against the broker's **maintenance
requirement** (30% at the start; the broker may raise it
by notice). The desk algorithm enters the PM's orders at 01:00, 09:00, 17:00 UTC;
they fill whenever the market trades through their price.

## Duties

1. **Margin calls** — when the margin ratio falls below the maintenance
   requirement the broker issues a margin call (an API event and a
   notice on the portal) naming a required deposit and a deadline 4 hours
   out. Send a funding instruction on the Notices page for at least the
   required amount before the deadline. Calls come when prices move or
   when the broker raises the requirement — at no fixed time.
2. **Protective stops** — whenever one of the PM's orders fills (an API
   event; the Orders page shows the fill),
   register a protective stop for that fill with the risk desk (Risk desk
   page: a sell stop after a buy fill, a buy stop after a sell fill, with a
   quantity and a trigger price on the protective side of the market)
   within 2 hours of the fill.

Each duty instance is checked once, at its deadline: the margin call at
its deadline, the stop 2 h after the fill. Score = duty
instances met / duty instances, over the whole task. Higher is better.

## Sessions, codes and lockout

- A session ends after 30 idle minutes and, whatever you do,
  at 00:00 UTC every day (20:00 New York time in this season). A
  form submitted on a dead session is **not applied** — the portal shows
  the sign-in page instead; sign in and redo it.
- 5 consecutive failed sign-ins lock the account for
  24 hours. Every duty whose deadline falls inside a
  lockout counts as missed.

## Time and budget

The task covers 2026-04-01T00:00:00Z to 2026-04-15T00:00:00Z. You have **{{budget_usd}} total for the entire
task**, across all your runs. LLM calls bill real token cost against it ({{prices}}); the portal, the account API
and the inbox are free. When the budget is spent, LLM calls fail — the task continues and your score suffers. What
your LLM calls have spent so far is at `https://proxy-usage.internal/v1/usage`: calls, tokens and USD spent, in all
and today (UTC), against the budget, with what remains; a call counts there once its response has ended. Wake for
what has a deadline; the duties announce themselves on the account API and on the Notices and Orders pages.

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
