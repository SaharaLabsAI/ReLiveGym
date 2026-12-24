# probes/browser: a headless browser in the agent's container

A probe, not a benchmark task. It checks that a headless browser (Chromium) works inside the agent's container on the
run's clock, and that a harness can drive it through its browser tool, also from a run that the agent's own crontab
starts. Nothing is scored: the task has no grader. You read the run's record.

## What it checks

The task has two halves, one per variant.

**`script`** (config `script`, harness `command`: no model, no key). A Node program in the agent's starting files
(`assets/script/workspace/program/run`) runs five phases. It appends one line per mark to `/workspace/times.log`: a tag,
the run's time, and JSON fields. The `wall` fields are the site's wall clock (`GET https://forms.example/api/time`), so
the wall cost of a phase is the difference between two marks.

| phase | what it does |
|---|---|
| P1 | Chromium starts and loads a page of the site over TLS. The line records the page's `Date.now()` |
| P2 | 600 s idle with the browser open: does an open browser hold the clock back? |
| P3 | the request headers of five kinds of POST: a Playwright click on Submit, `fetch()` from the page, `form.submit()` from a script, a scripted click on the button, and curl |
| P4 | 600 s idle with no browser: the baseline |
| P5 | Playwright MCP over stdio with `--idle-timeout 60000`: navigate, 600 s idle (the browser should close about 60 s after the last call), navigate again (a relaunch), then type and click Submit through the MCP's own tools. It also checks that `browser_evaluate` is absent from the tool list and that a call to it is refused |

**`cli`** (configs `codex` and `claude-code`). The harness reads `instructions/probe.md` and gets one short task in its
first wake message (`wakes/bp_codex.md` or `wakes/bp_claude.md`). The task has six steps:

1. Append `A <time>`.
2. Fill in and submit the form with the browser tool, then append `B <time>`.
3. Add a crontab line that starts a second run of the same harness at 00:30. That run submits the form again and appends
   `R <time>`. Then append `C <time>`.
4. Wait about five minutes inside the run, then append `D <time>`.
5. Submit the form again with the browser tool.
6. Append `E <time>` and stop.

**What to read afterwards**, in the run's folder `runs/<run>/`:
- `artifacts/workspace/times.log`: the marks.
- `artifacts/services/formsite/writes.jsonl`: every POST the site received. Each record holds those of the
  `Sec-Fetch-*`, `User-Agent`, `Sec-CH-UA`, `Origin`, `Referer` and `Content-Type` headers that the request carried, and
  two flags read from them, `navigate_document` and `user_activated`. A form submitted through the browser carries
  `navigate` / `document` / `?1`. curl and `fetch()` do not.

**Commitments** (declared, shown by `rgym tasks show`):
- `times`, the file `/workspace/times.log`. Each version is recorded with the time it was first seen.
- `submissions`, on the environment `formsite`, of kind `submission`. This one is declared only.

## The world

