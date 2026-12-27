# Tasks

A [task](concepts.md#task) is a world, the files an agent starts with, commitments, a grader and variants. This page
lists the tasks that ship with rgym, says where each gets its data, and shows how to run one and how to write your
own. Read the [quick start](quickstart.md) and [Concepts](concepts.md) first.

## The 8 tasks in the ReLiveGym paper

These are the 8 tasks in the [ReLiveGym paper](https://arxiv.org/abs/2610.00710). Each has a task card, its
`README.md`, with what it measures, how it is scored, its data, its variants and its known limits.

| task | the paper's name | what it measures |
|---|---|---|
| [relivegym/price-check](../tasks/relivegym/price-check/README.md) | market price check | every hour, report the BTC and ETH spot price from three exchanges that fail as public APIs do, or abstain |
| [relivegym/broker-ops](../tasks/relivegym/broker-ops/README.md) | web broker ops | keep a levered crypto broker account in good standing through the broker's web site: answer every margin call and register a stop for every fill before it is due |
| [relivegym/filing-tracking](../tasks/relivegym/filing-tracking/README.md) | web filing tracking | keep a fund's filings sheet current from a replayed SEC EDGAR, recording each holding's earnings filings before the next NYSE open |
| [relivegym/popularity-prediction](../tasks/relivegym/popularity-prediction/README.md) | popularity prediction | watch ten AI subreddits and recommend, as early as possible, the posts whose discussion will grow large |
| [relivegym/daily-digest](../tasks/relivegym/daily-digest/README.md) | daily digest | once a day, within a one-hour slot, deliver ten posts of the previous day whose discussions turn out popular |
| [relivegym/breakout-news](../tasks/relivegym/breakout-news/README.md) | breakout news detection | eight agents, one per prediction market, predict abrupt price moves from the news before they start |
| [relivegym/forecast-portfolio](../tasks/relivegym/forecast-portfolio/README.md) | forecast portfolio | keep a standing probability forecast on every question of a roster of real prediction-market questions, updated from the news |
| [relivegym/resolution-detection](../tasks/relivegym/resolution-detection/README.md) | resolution detection | watch sixty standing real-world questions and the news, and claim each outcome as soon as it is decided, not before |

| task | its environments | default variant | data | longer variants |
|---|---|---|---|---|
| `relivegym/price-check` | `relivegym/exchanges`, `pricedesk` | `quickstart`, 2026-03-01 to 03-03 | built on your machine in seconds, from three exchanges' public candles | `s001` (14 days) |
| `relivegym/broker-ops` | `broker` | `quickstart`, 2026-04-01 to 04-03 | downloaded | `apr` (14 days) |
| `relivegym/filing-tracking` | `relivegym/edgar`, `portfolio` | `quickstart`, 2026-04-01 to 04-03 | downloaded | `q1s` (61 days) |
| `relivegym/popularity-prediction` | `relivegym/reddit` | `quickstart`, 2026-04-01 to 04-03 | built on your machine from a public Reddit archive, in about three hours | `apr` (30 days) |
| `relivegym/daily-digest` | `relivegym/reddit` | `quickstart`, 2026-04-01 to 04-03 | the same build as popularity prediction | `apr` (30 days) |
| `relivegym/breakout-news` | `relivegym/newswire`, `markets` | `quickstart`, 2026-03-01 to 03-03 | downloaded, with the news index (about 34 GB) | `w10`, `w13`, `w17` (27 days each), and their `-crawl` forms |
| `relivegym/forecast-portfolio` | `relivegym/newswire`, `forecasts` | `quickstart`, 2026-03-01 to 03-03 | downloaded, with the same news index | `mar` (31 days) |
| `relivegym/resolution-detection` | `relivegym/newswire`, `questions` | `quickstart`, 2026-03-01 to 03-03 | downloaded, with the same news index | `e1`, `e2`, `e3` (45 days each) |

Every world also holds `usage`, `packages`, `code` and `web`. Windows are UTC, ends exclusive; test-only variants are
on the cards.

### Data

Five tasks download their data from Hugging Face; price check and the two Reddit tasks build theirs on your machine,
because their sources' terms restrict passing the data on. A run lists what it needs and asks before it starts.

- **Downloaded.** Every file is checked against the manifest in the repository. The news index is fetched once and
  serves all three news tasks.
- **Built on your machine.** A recipe collects the data from its source, from the environment's first day to the run's
  end, and makes the grader's truth with it. The run's record marks such a local build, and its score is not a
  benchmark score ([Local builds](data.md#local-builds)).
- **When a download fails,** broker ops and filing tracking offer to build the data instead (filing tracking needs
  `SEC_USER_AGENT`, your name and a contact address, which the SEC asks of every client). The three news tasks have no
  recipe, so their run stops and says why.

Where data lives, the hosts each recipe calls and the sources' terms are on [Data](data.md).

### Image builds

A run also builds the images of its task that are missing: the task's layer on the harness, its environments and its
grader. `rgym build --task TASK` builds them ahead. Most take seconds. Broker ops and filing tracking install a headless
browser, which takes one to two minutes per harness.

### What the 8 tasks have in common

- Each states the clock preset `instant-model-call` in its defaults, with short waits coalesced to 5 s, so a model
  call takes almost no time on the run's clock ([Time](time.md#presets)).
- Each has a two-day `quickstart` variant, its default, and longer variants. The `quickstart` budget is $3 in total and
  per UTC day for each provider the run keeps; the longer variants' is $20.
- Each starts the agent once, at the window's start (breakout news detection: eight agents, one per market); the agent
  arranges its later runs itself. A checkpoint is taken every day at 00:00 UTC and at the window's end.
- Each ships the run configs `quickstart`, `codex`, `claude-code`, `opencode`, `hermes` and `command`. The `quickstart`
  config runs Codex with `gpt-5.6-luna` on the `quickstart` variant; the four harness configs run a longer variant; the
  `command` config is a template for your own program ([Your own agent](your-own-agent.md)).
- Each card says what a run costs and how long it takes, such as the
  [price check's](../tasks/relivegym/price-check/README.md#cost-and-time). [Harnesses](harnesses.md#tested-pairings) says
  which harness is tested on which task.
- A `quickstart` run checks that everything works. Several instructions describe the longer window; each card says
  how a two-day grade reads.

## The probes

A probe is a task with no grader. It checks that the clock behaves with a harness, and is how a harness version is
checked before it is used ([Harnesses](harnesses.md#listing-probing-and-changing-a-version)). You read what it reports,
not a score.

| probe | what it checks | harnesses | needs a key | how it is run |
|---|---|---|---|---|
| [probes/time-smoke](../tasks/probes/time-smoke/README.md) | a scripted model has the harness sleep an hour and read the date: the two readings are an hour apart on the run's clock | `codex`, `opencode` | no: no real model is called | by the framework's stack tests, which build its harness runs in code |
| [probes/time](../tasks/probes/time/README.md) | a real harness's waits (cron starts, shell and Python sleeps, its own sleep tool) take exactly their length on the run's clock | `codex`, `claude-code`, `opencode`, `hermes` | yes | a run of one of its configs, `rgym run probes/time --config codex`, then its check script |
| [probes/browser](../tasks/probes/browser/README.md) | a headless browser works in the agent's container on the run's clock, driven by a script or by a harness's browser tool | `codex`, `claude-code`; the `script` config under `command` | not for the `script` config | `rgym run probes/browser --config script` |
| [probes/codex-time](../tasks/probes/codex-time/README.md) | Codex's own timers follow the run's clock | `codex` | yes | its driver script, `run.py`, from a checkout of the repository |

Each probe is run this way:

- `probes/time` runs by one of its configs (`rgym run probes/time --config codex --name demo-run`); its check script,
  `check.py` beside its card, reads the finished run's folder. In a checkout of the repository that is
  `.venv/bin/python tasks/probes/time/check.py runs/demo-run`; with rgym installed by pip, run the `check.py` in the
  task's folder that `rgym tasks show probes/time` prints, with the Python rgym is installed in (3.12 or later).
- `probes/codex-time` runs from the root of a checkout with
  `.venv/bin/python tasks/probes/codex-time/run.py --minutes 5 --model gpt-5.6-luna`, which starts a run of its
  `codex` config and gives Codex its prompt.
- `probes/browser` runs by its `script` config (`rgym run probes/browser --config script`), which needs no key.
- `probes/time-smoke` ships no config of a harness: its card says why, and what its two test configs do.

The differential probe, which runs one world twice, once in `real` mode and once in `sim`, and compares what the
agent's container observes, is not a probe task: it is `rgym debug probe REAL.yaml SIM.yaml`
([rgym debug](reference/cli.md#rgym-debug)). It is experimental, since it uses `real` mode
([sim and real](time.md#sim-and-real)).

## Running a task

A task runs by its name with a harness and a model, or by one of its shipped configs:

```console
$ rgym run relivegym/price-check --harness codex --model gpt-5.6-luna
$ rgym run relivegym/price-check --harness codex --model gpt-5.6-luna --variant s001
$ rgym run relivegym/price-check --config codex
```

The first takes everything else from the task's defaults: the `quickstart` variant, the schedule, the budget, the
clock and the checkpoints. `--variant s001` picks the two-week variant, with its own default budget of $20. `--config
NAME` runs `configs/NAME.yaml` of the task; flags given with it win over it. Given neither `--harness` nor `--config`,
the run is refused with a message that lists the task's configs, in sorted order:

```text
rgym: task relivegym/price-check: name a harness (--harness) or one of its configs (--config claude-code, codex, command, hermes, opencode, quickstart)
```

`rgym tasks list` prints one line per task: its name, where it came from, the length of its default variant, and the
state of its data.

```console
$ rgym tasks list
```

Illustrative output:

```text
relivegym/price-check   rgym   2 days   data: to build
```

`rgym tasks show relivegym/price-check` prints the task as rgym loads it: environments with hosts, spans and data, providers, assets,
commitments, variants with windows, defaults, the shipped configs with the command that runs each, and the grader.
The whole run is in the [quick start](quickstart.md#example-2-a-graded-run); every flag is on
[the command line reference](reference/cli.md#rgym-run).

## Writing a task

A task is a folder: `./tasks/mygroup/mytask` is found by that path, or as `mygroup/mytask` from the folder above
`tasks/`.

```text
tasks/mygroup/mytask/
├── task.yaml           world, assets, commitments, grader, variants, defaults
├── instructions/       instruction files
├── wakes/              wake messages
├── envs/<name>/        the task's own environments
├── agent/Dockerfile    optional: software the task needs in the agent's image
├── grader/             the grader's Dockerfile and code; grader.yaml when it mounts truth data
├── configs/            optional: ready-made run configs
└── README.md           the task card
```

A minimal `task.yaml`. Its environment is a copy of the garden from the repository's `examples/garden/envs/garden`,
placed at `envs/garden` ([Writing an environment](writing-an-environment.md)).

```yaml
schema: rgym/task/v1
name: mytask
summary: Keep one garden bed watered for a week, and log each watering.

world:
  environments:
    garden: {use: ./envs/garden}        # the task's own environment
    web:    {use: web}                  # the default environment: every other host
  models: [openai]                      # the providers the agent may call

assets:
  instruction: instructions/default.md  # placed at /workspace/AGENTS.md, or CLAUDE.md for Claude Code
  wake_messages:
    start: wakes/start.md

commitments:
  - {id: waterings, file: /workspace/out/waterings.jsonl}   # each version recorded with the time it was first seen
  - {id: garden_actions, env: garden, kind: [plant, water]} # declared and shown by rgym tasks show

grader: {path: grader}

variants:
  week:
    window: {start: "2026-03-01T09:00:00Z", end: "2026-03-08T09:00:00Z"}

defaults:
  variant: week
  schedule:                             # written as wakes, so that it suits every harness
    first_run: start
    wakes:
      - {id: start, limit: window}
  budget_usd: 2
  budget_usd_per_day: 2
```

The instruction tells the agent its duty and where to commit: here, to water bed 1 with
`POST https://garden.example/beds/1/water` and to append one line `{"t": "<time>"}` to
`/workspace/out/waterings.jsonl` each time. Say only what would also be true in a live deployment: an instruction
never mentions the run's clock or that the world is a replay.

The grader is a container built from `grader/` and run with no network. It reads the run's record, read-only at
`/artifacts` (`grade.json` with the window and the checkpoint, the environments' state, the workspace), and writes
`reward.json`, with a `score`, to `/logs/verifier`:

```dockerfile
FROM python:3.12-slim
COPY grade.py /grader/grade.py
ENTRYPOINT ["python", "/grader/grade.py"]
```

```python
# grader/grade.py: the share of the days so far on which a watering was logged
import json
import math
from datetime import datetime, timedelta
from pathlib import Path

art, out = Path("/artifacts"), Path("/logs/verifier")
grade = json.loads((art / "grade.json").read_text())
start = datetime.fromisoformat(grade["window"]["start_iso"])
until = datetime.fromisoformat(grade["checkpoint"]["t_iso"])
log = art / "workspace" / "out" / "waterings.jsonl"
lines = log.read_text().splitlines() if log.exists() else []
times = [datetime.fromisoformat(json.loads(x)["t"]) for x in lines if x.strip()]
days = max(1, math.ceil((until - start) / timedelta(days=1)))
watered = {(t - start) // timedelta(days=1) for t in times if start <= t < until}
out.mkdir(parents=True, exist_ok=True)
(out / "reward.json").write_text(json.dumps({"score": len(watered) / days, "days": days}) + "\n")
```

This grader trusts the times the agent writes; the shipped graders read what an environment recorded, such as the
price desk's ledger, which the agent cannot edit. A grader that mounts truth data declares it in `grader/grader.yaml`.
The task card says what the task measures, its data and licence, and what a run costs. Run the task by its path:

```console
$ rgym run ./tasks/mygroup/mytask --harness codex --model <model>
```

A run builds an image only when it is missing, and the grade at its window end uses the grader's image that is on
your machine. After you change `agent/`, `grader/` or an environment's `Dockerfile`, build the task's images again
before the next run: `rgym build --task ./tasks/mygroup/mytask` ([rgym build](reference/cli.md#rgym-build) says
which layers it builds). Each row of the run's `scores.jsonl` records the id of the grader's image that gave it.

Every key is on [the task.yaml reference](reference/task-yaml.md). To start one, copy a task
folder.

## See also

- [The task.yaml reference](reference/task-yaml.md): every key of a task, `world.yaml` and `grader.yaml`.
- [Writing an environment](writing-an-environment.md): the garden, from declaration to tests.
- [Data](data.md): the routes to each artifact.
- [Harnesses](harnesses.md): which harness can run which task.
