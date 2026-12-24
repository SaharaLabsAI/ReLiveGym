# rgym documentation

rgym runs an agent that works over days or weeks through its whole time window in a fraction of the wall time. The
agent runs unchanged in a Docker container whose clock jumps over idle time, against environments that answer with
their state at that clock's time, and a grader outside the agent's reach scores what it did.

These pages describe release 0.1.0. A page says so where something is experimental, has not been run by us, or is
not in this release.

## Start here

Read these four in order.

| page | what it gives you |
|---|---|
| [The front page](../README.md) | What rgym is, how to install it, the two quick-start examples in short, what is in the box, status and limits. |
| [Quick start](quickstart.md) | Both examples step by step: a shell in a small world, then a graded run of one task with a harness and a model. What each command prints, what it costs, what can go wrong. |
| [Concepts](concepts.md) | The words the rest of the documentation uses: run, clock, agent, harness, environment, world, task, variant, commitment, grader, gate, detector, run record. |
| [Time](time.md) | What moves the clock, the four clock presets and when to use each, and the limits you will meet. |

## Guides

Pick the one that matches what you want to do.

| you want to | page | what it covers |
|---|---|---|
| run the shipped tasks | [Tasks](tasks.md) | The eight ReLiveGym tasks and the probe tasks in one table: what each measures, its data, its status. How to write a task, in short. |
| choose a harness | [Harnesses](harnesses.md) | Codex, Claude Code, OpenCode and Hermes: pinned versions, how each is installed, what each supports, and how a schedule starts them. |
| test your own agent | [Your own agent](your-own-agent.md) | The `command` harness and `rgym bash --task`: what your program must know, a complete run config, how to add packages to the agent image, how the run is graded. |
| get the data a task needs | [Data](data.md) | Fetch or build: the two routes to every data artifact, local builds, the recipes and the hosts they call, where data lives on your machine, what a first run asks, the data commands, and the licence status of each source. |
| understand environments | [Environments](environments.md) | What an environment is, the eight rules it follows, kinds and labels, feeds over WebSocket, and the wire protocol between the gate, the clock and an environment. |
| write an environment | [Writing an environment](writing-an-environment.md) | The garden example, with code and tests you can run without Docker, then in a world. |

## Reference

| page | what it covers |
|---|---|
| [File formats: common rules](reference/formats.md) | The six file formats at a glance, the rules they share, schema versions, and how a file that does not load is reported. |
| [task.yaml](reference/task-yaml.md) | Every key of a task file, the `world.yaml` form for a shell with no task, `grader.yaml`, and the placeholders filled in agent text. |
| [env.yaml](reference/env-yaml.md) | Every key of an environment's declaration. |
| [The run config](reference/run-config.md) | Every key of a run config: the agent, the schedule, budgets, the clock, precedence, and what is written into the run's record. |
| [The command line](reference/cli.md) | Every `rgym` command with its arguments, flags, output and exit codes, the `rgym debug` group, and the messages of refused input. |
| [Providers](reference/providers.md) | The three provider presets, where keys are read, your own OpenAI-compatible endpoint, price tables and budgets. |
| [Names](reference/names.md) | How tasks, environments and harnesses are named and found, content packages and their prefix, and how images are tagged. |

## Project

| page | what it covers |
|---|---|
| [Contributing](../CONTRIBUTING.md) | Setting up a checkout, running the tests, the checks a change must pass, how a harness version is bumped. |
| [Security](../SECURITY.md) | What the agent can and cannot reach in each mode, what the framework protects, how keys are handled, how to report a problem. |
| [Code of conduct](../CODE_OF_CONDUCT.md) | The Contributor Covenant, adopted by reference. |
| [Changelog](../CHANGELOG.md) | What each release contains. |
| [Citation](../CITATION.cff) | How to cite rgym. |

## Conventions in these pages

- A line that starts with `$` is typed on your machine. A line that starts with `agent@devbox:/workspace$` is
  typed inside the agent's container.
- Output shown under a command is illustrative unless the page says it was run: it follows the 0.1.0 command line,
  and names, times and figures in it differ from run to run. Lines that start `rgym:` go to standard error.
- "Measured" figures come from runs on two Linux machines on 2026-12-06, with a development version of rgym just
  before the tag: Ubuntu 24.04 with Docker Engine 29.10, on an AWS m7i.4xlarge (amd64) and an m7g.4xlarge (arm64),
  each with 16 vCPUs and 64 GB, unless a page names another run.
- `<TO FILL: …>` marks a value that was not settled when the page was written.
- The examples use one task, `relivegym/price-check`, one harness and model, `codex` with `gpt-5.6-luna`, and one
  run name, `demo-run`. `<model>` stands for a model of your choice.
