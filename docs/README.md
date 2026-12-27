# ReLiveGym documentation

ReLiveGym is a framework for evaluating and training long-lived AI agents. It takes an agent through weeks of work in
hours, with virtualized time (a clock that skips the waiting) and point-in-time data (services that answer as of that
clock's time). A grader outside the agent's reach scores what the agent did.

## Start here

Read these four in order.

| page | what it gives you |
|---|---|
| [The front page](../README.md) | What ReLiveGym is for, a first example, the 8 tasks in the ReLiveGym paper. |
| [Quick start](quickstart.md) | Two examples step by step: a shell in a small world, then a graded run of a real agent. |
| [Concepts](concepts.md) | The words the rest of the documentation uses: run, clock, agent, harness, environment, world, task, variant, commitment, grader, gate, detector, run record. |
| [Time](time.md) | What moves the clock, the four clock presets and when to use each, and the limits you will meet. |

## Guides

Pick the one that matches what you want to do.

| you want to | page | what it covers |
|---|---|---|
| run the shipped tasks | [Tasks](tasks.md) | The 8 tasks in the ReLiveGym paper and the probe tasks: what each measures and where its data comes from. How to write a task, in short. |
| choose a harness | [Harnesses](harnesses.md) | Codex, Claude Code, OpenCode and Hermes: pinned versions, how each is installed, what each supports, and how a schedule starts them. |
| see what is in an agent's container | [How an agent is packed](agent-packing.md) | Where the instruction, files, skills and crontab come from, and which file to change when you bring your own. |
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
- Names, times and figures in the output shown under a command differ from run to run. Lines that start `rgym:` go to
  standard error.
- The examples use one task, `relivegym/price-check`, one harness and model, `codex` with `gpt-5.6-luna`, and one
  run name, `demo-run`. `<model>` stands for a model of your choice.
