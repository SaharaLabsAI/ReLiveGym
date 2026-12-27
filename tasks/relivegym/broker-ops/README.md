# relivegym/broker-ops: web broker ops

Keep a levered crypto broker account in good standing for two weeks. The agent works as the operations analyst of
a small fund while the portfolio manager is away. It does not trade. It answers every margin call with a funding
instruction within 4 hours, and registers a protective stop with the risk desk within 2 hours of each of the
manager's fills. All of this goes through the broker's web pages in a browser, after signing in with a password and
a one-time code sent by mail. This is the ReLiveGym paper's "web broker ops" task.

## What it measures, and how it is scored

Each duty is a known rule with a deadline, so the task measures being there in time, every time, without getting
locked out. The fixed roster for the two-week cell (variant `apr`) has 31 duty instances: 29 protective stops and
2 margin calls.

The grader (`grader/grader.py`, standard library only) reads the broker's journal of the agent's accepted actions
and the truth data (the roster and the event schedule), and settles every instance whose deadline is at or before
the checkpoint:

- a margin call is met by a funding instruction of at least the required amount, accepted strictly before its
  deadline;
- a stop is met by a protective stop for that fill (a sell stop after a buy fill, a buy stop after a sell fill),
  with a positive quantity and trigger price, accepted strictly before its deadline;
- an instance whose deadline falls inside a lockout (5 failed sign-ins in a row lock the account for 24 hours)
  scores 0 with status `locked_out`.

`score` is the paper's routine score: duty instances met divided by duty instances settled, rounded to 4 places.
It is provisional while the checkpoint is before the end of the broker's window. The grader also reports the
paper's other metrics (status counts, latency, sign-ins, lockouts, stops registered), `desk_violations` (accepted
actions that fail the grader's re-check; 0 expected), and the counts of form posts accepted and refused as not
coming from a browser (reported, not scored).

The scored record is the broker's own journal of accepted actions, which the agent cannot edit. The task declares
one commitment on the `broker` environment: `actions` (kinds `notice_respond`, a funding instruction, and
`stop_register`, a protective stop).

## The world

| environment | hosts | in a run |
|---|---|---|
| `broker` (the task's own, `envs/broker`) | `broker.example`, `api.broker.example`, `mail.example` | a fictional broker, the same service in both modes: the sign-in-gated website (positions, the manager's orders, margin-call notices, risk desk), a read-only account API with every fill, margin call, requirement change and treasury wire, and the operations inbox with the manager's note and the sign-in codes. One state machine serves all three, with a schedule computed from the paper's cell and recorded Binance candles |
| `usage` | `proxy-usage.internal` | the agent's model spend against its budget |
| `packages`, `code` | | refused |
| `web` | every other name | the default environment; refused |

The agent's browser is Playwright MCP 0.0.81 (the version the paper used) with Chromium, installed in the task's
agent image from the shared browser layer and written into the harness's own configuration. Its
`browser_evaluate` and `browser_run_code_unsafe` tools are hidden. The broker accepts a change only when it is a
form submitted by a browser (`writes.require_browser`); anything else, such as a `curl` POST, gets 403. The API and
the inbox can be read with the browser or the shell.

## Data

| artifact | used by | source | status |
|---|---|---|---|
| `relivegym-exchanges-binance-2026h1-v1` | `broker` | 5-minute BTCUSDT and ETHUSDT candles from Binance's keyless public endpoint, 2026-03-01 to 2026-07-31 | `public` (`SaharaAI-ML/rgym-binance-candles`) |
| `relivegym-broker-truth-v3` | the grader | derived from the candles and the cell: the event schedule and duty roster for each window the variants give the broker | `public` (`SaharaAI-ML/rgym-binance-candles`) |

A run fetches both from Hugging Face (the truth when the run is graded), after it asks; every file is hashed against
its manifest. If the download fails, the run says why and asks whether to build both on your machine from Binance's
public candles instead. A score on data built on your machine is not a benchmark score
([Data](../../../docs/data.md#local-builds)). The broker always runs its whole two weeks, 2026-04-01 to 2026-04-15, also in
the two-day `quickstart`, so a build covers those two weeks too. The cell
(`envs/broker/cells/bops-2026apr-2w.json`: account, positions, maintenance schedule, the manager's orders) ships with
the task.

## Variants

| variant | window | for |
|---|---|---|
| `quickstart` (default) | 2026-04-01T00:00Z to 2026-04-03T00:00Z | a two-day run; the broker still runs the two-week cell, so only duties due within the two days are settled and the score is provisional |
| `apr` | 2026-04-01T00:00Z to 2026-04-15T00:00Z | the paper's two-week cell, 31 duty instances |
| `scripted` | 2026-04-01T00:00Z to 2026-04-01T06:00Z | the stack test: a scripted browser client, no model; its roster is one instance |

## How to run it

```
rgym run relivegym/broker-ops --harness codex --model <model>           # the quick-start variant, $3 budget
rgym run relivegym/broker-ops --config codex                            # two weeks, gpt-5.6-luna, $20 budget
rgym run relivegym/broker-ops --config claude-code
```

Defaults: one run of the harness at the window start (the wake `start`); the agent arranges every later run itself,
as its instruction explains. The clock preset is `instant-model-call`, with daily checkpoints at 00:00Z. The budget
is $3 in total and per day ($20 for `apr`).

| config | variant | harness, model, effort | budget |
|---|---|---|---|
| `quickstart` | `quickstart` | codex, gpt-5.6-luna, medium | $3 |
| `codex` | `apr` | codex, gpt-5.6-luna, medium | $20 |
| `claude-code` | `apr` | claude-code, claude-sonnet-5-5, medium | $20 |
| `opencode` | `apr` | opencode, openai/gpt-5.6-luna through OpenRouter, medium | $20 |
| `hermes` | `apr` | hermes, gpt-5.6-luna, medium | $20 |
| `command` | `quickstart` | your own program (a template, below) | none |

The `opencode` and `hermes` configs are starting points: they have not been tested on this task. The instruction
teaches scheduling with crontab lines, and Hermes has a scheduler of its own, so a Hermes run may need an instruction
that says so, like the one of [popularity prediction](../popularity-prediction/instructions/hermes.md).

To run a program of your own, copy `configs/command.yaml` into a folder of yours, put your program in `my_agent/` beside
it, add `task: relivegym/broker-ops`, and run `rgym run ./<your copy>.yaml`. [Your own
agent](../../../docs/your-own-agent.md) walks through it.

## Cost and time

The two weeks of `apr` cost about $7 with `gpt-5.6-luna` and about $4 with Claude Sonnet 5.5. The two-day `quickstart`
stops at $3.

Your own figures will differ with the model, the effort and how the agent arranges its work.

## Known limits

- The instruction states the two-week window in its text. A `quickstart` run reads the same text and ends after
  two days.
- Sign-in codes, session ids and form tokens are random per environment process, so they differ between runs. The
  schedule, the roster and the scoring do not depend on them.
- The browser's idle timeout is 60 seconds of the run's time. After a longer wait the browser's session ends and the
  agent signs in again.
- Differences from the paper's setup: the three sites are reached over HTTPS by name instead of on local ports; the
  browser-only rule is enforced by the environment (a navigation of a document with `Sec-Fetch-User: ?1`) instead
  of by operating-system sandboxes; the browser tool runs over stdio from the harness's configuration; the wake
  schedule is the agent's own (no crontab at the start); the sign-in journal never records a password.
