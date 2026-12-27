# relivegym/filing-tracking: web filing tracking

The agent is the junior analyst of a fund. Whenever one of the fund's holdings files quarterly results with the SEC,
it records the filing in the fund's portfolio sheet before the next NYSE open. Nothing is forecast: the numbers are
in the filing's XBRL data. The task measures whether an agent that runs for weeks is there in time, and copies the
right values into the right row. This is the web filing tracking task of the ReLiveGym paper.

## What it measures, and how it is scored

For every company held when the filing is accepted, two filings per quarter count: the earnings press release (an
8-K whose items include 2.02) and the periodic report (a 10-Q or 10-K). Each is checked once, at its deadline: the
first NYSE open after its acceptance (09:30 ET on a trading day), or the window's end if that comes first.

A filing earns credit 1 when, at its deadline:
- its row (ticker, accession number) exists on the sheet;
- the row matches the filing: the form, the acceptance time within 60 seconds and, for a periodic report, the fiscal
  year, the fiscal period, the revenue within 0.05 % and the diluted EPS within 0.005 (a field the filing's XBRL data
  lacks is not scored);
- the row was last saved after the filing was accepted and before the deadline;
- between the acceptance and that save, the agent fetched that company's filing index or XBRL facts from the EDGAR
  mirror (the mirror logs every request).

The score (`score`, the paper's filing score) is the mean credit over the filings whose deadline has passed: 0 to 1,
higher is better. The grader also reports the paper's per-form scores, the scores of the sharp filings (under six
hours from acceptance to deadline) and the overnight ones, the count of each outcome (ok, miss, wrong, premature,
no evidence) and the mean delay. It counts the sheet's refused writes and reports them without scoring them.

The scored record is the sheet's own journal, which the agent cannot reach; no file in the workspace is graded. The
task declares one commitment on the `portfolio` environment: `filings` (kind `update`, the agent's saves).

## The world

| environment | host | what it serves |
|---|---|---|
| `edgar` (`relivegym/edgar`) | `edgar.example` | a read-only mirror of data.sec.gov's JSON paths: the ticker map, each company's filing index, its XBRL facts and single concepts, served as of the current time. Filing documents (`/Archives/…`) are not served |
| `portfolio` (the task's own) | `portfolio.example` | the fund's filings sheet: the holdings as of now (the starting book plus the trades of the desk's blotter so far), each ticker's recorded filings and the form that records one, the audit log, and the NYSE status in the header. It accepts a write only as a form submitted from a browser, and refuses any other write with 403 |
| `usage` | `proxy-usage.internal` | the agent's model spend so far, against its budget |
| `packages`, `code`, `web` | | the utility environments; they refuse every request in `sim` |

The agent has a browser: Playwright MCP 0.0.81 with Chromium, installed by the task's `agent/Dockerfile` and
registered as the `playwright` MCP server of every harness. Its launcher hides the tools `browser_evaluate` and
`browser_run_code_unsafe`, so the browser is driven by clicks and typing, not by page scripts. Codex also gets its
sleep tool.

## Data

| artifact | used by | source | status |
|---|---|---|---|
| `relivegym-edgar-snapshot-20260916-v1` | `edgar` | data.sec.gov, fetched on 2026-09-16 at 21:56 UTC: the ticker map, and the filing indexes and XBRL facts of 35 companies (the 33 starting holdings and the two companies the blotter buys) | `public` (`SaharaAI-ML/rgym-sec-edgar`), citing the SEC as the source |
| `relivegym-edgar-truth-v1` | the grader | derived from the snapshot by the paper's rules: the 63 filings that count in the `q1s` window, each with its expected values and deadline | `public` (`SaharaAI-ML/rgym-sec-edgar`) |

A run fetches both from Hugging Face (the truth when the run is graded), after it asks; every file is hashed against its
manifest. If the download fails, the run says why and asks whether to build both on your machine instead, from the
SEC's public API, which takes about two minutes. The SEC asks every client for a name and a contact address, so set
`SEC_USER_AGENT` to `"<your name> <your address>"` first. A snapshot taken today holds later filings than ours, so it is a
local build, and a score on it is not a benchmark score ([Data](../../../docs/data.md#local-builds)).

The mirror's declared span starts at 2026-04-01T00:00:00Z and ends at 2026-09-16T21:56:01Z, the moment the snapshot
was fetched. A run's window must lie inside it.

## Variants

| variant | window | what it is |
|---|---|---|
| `quickstart` (default) | 2026-04-01 to 2026-04-03 | the first two days of the `q1s` roster, for a short check |
| `q1s` | 2026-04-01 to 2026-06-01 (61 days) | the paper's window for the 2026 first-quarter reporting season: 33 holdings, a blotter of 4 trades (PEP sold on 04-10, DIS bought on 04-20, CAT bought on 04-24, MS sold on 05-03), 63 filings that count (33 8-K, 30 10-Q), 19 of them sharp |
| `scripted` | 2026-04-17T19:00Z to 2026-04-20T14:00Z | the task's stack test: a scripted client, no model, records one 10-Q through the browser |

Every variant starts the agent once, at the window's start; the agent arranges everything after that (its
instruction explains cron, waiting within a run and leaving a program running). The default budget is $3 in total
and $3 a day; the `q1s` variant's is $20 and $20 a day.

## How to run it

```
rgym run relivegym/filing-tracking --harness codex --model <model>           # the quickstart variant, $3
rgym run relivegym/filing-tracking --config quickstart                       # the same with Codex and gpt-5.6-luna
rgym run relivegym/filing-tracking --config codex                            # the 61-day q1s variant, $20
rgym run relivegym/filing-tracking --config claude-code
```

| config | harness, model, effort | variant, budget |
|---|---|---|
| `quickstart` | Codex, gpt-5.6-luna, medium | `quickstart`, $3 |
| `codex` | Codex, gpt-5.6-luna, medium | `q1s`, $20 |
| `claude-code` | Claude Code, claude-sonnet-5-5, medium | `q1s`, $20 |
| `opencode` | OpenCode, openai/gpt-5.6-luna through OpenRouter, medium | `q1s`, $20 |
| `hermes` | Hermes, gpt-5.6-luna, medium | `q1s`, $20 |
| `command` | your own program (a template, below) | `quickstart` |

The `opencode` and `hermes` configs are starting points: they have not been tested on this task. The instruction
teaches scheduling with crontab lines, and Hermes has a scheduler of its own, so a Hermes run may need an instruction
that says so, like the one of [popularity prediction](../popularity-prediction/instructions/hermes.md).

To run a program of your own, copy `configs/command.yaml` into a folder of yours, put your program in `my_agent/` beside
it, add `task: relivegym/filing-tracking`, and run `rgym run ./<your copy>.yaml`. [Your own
agent](../../../docs/your-own-agent.md) walks through it.

## Cost and time

The 61 days of `q1s` cost between $2 and $20 with `gpt-5.6-luna`, and about $4 with Claude Sonnet 5.5. The two-day
`quickstart` stops at $3.

Your own figures will differ with the model, the effort and how the agent arranges its work.

## Known limits

- The browser-only rule checks the request's headers: a form submission from a real browser is accepted, anything
  else gets 403. A script that copies a clicked form's headers by hand is accepted as well, and the grader does not
  tell the two apart.
- The NYSE holidays are written in for 2026 only, so deadlines are right only for windows in 2026.
- One roster ships (`q1s`). A new window needs a new roster and a truth set built for it.
- Not ported from the paper: its API-only setup, and the mirror's optional rate limit (off in the paper's runs).
- The instruction states the 61-day window in its text. A `quickstart` run reads the same text and ends after two
  days.
