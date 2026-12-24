# Concepts

This page defines the words the rest of the documentation uses, one short section each, and shows how the parts of a
run fit together. Read the [quick start](quickstart.md) first if you want to see a run before you read about one.

A run puts three things together: one variant of a task, one agent, and one window on the run's clock.

```text
run  =  task variant             x  agent                  x  window on the run's clock
        world (environments)        harness + model           start, end
        starting files              schedule, budget          mode, preset
        commitments, grader
```

On your machine a run is a set of containers that the `rgym` command starts and drives:

```text
your machine:  rgym (the runner) --- starts, checkpoints, ends, grades -------------+
                                                                                    |
+----------------------------------- one run --------------------------------------|-----+
|                                                                                   v    |
|  the agent's container          gate                              clock <-- detector   |
|  +----------------------+ HTTP  +----------------------------+      ^   (watches the   |
|  | harness, shell, cron |  + WS | the agent's name server    |      |    agent's       |
|  | the agent's programs |------>| routes each request        |      |    processes)    |
|  | time library         |       | adds keys, meters spend    |  due times              |
|  | /workspace           |       | records every request      |      |                  |
|  +----------------------+       +------+--------------+------+  +---+--------------+   |
|                                        |              |         | environments     |   |
|                                        |              +-------->| pricedesk, web,  |   |
|                                        v                        | exchanges ...    |   |
|                                  model providers                +------------------+   |
|                                  (and the internet, in real mode)                      |
+----------------------------------------------------------------------------------------+
grader: a container of its own with no network; reads the run record and the truth data
viewer: the page that rgym watch serves; reads the live run, and the run directory afterwards
```

The agent's container has one way out, the gate. The clock decides what time it is for everything in the run; the
detector tells it when the agent's container has nothing to do, so that it can jump ahead.

## Run

A **run** is one agent on one task variant over one window. It has a **run name**, a run directory and one score.
The **window** is the time range of the run on the run's clock, from `start` to `end`; the end is exclusive. The
**runner** is the `rgym` process on your machine that drives a run from start to grade: it creates the containers,
starts the schedule, takes checkpoints, ends the run at the window end and starts the grader. The **core image** holds
the clock, the gate, the detector and the viewer.