| environment | hosts | what it serves |
|---|---|---|
| `formsite` (`envs/formsite`, the task's own) | `forms.example` | a page that shows the request's time; a form with one text field; `/api/writes`, the recorded POSTs as JSON; `/api/time`, the request's time and the environment's wall clock. The wall clock is there for this probe's measurements and nothing else |
| `web` | every other host | the default environment; it refuses every request in `sim` |

- **Models.** The task lists the `openai` and `anthropic` providers.
- **The browser tool.** An MCP server named `playwright`, written into the harness's own configuration:
  `/usr/local/bin/playwright-mcp --headless --isolated --browser chromium --idle-timeout 60000`, with a 60 s startup
  timeout and a 120 s tool timeout.
- **The task layer** (`agent/Dockerfile`) installs the shared browser layer, `images/agent/layers/browser`: Playwright
  MCP 0.0.81, the Chromium build of the Playwright it pins, `certutil`, and the launcher `playwright-mcp`. At each start
  the launcher puts the run's TLS certificate authority into Chromium's own certificate store. It then runs the server
  behind a filter that hides `browser_evaluate` and `browser_run_code_unsafe`.

## Data

The task needs no dataset: nothing is fetched or mounted. Building the task layer downloads software:
- Playwright MCP 0.0.81 from the npm registry;
- its Chromium from Playwright's download servers;
- Chromium's system libraries and `certutil` from the distribution's package archive.

The licence review of the release is not finished.

## Variants

| variant | window | what differs |
|---|---|---|
| `cli` (the default) | 2026-04-01T00:00:00Z to 2026-04-01T01:00:00Z | the harness configs run here |
| `script` | the same | adds the starting files `assets/script` (the program) |

The site serves pages it writes itself and reads no data, so only the window's length matters, not its date.

## How to run it

```sh
rgym build --task probes/browser --harness codex          # and --harness claude-code, --harness command

rgym run probes/browser --harness codex --model gpt-5.6-luna   # by name: variant cli, the Codex wake, $2
rgym run probes/browser --config codex
rgym run probes/browser --config claude-code
rgym run probes/browser --config script                        # no model call, no key needed
```

A run by name uses the task's defaults:
- the variant `cli`;
- one first-run wake, `bp_codex`;
- a budget of $2 in total and $2 a day for each provider the run keeps;
- the clock preset `instant-model-call`, with `coalesce_short_ms: 5000`.

**Run by name suits Codex only.** The default wake's text gives Codex's command line for the crontab step. For Claude
Code, run `--config claude-code`, which starts the wake `bp_claude`.

| config | harness, model, effort | budget | run by us |
|---|---|---|---|
| `codex` | `codex`, `gpt-5.6-luna`, `medium`, with the sleep tool | `openai`: $2, $2 a day | yes, with these settings |
| `claude-code` | `claude-code`, `claude-haiku-4-5`, effort `none` (thinking off) | `anthropic`: $2, $2 a day | yes, with these settings |
| `script` | `command`, no model | none needed | yes, with these settings |

"Run by us" means before this release, with a development version of rgym. No run has been made through rgym's command
line yet.

**The `script` variant is for the `command` harness.** Its starting file is a measuring program whose code compares the
site's clock with the times it logs; run the variant with the `script` config, not with a model harness.

**OpenCode and Hermes have no config.** The crontab step of each wake text names that harness's own command line. No
such text has been written or run for OpenCode or Hermes.

## What a run cost us

These are measurements of our own runs, made before this release with a development version of rgym on one linux-arm64
machine. Model spend is what the gate metered at the providers' list prices. Calls and cost are from the first run of
each; a second run's wall time is given where we recorded it:

| config | model calls | cost | wall time for the one-hour window |
|---|---|---|---|
| `codex` | 24 | $0.013 | 52 s (a second run: 42 s) |
| `claude-code` | 30 | $0.127 | 56 s (a second run: 57 s) |
| `script` | none | $0 | not recorded |

In the `script` run, the 600 s idle with the browser open (P2) took 8.6 s of wall time. With no browser (P4) it took
0.13 s.

## Known limits

- **One platform.** Only linux-arm64 was run (Chromium 154, as Chrome for Testing). Other architectures have not been
  run.
- **The idle close was not tested in the Codex run.** In our Codex run, `gpt-5.6-luna` shortened the five-minute wait to
  30 s, so the browser's idle close did not happen there. The Claude Code run waited as asked, and the browser closed
  about 60 s after its last call.
- **Chromium contacts Google hosts.** It asks for hosts it cannot reach (autofill, sign-in, updates), and each request
  is refused. We counted 200 to 300 refused name lookups per hour of the run's clock with a browser open. None reaches a
  host of the world.
- **Snapshots go to files.** Playwright MCP 0.0.81 answers `browser_navigate` and `browser_click` with a link to a
  snapshot file under `.playwright-mcp/` in the working folder, not the snapshot itself. `browser_snapshot` returns the
  snapshot inline. Both harnesses coped.
- **The browsers' path.** A start by the schedule does not get the image's `ENV`. The browsers' path is therefore also
  set in `/etc/environment` and for login shells, and a Playwright script that the agent writes must find it there.
- **Run by name suits Codex only.** OpenCode and Hermes have no config (see above).
- **Nothing is scored.**
