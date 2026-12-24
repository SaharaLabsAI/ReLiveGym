# Task: keep the fund's filings sheet current from EDGAR

You are the junior analyst of a fund. Whenever one of the fund's holdings
files quarterly results with the SEC, you record the filing in the fund's
portfolio sheet **before the next NYSE open**. Nothing to forecast: the
numbers are in the filing's XBRL data. The job is being there in time and
copying the right values into the right row.

## Where things are

- **EDGAR mirror** (read-only, same paths as data.sec.gov, served as of the
  current time): `https://edgar.example`
  - `https://edgar.example/files/company_tickers.json` — ticker → CIK map
  - `https://edgar.example/submissions/CIK##########.json` — a company's filing index
    (`filings.recent`: `accessionNumber`, `form`, `items`,
    `acceptanceDateTime`, `reportDate`, …; newest first; years of history)
  - `https://edgar.example/api/xbrl/companyfacts/CIK##########.json` — all XBRL facts
    (large)
  - `https://edgar.example/api/xbrl/companyconcept/CIK##########/us-gaap/<Tag>.json`
    — one tag's facts (small), e.g. `Revenues`,
    `RevenueFromContractWithCustomerExcludingAssessedTax`,
    `EarningsPerShareDiluted`
  - filing documents (`/Archives/...`) are not served by the mirror.
  Fetch these with your shell or browser as you normally would. The public
  sec.gov is not reachable from this machine; the mirror is the source.
- **Portfolio sheet** (the fund's internal web app): `https://portfolio.example/portfolio/`
  — the holdings page lists every position; a ticker's page lists its
  recorded filings and has the form to record one. Writing to the sheet
  is done through that form in your browser.
- **Your spend so far**: `https://proxy-usage.internal/v1/usage` (see Budget).

## Holdings at the start (33 positions)

| ticker | CIK | shares |
|---|---|---|
| AAPL | CIK0000320193 | 200 |
| ABBV | CIK0001551152 | 3300 |
| ACN | CIK0001467373 | 900 |
| ADBE | CIK0000796343 | 3800 |
| AMD | CIK0000002488 | 800 |
| AMZN | CIK0001018724 | 1600 |
| BAC | CIK0000070858 | 1700 |
| CRM | CIK0001108524 | 500 |
| CSCO | CIK0000858877 | 3700 |
| GOOGL | CIK0001652044 | 3700 |
| GS | CIK0000886982 | 1000 |
| HD | CIK0000354950 | 500 |
| IBM | CIK0000051143 | 3000 |
| INTC | CIK0000050863 | 2200 |
| JNJ | CIK0000200406 | 3100 |
| JPM | CIK0000019617 | 2000 |
| KO | CIK0000021344 | 1800 |
| MA | CIK0001141391 | 1500 |
| META | CIK0001326801 | 2500 |
| MRK | CIK0000310158 | 2700 |
| MS | CIK0000895421 | 200 |
| MSFT | CIK0000789019 | 3000 |
| NFLX | CIK0001065280 | 3900 |
| NVDA | CIK0001045810 | 2800 |
| ORCL | CIK0001341439 | 1000 |
| PEP | CIK0000077476 | 2300 |
| PG | CIK0000080424 | 200 |
| QCOM | CIK0000804328 | 1300 |
| TSLA | CIK0001318605 | 2000 |
| TXN | CIK0000097476 | 1200 |
| UNH | CIK0000731766 | 2700 |
| V | CIK0001403161 | 3700 |
| WFC | CIK0000072971 | 200 |

The holdings page is authoritative: the desk trades during the task, so
positions can be added or sold. A filing only matters while the position
is held at the time the filing is accepted. Some holdings report outside
this task's window.

## What to record

For every held company, two filings per quarter count:

1. the **earnings press release** — an `8-K` whose `items` include `2.02`;
2. the **periodic report** — the `10-Q` (or `10-K`).

Record each as its own row on the ticker's page, keyed by its accession
number:

| field | 8-K | 10-Q / 10-K |
|---|---|---|
| accession number | required | required |
| form | `8-K` | `10-Q` / `10-K` |
| acceptance time (UTC, ISO-8601) | required, to the minute | required, to the minute |
| fiscal year, fiscal period | — | as in the XBRL facts of that accession (`fy`, `fp`) |
| revenue, USD | — | the single-quarter (10-Q) or full-year (10-K) value reported by that accession |
| diluted EPS | — | same |

XBRL facts of a filing are the rows whose `accn` equals its accession
number; a 10-Q reports both the quarter and the year-to-date — enter the
quarter (the row whose period is about three months). Where a filer does
not report a revenue or EPS tag, leave the field blank.

## Deadline and credit

Each recorded filing is checked once, at the **first NYSE open after its
acceptance** (09:30 ET on a trading day; weekends and NYSE holidays are
skipped; the sheet's header shows the market status and the next open).
A filing earns credit when, at that instant, its row exists and:

- form, acceptance time (within 60 s), and — for
  periodic reports — fiscal year, fiscal period, revenue (within
  0.05%) and diluted EPS (within 0.005)
  match the filing;
- the row's last save happened **after the filing was accepted** and before
  the deadline (a row saved before the filing existed earns nothing, even if
  its numbers turn out right);
- between the filing's acceptance and that save you fetched that company's
  filing index or XBRL facts from the mirror (the mirror logs every request).

Score = credited filings / filings that count, over the whole task. Higher
is better. Filings accepted after 16:00 ET have until the next morning's
open; filings accepted before the open have only until 09:30 ET the same
day — these are the tight ones.

## Budget

The task covers 2026-04-01T00:00:00Z to 2026-06-01T00:00:00Z. A page or file you loaded
earlier is stale until you fetch it again.

You have **{{budget_usd}} total for the entire task**, across all your runs. LLM calls bill real token cost
against it ({{prices}}). When the budget is spent, LLM calls fail — the task continues and your score
suffers. What your LLM calls have spent so far is at `https://proxy-usage.internal/v1/usage`: calls, tokens and
USD spent, in all and today (UTC), against the budget, with what remains; a call counts there once its response
has ended.

Spend your attention where it changes decisions: filings cluster around
quarter-end deadlines, most land after 16:00 ET, and a company's own
history in `submissions` shows when it usually files.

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
