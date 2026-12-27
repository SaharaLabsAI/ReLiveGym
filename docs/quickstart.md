# Quickstart

This page goes through two examples. The first opens a shell in a small world and needs no API key. The second gives
Codex two days of work and grades it.

## What you need

- Docker Engine 28 or later, with BuildKit and the Compose plugin 2.33.1 or later. Docker Desktop on a Mac includes
  both.
- Python 3.12 or later, and git.
- Linux on arm64 or amd64, or a Mac with Docker Desktop. Windows through WSL2 is untested.
- For the second example, an OpenAI API key.

Run the `rgym` command on the machine that Docker runs on, not against a remote Docker.

## Install

```console
$ pip install "rgym[hf] @ git+https://github.com/SaharaLabsAI/ReLiveGym"
$ rgym doctor
```

ReLiveGym is not on PyPI, so install it from this address, preferably into a virtual environment. The `hf` extra lets
it download the tasks' data from Hugging Face.

`rgym doctor` checks Docker, memory, disk space and your API keys, one line each. A line that starts with `FAIL` must be
fixed first. A `warn` line is fine: before your first run, it says that no images have been built and which keys are
not set. The [command line reference](reference/cli.md#rgym-doctor) explains every check.

## Example 1: a shell in a world

```console
$ rgym bash --world examples/garden
```

The first time, ReLiveGym asks whether it may build two Docker images. Press Enter. After that you are on the agent's
computer, in a world with one garden bed at `https://garden.example`. A plant there grows 2 cm for each day the soil is
moist, and the soil stays moist for two days after a watering.

```console
agent@devbox:/workspace$ date -u
Sun Mar  1 09:00:04 UTC 2026
agent@devbox:/workspace$ curl -s -X POST https://garden.example/beds/1/plant -d seed=bean
{"t":"2026-03-01T09:00:15Z","planted":"bean","height_cm":0.0,"soil":"moist"}
```

The computer's clock says 1 March 2026. The garden is not on the internet: ReLiveGym passes the request to a small
service that plays the garden, together with the time of the request.

```console
agent@devbox:/workspace$ sleep 3d; date -u; curl -s https://garden.example/beds/1
Wed Mar  4 09:00:21 UTC 2026
{"t":"2026-03-04T09:00:21Z","planted":"bean","height_cm":4.0,"soil":"dry"}
```

`sleep 3d` returns at once. Nothing else is running on the computer, so ReLiveGym moves the clock to the moment the
sleep ends. The garden then answers with the bed as it is three days after planting.

An agent can also wait for something to happen. This command waits for the garden's next notice:

```console
agent@devbox:/workspace$ curl -s -X POST https://garden.example/beds/1/water
{"t":"2026-03-04T09:00:30Z","planted":"bean","height_cm":4.0,"soil":"moist"}
agent@devbox:/workspace$ node -e 'new WebSocket("wss://garden.example/notices").onmessage = (m) => { console.log(m.data); process.exit() }'
{"t":"2026-03-06T09:00:30Z","bed":1,"notice":"needs water"}
```

The notice comes two days later on the agent's clock, and a moment later on yours.

Type `exit` to leave. ReLiveGym then removes the containers and everything the shell did. With `--keep` it keeps the
record, which you can open with `rgym watch`.

While you sit at the prompt, the clock runs at normal speed, because ReLiveGym cannot know how long you will think.
[Time](time.md) explains when the clock moves.

## Example 2: a graded run

In the task [price-check](../tasks/relivegym/price-check/README.md), an agent reports the price of BTC and ETH every
hour. It reads the prices from three exchanges. They answer from a recording, and they fail now and then as real
services do: they are down, slow, or return a wrong number. This run covers two days, 1 and 2 March 2026.

### Build the Codex image

```console
$ export OPENAI_API_KEY=<your key>
$ rgym build --harness codex
```

This prepares a Docker image with Codex in it. ReLiveGym can move the clock only for programs that use the system's
standard C library, and OpenAI's own Codex download does not. So the image contains Codex compiled from its unchanged
source code, which the command downloads. If the download fails, the command tells you how to compile Codex on your
own machine, which takes 20 to 50 minutes. To use a newer Codex, see [Another version of
Codex](harnesses.md#another-version-of-codex).

You can also put the key in a file named `.env` in the folder you run `rgym` from. The agent never sees the key:
ReLiveGym adds it to the agent's model calls on their way out.

### Run it

```console
$ rgym run relivegym/price-check --harness codex --model gpt-5.6-luna --name demo-run
```

ReLiveGym first lists what is missing on your machine:

```console
rgym: this run needs things that are not on this machine:
  data    exchanges.candles    2026-03-01 → 2026-03-03    no published copy; built from the public market-data endpoints of Binance, OKX and KuCoin (…)
  data    exchanges.traces     whole    built with exchanges.candles
  truth   closes               built with exchanges.candles
  image   rgym-agent-relivegym.price-check-codex    the task's layer    built here (a few minutes)
  image   rgym-grader-relivegym.price-check         the grader          built here
rgym: build them now? [Y/n]
```

Press Enter. ReLiveGym then builds the data from the exchanges' public market data, which takes about a minute, and
starts the agent:

```console
rgym: harness codex ready · run demo-run · window 2026-03-01T00:00Z → 2026-03-03T00:00Z (sim, instant-model-call) · budget openai $3.00
rgym:   03:39  2026-03-01T02:05Z · openai $0.02 of $3.00 · checkpoints 0
rgym:   03:42  2026-03-01T15:05Z · openai $0.08 of $3.00 · checkpoints 0
rgym:   03:47  2026-03-02T11:05Z · openai $0.23 of $3.00 · checkpoints 1
```

Each line shows your time, the agent's time and what the agent has spent. The run stops calling the model at $3.

At the beginning, ReLiveGym starts Codex once, with the task's instruction. From then on Codex decides for itself when
to work. In this run it put a line into its crontab that opens a new session at five minutes past every hour, and it
worked through 49 sessions in the two days.

When the two days are over, the run is graded:

```console
rgym: window end · graded: score 1.0 · openai $0.32 · 12 min 40 s · local build of the data: not a benchmark score
rgym: rgym watch demo-run
```

The score is the share of hours for which the agent reported a price within 0.05 % of the right one. The last words
mean that your data came from the exchanges today and may differ slightly from the data behind the paper's results.

If you want to leave the run alone, press Ctrl-C once. It goes on in the background. `rgym resume demo-run` shows its
progress again, and `rgym stop demo-run` ends it early and grades it.

### Look at the run

```console
$ rgym watch demo-run
```

Open the address it prints. You see the agent's sessions, each request it made with the answer it got, its files and
its spending. This also works while the run is going on.

![The run in the browser: the agent's sessions on the left, one session in the middle, its requests on the right](images/watch.png)

In the session shown here, the exchange OKX answered with an error. The agent reported the price that the other two
agreed on.

The page shows two durations. "900 ms on clock" is how far the agent's clock moved during the session. "6 calls in
17.9 s real" is how long its model calls took in reality. They differ because this task, like all 8 tasks in the
ReLiveGym paper, uses the clock preset `instant-model-call`: the agent's own programs take their real time, and model
calls take almost none, so the speed of the model provider does not change the result. ReLiveGym's default,
`skip-idle`, also counts the model calls in full. To run the task that way, add `--preset skip-idle` to the command.
See [Presets](time.md#presets).

The same record is in the folder `runs/demo-run/`:

| file or folder | what it holds |
|---|---|
| `run.yaml` | every setting of the run. `rgym run runs/demo-run/run.yaml --name demo-run-2` repeats it |
| `artifacts/workspace/` | the agent's files at the end |
| `artifacts/cron-logs/` | the output of the agent's sessions |
| `grades/` | the grader's result, with its details |
| `scores.jsonl` | one line for each time the run was graded |

### Change something and compare

Run the same two days with another model:

```console
$ rgym run relivegym/price-check --harness codex --model <model> --name demo-run-3
```

Or with another harness, after `rgym build --harness claude-code` and with an Anthropic key:

```console
$ rgym run relivegym/price-check --harness claude-code --model <model> --name demo-run-4
```

`--variant s001` runs the full two weeks of the task instead of two days. Add `--dry-run` to any of these commands to see
the settings without starting anything.

## If something goes wrong

| what you see | what to do |
|---|---|
| `OPENAI_API_KEY is not set` | export the key, or put it in `.env` in the folder you run `rgym` from |
| `image rgym-agent-codex is not on this machine` | run `rgym build --harness codex` |
| `Docker Engine …: rgym needs 28 or later` | upgrade Docker |
| `www.okx.com refused this machine`, or the same for another exchange | the exchange does not serve your location. Run from another machine, or try a task whose data is published, such as `relivegym/broker-ops` |
| `runs/demo-run exists` | choose another `--name`, or delete that folder |
| `pip install` fails inside the agent's container | nothing can be installed during a run. [Your own agent](your-own-agent.md#packages) shows how to add packages to the image |
| a wait inside the container takes as long as in real life | the program is a static binary, which ReLiveGym's clock cannot reach. See [Time](time.md#limits-you-will-meet) |

The [command line reference](reference/cli.md) lists every message.

## Next

- [Tasks](tasks.md): run one of the other seven tasks.
- [Your own agent](your-own-agent.md): test a program of your own.
- [Concepts](concepts.md): the words that these pages use.
