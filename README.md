# ReLiveGym

![ReLiveGym: roll out weeks of agent work in hours, with virtualized time, point-in-time data and your own agent. In a shell inside an environment, "sleep 3d" returns at once and the date has moved by three days](docs/images/rgym.png)

ReLiveGym is an open-source framework for evaluating and training **long-lived AI agents**: agents that take on a
responsibility for weeks or months, such as covering a market or tracking a company's filings, and decide for
themselves when to act.

Such agents are hard to evaluate. A month of work takes a month to observe, and the same month cannot be repeated to
compare two agents or to check that a fix worked. ReLiveGym replays that month in hours, as often as you need.

It does so by combining **virtualized time** with **point-in-time data**. The agent's computer has its own clock, which
runs while the agent works and jumps ahead while it waits. The services the agent calls, such as a news archive or an
exchange, answer from recorded data as it stood at the time on that clock, so the agent cannot look ahead. The agent
itself needs no change, and every run ends with a grade and a full record of what it saw and did.

The repository includes the [8 tasks in the ReLiveGym paper](#the-8-tasks-in-the-relivegym-paper)
([ICLR 2027](https://arxiv.org/abs/2610.00710)). The command and the Python package are called `rgym`.

## What you can use it for

- **Evaluation.** Compare models, harnesses or prompts on the same weeks before you deploy an agent.
- **Reinforcement learning.** Use the grade of a run that spans weeks as the reward for your trainer.
- **Continual learning.** Take an agent through one month after another and measure whether it improves.
- **Backtesting and forecasting.** Test a trading or forecasting agent on past months, with only the information that
  was available at the time.

## Quickstart

You need Docker (Engine 28 or later), Python 3.12 or later and git, on Linux or on a Mac with Docker Desktop.

```console
$ pip install "rgym[hf] @ git+https://github.com/SaharaLabsAI/ReLiveGym"
$ rgym doctor          # checks that your machine is ready
```

### Skip three days

This opens a shell on the agent's computer, in a small example world with one garden bed. It needs no API key.

```console
$ rgym bash --world examples/garden
agent@devbox:/workspace$ curl -s -X POST https://garden.example/beds/1/plant -d seed=bean
{"t":"2026-03-01T09:00:15Z","planted":"bean","height_cm":0.0,"soil":"moist"}
agent@devbox:/workspace$ sleep 3d; date -u; curl -s https://garden.example/beds/1
Wed Mar  4 09:00:21 UTC 2026
{"t":"2026-03-04T09:00:21Z","planted":"bean","height_cm":4.0,"soil":"dry"}
```

`sleep 3d` returns at once. The date has moved by three days, and in that time the bean has grown and the soil has
dried out.

### Give Codex two days of work

In this task, the agent reports the price of BTC and ETH every hour for two days. It reads the prices from three
exchanges, which are sometimes down and sometimes return a wrong number.

```console
$ export OPENAI_API_KEY=<your key>
$ rgym build --harness codex
$ rgym run relivegym/price-check --harness codex --model gpt-5.6-luna --name demo-run
```

ReLiveGym lists what the run needs to download or build, and asks before it starts. Our run took 13 minutes and cost
$0.32; the task stops at $3. At the end, ReLiveGym prints the agent's score. To see each step the agent took, open the
run in your browser:

```console
$ rgym watch demo-run
```

![The run in the browser: the agent's sessions on the left, one session in the middle, its requests on the right](docs/images/watch.png)

Codex started 49 sessions in these two days, each at a time it had set itself. In the one shown here, one exchange was
down, so it used the other two. Its six model calls took 18 seconds in reality but almost no time on the agent's
clock: the 8 tasks in the ReLiveGym paper do not count the model's response time. By default, ReLiveGym does
([Presets](docs/time.md#presets)).

The [quickstart guide](docs/quickstart.md) goes through both examples step by step.

## The 8 tasks in the ReLiveGym paper

| task | what the agent does | full length |
|---|---|---|
| [breakout-news](tasks/relivegym/breakout-news/README.md) | reads the news and predicts sudden price moves on prediction markets before they start | 27 days |
| [forecast-portfolio](tasks/relivegym/forecast-portfolio/README.md) | keeps a probability forecast on a set of real-world questions and updates it as news arrives | 31 days |
| [resolution-detection](tasks/relivegym/resolution-detection/README.md) | watches sixty open questions and reports each outcome as soon as the news settles it | 45 days |
| [popularity-prediction](tasks/relivegym/popularity-prediction/README.md) | watches ten AI subreddits and picks out, early, the posts that will be widely discussed | 30 days |
| [daily-digest](tasks/relivegym/daily-digest/README.md) | delivers ten posts of the previous day, once a day, within a one-hour slot | 30 days |
| [filing-tracking](tasks/relivegym/filing-tracking/README.md) | records each new company filing for a fund before the next market open | 61 days |
| [broker-ops](tasks/relivegym/broker-ops/README.md) | looks after a trading account through the broker's web site and answers every margin call in time | 14 days |
| [price-check](tasks/relivegym/price-check/README.md) | reports two crypto prices every hour from exchanges that sometimes fail | 14 days |

Each task also has a two-day version, which is the default. To run the full length with Codex:

```console
$ rgym run relivegym/filing-tracking --config codex
```

[Tasks](docs/tasks.md) describes them in more detail. The code behind the paper's own results is on the branch
[`paper-code`](https://github.com/SaharaLabsAI/ReLiveGym/tree/paper-code).

## Use your own agent, task or environment

- **Agent.** Codex, Claude Code, OpenCode and Hermes work with `--harness`. A plain program can run too: you give
  ReLiveGym its files and the command that starts it. Each agent wakes up through cron or harness-specific mechanisms,
  such as Hermes's scheduler or Codex's sleep tool, as it would in deployment.
  See [Your own agent](docs/your-own-agent.md) and [How an agent is packed](docs/agent-packing.md).
- **Task.** A task is a folder with the agent's instruction, the services it may call and a grader. See
  [Writing a task](docs/tasks.md#writing-a-task).
- **Environment.** An environment is a small web service that is told the current time with each request and answers as
  of that time. [Writing an environment](docs/writing-an-environment.md) builds the garden above from scratch.

## Trading environment

[rgym-trading-preview](https://github.com/SaharaLabsAI/rgym-trading-preview) is an environment built on ReLiveGym. It
takes a trading agent through past months of the Hyperliquid exchange, with the order books, trades and news of that
time.

## How it works

The agent runs in a Docker container. When every program there is waiting, ReLiveGym moves the container's clock to the
next moment something is due. The web addresses the agent calls are answered by environments: a recording of an
exchange, a news archive, a simulated broker. An address that no environment covers is refused, so the agent cannot
look up what happened next. When the period ends, a grader in a container of its own scores what the agent did.

[Concepts](docs/concepts.md) explains each part, and [Time](docs/time.md) explains the clock and its limits.

## Documentation

| page | what it helps you do |
|---|---|
| [Quickstart](docs/quickstart.md) | run the two examples above step by step |
| [Tasks](docs/tasks.md) | choose and run a task, or write one |
| [Your own agent](docs/your-own-agent.md) | test a program of your own |
| [Harnesses](docs/harnesses.md) | set up Codex, Claude Code, OpenCode or Hermes |
| [Data](docs/data.md) | see where each task's data comes from and under what terms |
| [All pages](docs/README.md) | find the command line, file formats and everything else |

## Citation

If you use ReLiveGym, please cite the paper:

```bibtex
@article{jin2026relivegym,
  title={ReLiveGym: Evaluating Long-Lived Agents over Weeks of Replayed Reality},
  author={Jin, Xisen and Li, Jingheng and Chen, Zhenglun and Du, Junyi and Ren, Xiang},
  journal={arXiv preprint arXiv:2610.00710},
  year={2026}
}
```

ReLiveGym is licensed under the [Apache License 2.0](LICENSE); the data keeps the terms of its sources
([Data](docs/data.md#sources-and-licences)). To report a problem or contribute, see [Contributing](CONTRIBUTING.md)
and [Security](SECURITY.md).
