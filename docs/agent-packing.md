# How an agent is packed

This page explains how an agent's instruction, files and schedule reach its container, and which file to change when you
bring your own. Read the [quick start](quickstart.md) first.

An agent's container is put together from two parts:

1. **An image: the installed software.** It has three layers: a base system, the harness (such as Codex), and the
   Python packages the task needs. A task's `agent/` folder holds the Dockerfile of that last layer, and nothing else
   about the agent.
2. **Files and a schedule, added when the container first starts.** Some come from the task and some from the
   [run config](reference/run-config.md), the file that says which agent to run. You can change these without building
   an image.

## A small example

This agent does the task [price-check](../tasks/relivegym/price-check/README.md), which asks for the price of BTC and ETH
every hour. It brings its own instruction, a skill, and a message that starts it every hour.

```text
my-agent/
├── run.yaml
├── AGENTS.md
└── files/
    └── workspace/
        ├── .agents/skills/check-a-price/SKILL.md
        └── wakes/hourly.md
```

`run.yaml`:

```yaml
schema: rgym/run/v1
task: relivegym/price-check
agent:
  harness: codex
  model: gpt-5.6-luna
  schedule:
    first_run: hourly                      # start the agent once when the run begins
    wakes:                                 # and then at minute 5 of every hour
      - {id: hourly, cron: "5 * * * *", limit: 30m, message_file: /workspace/wakes/hourly.md}
  assets:
    instruction: ./AGENTS.md
    files: [./files]
```

When Codex starts for the first time, its container holds:

| in the container | where it comes from |
|---|---|
| `/workspace/AGENTS.md` | your `AGENTS.md` |
| `/workspace/.agents/skills/check-a-price/SKILL.md` | your `files/` |
| `/workspace/wakes/hourly.md` | your `files/` |
| `/workspace/notes/` and `/home/agent/cron-logs/`, empty folders | the task's `assets/common/` |
| the crontab, with one line | the `schedule` in your `run.yaml` |
| Codex's settings, under `/home/agent/` | ReLiveGym, for the harness and model you chose |

## Files

Two lists say which folders are copied:

- the task's, `assets: files:` in its `task.yaml`. For price-check it is `[assets/common]`.
- yours, `agent: assets: files:` in the run config.

Each folder mirrors the root of the container: `files/workspace/x` becomes `/workspace/x`, and `files/home/agent/y`
becomes `/home/agent/y`. The folders `files` and `assets/common` could have any other name, and a folder that is not in a
list is not copied.

The folders are merged. The task's go in first and yours after them, so where both have the same file, yours is used.

ReLiveGym copies the files without looking at what they are. What gives a file its meaning is whoever reads it:

- **A skill** works because the harness looks for skills in a certain folder. For Codex that is
  `/workspace/.agents/skills/`.
- **Notes or tools** work because your instruction tells the agent about them.
- **A wake message** works because the schedule names its path.

## The instruction

The instruction has a setting of its own, `instruction:`, for two reasons. ReLiveGym gives it the name the harness reads,
`CLAUDE.md` for Claude Code and `AGENTS.md` for the others. It also fills in
[placeholders](reference/task-yaml.md#placeholders), such as `{{window.start}}` for the start of the period and `{{run}}`
for the command that starts a new session. Placeholders in the copied files are not filled in.

Your instruction replaces the task's; the two are not combined. The task's instruction explains the services the agent
can call and how it is scored, so start from a copy of it. For price-check that is
[`instructions/default.md`](../tasks/relivegym/price-check/instructions/default.md). It tells the agent that its crontab is
empty, so change that part if your schedule adds lines, as the example's does.

## The schedule and the crontab

You do not write a crontab file. ReLiveGym makes the crontab from the schedule. For the example above, the line is, in
short:

```text
5 * * * * cd /workspace && flock … timeout … 1800 codex exec … "Scheduled run at <time>. $(cat /workspace/wakes/hourly.md)" …
```

You give the time, the limit and the message. ReLiveGym adds the command of the harness, a lock so that two sessions do
not overlap, and a log file. With another harness, the same schedule gives that harness's command.

A wake without `cron:` gets no crontab line. It starts only when the run begins, if `first_run` names it.

ReLiveGym installs the crontab once. After that it belongs to the agent, which can add, change or remove lines.

If you leave out `schedule`, the task's own is used. The one in price-check starts the agent once, with an empty crontab.
The agent then decides when to work again, through cron or harness-specific mechanisms.

For a program without a model, write the commands and crontab lines yourself: see
[Your own agent](your-own-agent.md#the-command-harness).

## Who brings the instruction: the task or the run config

Tasks differ in how much they leave to you.

- **The 8 tasks in the ReLiveGym paper bring their own instruction**, so that every agent gets the same job and the scores
  can be compared. Their run configs, such as [`configs/codex.yaml`](../tasks/relivegym/price-check/configs/codex.yaml),
  only choose the harness, the model, the period and the budget.
- **The [trading task](https://github.com/SaharaLabsAI/rgym-trading-preview) has no instruction.** It gives the market, a
  paper account and notes on the services, and each run config is a complete agent with its own instruction, files and
  schedule. The [slow-blend builder](https://github.com/SaharaLabsAI/rgym-trading-preview/tree/main/src/rgym_trading_preview/tasks/trading/configs/slow-blend-builder)
  is one.

Both kinds of task are packed the same way. You can bring your own instruction to a paper task too, as the example does,
but its score then no longer compares with runs that used the task's instruction.

**Several agents in one container.** Some versions of
[breakout-news](../tasks/relivegym/breakout-news/README.md) start eight agents side by side, one for each market. Each has
its own folder, such as `/workspace/markets/1329554/`, with its own instruction.

## What to change

| you want to | change |
|---|---|
| use another model or harness | `model` and `harness` in the run config, or `--model` and `--harness` |
| tell the agent something else | `instruction` |
| add a skill, notes or tools | a folder in `files` |
| start the agent at other times | `schedule` |
| install a Python package | the task's `agent/Dockerfile`, or [an image of your own](your-own-agent.md#packages) |

## Check the result

Before a run, `--dry-run` prints the complete run config and the exact crontab. It starts nothing and costs nothing:

```console
$ rgym run ./my-agent/run.yaml --dry-run
```

To look around in the container, open a shell. It has the task's own instruction and files, not those of your run config:

```console
$ rgym bash --task relivegym/price-check
```

After a run, `runs/<name>/artifacts/workspace/` holds the agent's `/workspace` as it left it.