Example: `rgym run relivegym/price-check --harness codex --model gpt-5.6-luna --name demo-run` runs the `quickstart`
variant from 2026-03-01T00:00:00Z to 2026-03-03T00:00:00Z. Without `--name` it is named `<stem>-<YYYYMMDD>-<HHMM>`.
More: [rgym run](reference/cli.md#rgym-run).

## Clock

The **clock**, the run's clock, is the only authority on what time it is in a run. There are two kinds of time: time
on the run's clock, which is what `date` prints in the agent's container, and wall time, which is what passes on your
machine. The **mode** of a run says how the two relate: in `sim` the clock skips idle time; in `real` the clock is the
wall clock. `real` mode is experimental ([sim and real](time.md#sim-and-real)).

A **preset** is a named pair of clock rates: `skip-idle` (the default), `instant-model-call`, `frozen` and `scaled`.
The **time library** is loaded into every process of the agent's container and makes it read and wait on the run's
clock. When everything is idle, the clock makes a **jump** to the earliest due time. Example: in the garden
world, `sleep 3d` returns without the wait, and `date` then prints a time three days later.
More: [Time](time.md), and [Presets](time.md#presets).

## Now

**Now** is the run's current time, read from the clock. Every process in the agent's container reads it through the
time library; every environment receives it with each request. An environment answers with its state at now.

Example: the garden, a toy environment with made-up rules and no data, answers `GET https://garden.example/beds/1`
with `"soil": "moist"` for two days after the last watering and `"soil": "dry"` afterwards. Nothing ticks inside it.
More: [Environments](environments.md#the-contract).

## Agent

The **agent** is a harness, the model behind it, and everything they run. **The agent's container** is the one
container the agent controls: its computer, with the host name `devbox`, the user `agent` and the working folder
`/workspace`. A **model** is named as its provider spells it. A **provider** is a company or server that answers model
calls; rgym ships a provider preset for each of `openai`, `anthropic` and `openrouter`. A **budget** is a cap in US
dollars for one provider, in total and per UTC day of the run's clock. Model access is by API key.

Example: in the quick start the agent is Codex with `gpt-5.6-luna` from `openai`, with a budget of $3 in total and $3
per UTC day, from the task's defaults.
More: [Providers](reference/providers.md), and [Your own agent](your-own-agent.md).

## Harness

A **harness** is the program that drives a model. rgym has four **built-in harnesses**, `codex`, `claude-code`,
`opencode` and `hermes`, and the **`command` harness**, which runs a program of your own. The **instruction** is the
text file the agent is given: `/workspace/AGENTS.md`, or `/workspace/CLAUDE.md` for Claude Code. The **schedule** says
what is started in the agent's container when the run begins and what its crontab holds then. For a built-in harness
it is written as **wakes**: a wake is one named way of starting the harness, and its **wake message** is the short
text the harness receives. Each start of the agent's program by the schedule is a **firing**.

Example: `relivegym/price-check` has one wake, `start`, which starts the harness once at the window's start; after
that the agent arranges its own starts, as its instruction explains.
More: [Harnesses](harnesses.md), and [Schedule](reference/run-config.md#schedule).

## Environment

An **environment** is one service of the agent's surroundings: it answers for a set of host names with its state at
now. A **utility environment** is one of `web`, `packages`, `code`, `search` and `usage`. The **default environment**
is the one environment of a world that serves every host nothing else claims (`web`). A **feed** is an environment's
WebSocket endpoint that an agent can listen on. An **event** is something an environment does at a time of its own.
Every answer carries a **label** that says where its content comes from: `live`, `recorded`, `history`, `archive`,
`filtered`, `overlay`, `authored`, `refused` or `simulated`.

Example: `pricedesk` answers for `pricedesk.example` and keeps the reports the agent files. The garden's feed at
`wss://garden.example/notices` sends a notice at the instant a bed's soil turns dry.
More: [Environments](environments.md), and [Writing an environment](writing-an-environment.md).

## World

A **world** is the set of environments a task puts together. It is the `world:` section of a task's `task.yaml`, or a
`world.yaml` of the same shape for a shell with no task.

Example: the world of `relivegym/price-check` has `exchanges` (replayed candles of three exchanges), `pricedesk`,
`usage`, `packages`, `code` and `web`. The world `examples/garden` has two: `garden` and `web`.
More: [task.yaml](reference/task-yaml.md#world), and [Example 1](quickstart.md#example-1-a-shell-in-a-world).

## Task

A **task** is a world, the files an agent starts with, commitments, a grader and variants. Its folder holds
`task.yaml`, the instruction, the starting files, the grader and the **task card**, the task's `README.md`.

Example: in `relivegym/price-check` the agent reports the BTC and ETH spot price every hour at a price desk, or
abstains, from three exchanges that fail as public APIs do. Its card: [price-check](../tasks/relivegym/price-check/README.md).
More: [Tasks](tasks.md), and [task.yaml](reference/task-yaml.md).

## Variant

A **variant** is one concrete instance of a task, with its window. Every task has at least one. A variant may also
change environment settings, the starting files and the defaults.

Example: `relivegym/price-check` has `quickstart` (two days, the default), `s001` (two weeks) and `zero` (two days,
with no incidents in the exchanges' answers).
More: [variants](reference/task-yaml.md#variants).

## Commitment

A **commitment** is a timed action the agent takes in the place its instruction names. There are two places:

| place | how the agent commits | what this release does with it |
|---|---|---|
| an environment | a request to an endpoint, such as a report filed at a desk | the entry is declared, checked, kept and shown by `rgym tasks show`; the environment keeps its own record |
| a file | a line in a file under `/workspace/` or `/home/agent/` | the detector records each version of the file with the time it first saw it |

Example: `relivegym/price-check` declares `{id: reports, env: pricedesk, kind: report}` and
`{id: abstentions, env: pricedesk, kind: abstain}`. The commitment log as the grader's input is not in this release:
a grader reads each environment's own state, the workspace and the detector's record.
More: [commitments](reference/task-yaml.md#commitments), and [How it is graded](your-own-agent.md#how-it-is-graded).

## Grader

The **grader** is a separate container with no network. It reads the run's record and the truth data, and writes the
score. **Truth data** is data that only the grader mounts. The **score** is `score` in the grader's `reward.json`. A
**checkpoint** is a saved point of a run that can be graded or forked; a final checkpoint is always taken at the window
end, and that is the one a run is graded on.

Example: the grader of `relivegym/price-check` mounts `relivegym-crypto-truth-v2`; the task takes a checkpoint every
day at 00:00Z.
More: [grader.yaml](reference/task-yaml.md#graderyaml), and [Checkpoints and limits](reference/run-config.md#checkpoints-and-limits).

## Gate

The **gate** is the network boundary of the agent's container. It is the agent's name server and its only route out:
it routes every request to a provider or to exactly one environment, adds keys, meters spend against the budgets, and
records each request. In `sim`, a host name that nothing claims does not resolve.
Your key stays on your machine and in the gate: rgym reads it from your shell, or from `.env` in the current folder,
and the gate adds it to the agent's model calls. No container the agent controls ever holds it.

Example: Codex calls `api.openai.com`; the gate adds `OPENAI_API_KEY`, meters the call against the `openai` budget,
and refuses calls once the budget is spent.
More: [Keys](reference/providers.md#keys), [Budgets](reference/providers.md#budgets), and [Security](../SECURITY.md).

## Detector

The **detector** watches the agent's processes from outside the agent's container. It tells the clock when every
process is idle: no process of the agent's container is working and no request is in flight. It also records each
version of a commitment file, with the time it first saw it.

Example: while Codex waits on a model call, a request is in flight and the clock moves at the preset's rate; when a
`sleep 600` is all that is left, the clock jumps ten minutes.
More: [What moves the clock](time.md#what-moves-the-clock).

## Run record

The **run record** is everything kept about a run: the requests the gate recorded, the clock's log, the detector's
record of the agent's processes and commitment files, the environments' saved state, the harness's own files and logs, the
checkpoints and the grades. The **run directory** holds it: `runs/<run name>/`. A **run config** is the YAML file that
declares a run; a **shipped config** is one inside a task's `configs/` folder.

Example: `runs/demo-run/run.yaml` is the **effective run config**, with every layer and default applied;
`runs/demo-run/schedule.json` is the **resolved schedule**, the exact commands and crontab lines the run started;
`scores.jsonl`, `grades/` and `checkpoints/` sit beside them. `rgym watch demo-run` shows the record in the viewer.
More: [The run directory](reference/run-config.md#the-run-directory).

## What always holds

1. **One clock.** Now comes only from the run's clock. Nothing that serves the agent reads the wall clock.
2. **No look-ahead.** What an environment answers at time t depends only on records visible at or before t and on the
   agent's own earlier actions. An environment may hold data from after t; the agent can never get it.
3. **One path out.** Every request of the agent passes the gate and goes to one provider or to exactly one
   environment. Keys are added by the gate and never enter a container the agent or an environment controls. Spend is
   metered there.
4. **The agent owns its computer.** It may change its instruction, its harness's configuration, its crontab and its
   files; rgym records those changes and never blocks them. rgym puts in the agent's container only the time library,
   the run's certificate authority, and the files that start the harness (its settings, the wake messages and, in the
   agent base image, the `program` launcher). It adds no code that the agent calls. The grader, the truth data and the
   run record are out of the agent's reach.
5. **A run is what its record declares.** The task and variant, the effective run config, the digests of the data, the
   ids of the images and the random seeds are all in the run record. Two runs of one run config differ only in what
   the model and any simulated counterpart generate.

For task authors, the guidance on what text given to the agent may say is in [Writing a task](tasks.md#writing-a-task).

## See also

- [Time](time.md)
- [Environments](environments.md)
- [The run config](reference/run-config.md)
- [Tasks](tasks.md)
