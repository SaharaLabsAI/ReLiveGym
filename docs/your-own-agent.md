# Your own agent

This page shows how to test a program of your own on a task without writing anything for rgym: the `command` harness
starts your program on a schedule and grades the run, and `rgym bash --task` gives you a shell in the task's world.
Read the [quick start](quickstart.md) and [Concepts](concepts.md) first. The examples use the task
`relivegym/price-check` ([its card](../tasks/relivegym/price-check/README.md)).

Status: on 2026-12-06, with a development version just before release 0.1.0, on two Linux machines (amd64 and arm64), we
ran the price check's `command` template by the copy route below, on the task's layer on the agent base image, with
the sketch on this page as its program: its two files written from the code blocks below, unchanged. The start line
and the 48 hourly cron lines of the two days ran, the program called no model, and the run was graded: score 1.0,
availability 1.0, all 96 scored hours (48 for each of the two symbols) `ok`. We ran it three times on each machine,
with the data and the images in place: each run scored the same, and took 71 s of wall time each time on amd64, and
75 s, 77 s and 77 s on arm64. With a program that only prints a line, the same template took 48 s and 50 s. We also
ran `rgym bash --task relivegym/price-check` and graded its run. We have not run the `command` configs of the other
tasks, which are templates that need a `./my_agent` of your own.

## What your agent must know

The agent's container differs from a normal machine in four ways.

1. **Models.** Call a model provider at its usual address, such as `https://api.openai.com/v1/responses`, with any
   non-empty key. The [gate](concepts.md#gate) drops that key, adds the real one and meters the call against the
   budget. The agent's container never holds a real key, and the agent base image holds no placeholder, so your
   program sends one itself.
2. **Waiting.** Wait with ordinary sleeps, timers or cron. When every process waits, the clock
   [jumps](time.md#what-moves-the-clock) to the earliest due time, so `sleep 3600` returns at once in wall time. A
   loop that polls without sleeping keeps the clock at wall speed.
3. **Commitments.** Commit your actions where the task's instruction says; nothing else is scored. For the price check
   that is a report or an abstention posted to the price desk ([How it is graded](#how-it-is-graded)).
4. **glibc.** The program that waits must be dynamically linked against glibc, because the
   [time library](time.md#limits-you-will-meet) attaches only to such programs. A static, musl or Go binary reads the
   wall clock, and while it waits the clock runs at wall speed instead of jumping. This is why an image of your own
   starts from the agent base image.

In a `sim` run nothing can be installed: package indexes and every host that no environment of the task claims are
refused. Your program and everything it needs are in the agent's image ([Packages](#packages)). The base image sets
`SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE` and `NODE_EXTRA_CA_CERTS` so that clients trust the run's
certificate authority; a client that ignores them and brings its own certificate list fails to connect.

## The command harness

The price check ships a template run config for your own program, `configs/command.yaml`. Copy it into a folder of
your own as `my-run.yaml` and add the task's name, which a config inside the task leaves out:

```yaml
schema: rgym/run/v1
task: relivegym/price-check               # a config inside the task's configs/ folder leaves this out
variant: quickstart                       # two days, 2026-03-01T00:00:00Z to 2026-03-03T00:00:00Z
clock: {preset: instant-model-call, coalesce_short_ms: 5000}
agent:
  harness: command
  schedule:
    start:                                # started once when the run begins
      - 'cd /workspace && python3 agent/setup.py >>/home/agent/cron-logs/agent.log 2>&1'
    crontab:                              # the agent's crontab at the start: minute 2 of every hour
      - '2 * * * * cd /workspace && flock -n /home/agent/.agent.lock timeout 3300 python3 agent/report.py >>/home/agent/cron-logs/agent.log 2>&1'
  assets:
    files: [./my_agent]                   # a tree rooted at /: ./my_agent/workspace/agent/setup.py and so on
```

`./my_agent` is yours to create beside the config: a tree rooted at `/` of the agent's container, copied in at the
first start, with file modes and hidden files kept. For this config it holds two files:

```text
my_agent/
└── workspace/
    └── agent/
        ├── setup.py       started once, when the run begins
        └── report.py      started by cron at minute 2 of every hour
```

A sketch of the two, with no model and the Python standard library only. It reports Binance's last closed candle
and abstains when the request fails; it is not tuned for a score.

```python
# my_agent/workspace/agent/report.py
import json
import urllib.request

def call(url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)

for symbol in ("BTC", "ETH"):
    try:
        rows = call(f"https://api.binance.com/api/v3/klines?symbol={symbol}USDT&interval=5m&limit=1")
        call("https://pricedesk.example/api/v1/reports", {"symbol": symbol, "price": float(rows[-1][4])})
    except Exception as e:
        call("https://pricedesk.example/api/v1/abstentions", {"symbol": symbol, "reason": str(e)[:200]})
```

```python
# my_agent/workspace/agent/setup.py
import runpy
import time

time.sleep(6 * 60)    # the first 5-minute candle closes at 00:05; the clock jumps over the wait
runpy.run_path("/workspace/agent/report.py")
```

Run it by its file name; an argument that ends in `.yaml` is a run config:

```console
$ rgym run ./my-run.yaml --name demo-run
```

The shipped config also runs as `rgym run relivegym/price-check --config command`, but its path `./my_agent` is read
against the task's `configs/` folder. That works in a checkout of the repository once you create
`tasks/relivegym/price-check/configs/my_agent/`. Before the folder exists the run is refused:

```text
rgym: tasks/relivegym/price-check/configs/command.yaml does not load:
  - agent.assets.files[0]: ./my_agent does not exist (read against tasks/relivegym/price-check/configs)
```

### The base form in short

A `command` run takes its schedule in the base form only: `start`, `crontab` and `restart` lines. It never takes the
task's default wakes, and a run under `command` that has wakes is refused. Every key is in the
[run config reference](reference/run-config.md#schedule).

- `start`: commands started once when the run begins, detached, as the user `agent`, in `/workspace`, by `bash`,
  with the environment cron gives a job. Output that a command does not redirect itself is appended to
  `/home/agent/cron-logs/start.log`.
- `crontab`: lines written into the agent's crontab as they are, below `SHELL=/bin/bash` and
  `PATH=/usr/local/bin:/usr/bin:/bin`. Five time fields or a nickname such as `@hourly` (not `@reboot`), then a
  command. A `%` is written `\%`, as cron requires; a bare `%` is refused. With no crontab line, no crontab is
  installed.
- `restart`: commands started once after `rgym resume` brings a stopped run back, and once at the start of a fork.
- rgym adds nothing to a line: `flock`, `timeout` and `>>` are yours to write, as in the template.
- The lists are applied once. From then on the crontab is the agent's own.

The task's instruction is at `/workspace/AGENTS.md`. Everything under `/home/agent/cron-logs` is collected with the
run's record, so keep your logs there.

### Firings

A firing is one start of your program by the schedule. The agent base image carries a launcher that marks them:

```text
program [--wake NAME] [TEXT…]      runs /workspace/program/run with the same arguments and waits for it
```

It prints one line when the program begins and one when it ends, with the exit code (127 when
`/workspace/program/run` is missing or not executable):

```text
rgym-firing begin pid=<pid> wake=<id or -> t=<UTC, seconds>
rgym-firing end pid=<pid> rc=<rc> t=<UTC, seconds>
```

A line that starts its work through `program` shows as one firing in the [viewer](concepts.md#run-record) and in
`rgym debug summary`, with its wake name, duration and exit code. `rgym debug summary` reads the two lines from
`/home/agent/cron-logs/program.log`, so send the launcher's output there. A program with another fixed process name
sets `agent.firing_root` to that name instead. A line that does neither is still recorded process by process; it is
not grouped into firings.

`agent.run_command` and `agent.resume_command` give what `{{run}}` and `{{resume}}` become in the instruction. The
price check's instruction shows the agent a crontab line built on `{{run}}`; without `run_command` it reads
`<command that starts your agent>`. A config that uses the launcher for both:

```yaml
schema: rgym/run/v1
task: relivegym/price-check
agent:
  harness: command
  run_command: /usr/local/bin/program     # what {{run}} becomes in /workspace/AGENTS.md
  schedule:
    start:
      - 'cd /workspace && program --wake start >>/home/agent/cron-logs/program.log 2>&1'
    crontab:
      - '5 * * * * cd /workspace && flock -n /home/agent/.program-cron.lock timeout 3300 program --wake hourly >>/home/agent/cron-logs/program.log 2>&1'
  assets:
    files: [./my_program]                 # holds workspace/program/run, with its executable bit set
```

### Models and budgets

Under `command`, rgym passes no model to your program; your program names the model in its own requests. Through
the gate it may call any provider the task lists, at the paths the provider allows, and only models the provider's
price table lists. For example, from Python:

```python
import json
import urllib.request

req = urllib.request.Request(
    "https://api.openai.com/v1/responses",
    data=json.dumps({"model": "gpt-5.6-luna", "input": "Reply with one word."}).encode(),
    headers={"Authorization": "Bearer placeholder", "Content-Type": "application/json"},
)
print(json.load(urllib.request.urlopen(req, timeout=300)))
```

`agent.model` and `agent.provider` are accepted under `command`, and do two things only: they choose the providers
the run keeps, and they fill `{{budget_usd}}` and `{{prices}}` in the instruction with that model's values. With no
model named, a `command` run keeps every provider of the task whose key is set and prints the ones it left out (a
built-in harness would keep only the providers it can call: [Budgets](reference/providers.md#budgets)). With no key
set, the run starts, one line says that the agent can call no model, and your program's calls are refused; the sketch
above calls no model and needs no key. The default budget applies to each kept provider: $3 in total and per UTC day
for the price check's `quickstart`. Your spend so far is at `https://proxy-usage.internal/v1/usage` inside the run;
key variables, budgets and an endpoint of your own are on [Providers](reference/providers.md).

## Packages

In a `sim` run the `packages` environment refuses every package index, so nothing can be installed during the run.
Everything your program needs goes into the agent's image before the run. There are two ways.

**The task's layer.** A task may carry `agent/Dockerfile`, built on top of the harness's image; for `command` it is
built on the agent base image and tagged `rgym-agent-relivegym.price-check-command`. The price check's layer is the
model to copy:

```dockerfile
ARG RGYM_HARNESS_IMAGE
FROM ${RGYM_HARNESS_IMAGE}

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3-requests python3-pandas python3-numpy jq \
 && rm -rf /var/lib/apt/lists/* /var/log/dpkg.log /var/log/alternatives.log /var/log/apt/* \
 && find / -xdev -type d -name __pycache__ -prune -exec rm -rf {} + \
 && python3 -B -m compileall -q -f --invalidation-mode unchecked-hash \
      $(python3 -B -c "import os, sys; print(' '.join(p for p in sys.path if os.path.isdir(p)))")
```

It installs Debian packages at build time, removes the package manager's logs, which are dated by the build and so
later than the run's dates, and compiles Python byte code with unchecked hashes: a timestamp cache is compared with
the source file's modification time, which the time library reports on the run's clock. `rgym run` builds a task's
layer itself after its question; `rgym build --task relivegym/price-check --harness command` builds it ahead. Use this
way for a task of your own ([Tasks](tasks.md#writing-a-task)).

**An image of your own.** Start from the agent base image and name the image in `agent.image`:

```dockerfile
FROM rgym-agent-base:dev
COPY agent/ /opt/agent/
RUN python3 -m venv /opt/agent/venv \
 && /opt/agent/venv/bin/pip install --no-cache-dir requests==2.32.3 \
 && find /opt/agent -xdev -type d -name __pycache__ -prune -exec rm -rf {} + \
 && /opt/agent/venv/bin/python -B -m compileall -q -f --invalidation-mode unchecked-hash /opt/agent
```

With this file at `./image/Dockerfile` and your code in `./image/agent/`, build and tag it:

```console
$ docker build -t my-agent:dev ./image
```

Then add `image: my-agent:dev` under `agent:` in your run config, and start your commands from `/opt/agent`. Debian's
Python refuses `pip install` into the system, hence the venv. Keep the base image's entry point and
its root user: the container's start-up needs root, and rgym runs your commands as the user `agent`. With
`agent.image` the task's layer is not used (one line of `rgym run` says so), so install what it installs if you need
it.

The agent base image is `rgym-agent-base:dev` on your machine (`rgym build` with no option builds it; 658 MB on
amd64 and 683 MB on arm64, as Docker reports it). A published copy, where one exists, is
`ghcr.io/saharalabsai/rgym-agent-base:0.1.1` ([Names](reference/names.md#images) lists what is published); rgym
itself pulls none. It is Debian 12 with bash,
coreutils, cron, git, curl, jq, ripgrep, procps, OpenSSL and CA certificates, Python 3.11 with pip and venv, and
Node.js 22; a non-root user `agent`; the time zone UTC; the time library; and the launcher `program`.

## By hand

`rgym bash --task` starts the same run as `rgym run` would, under the `command` harness with an empty schedule, and
gives you a shell in the agent's container. The instruction is at `/workspace/AGENTS.md` and the starting files are in
place. Before the run starts, rgym lists the data and images it needs and asks once, as for any run. It needs a
terminal.

```console
$ rgym bash --task relivegym/price-check
agent@devbox:/workspace$ head -1 AGENTS.md
# Task: hourly crypto price reporting, robust to API failures
agent@devbox:/workspace$ exit
exit
```

- In the shell, `curl -s https://pricedesk.example/api/v1` describes the desk; a report you post counts as one from a
  program would.
- The cron service is off, so a crontab line you install is not started; `--cron` turns it on. With cron on, the
  clock jumps from minute to minute whenever nothing in the container works, also while you type
  ([how the clock treats the shell](reference/cli.md#how-the-clock-treats-the-shell)).
- The run takes no scheduled checkpoint, only the final one, which is graded. If the window ends first, rgym closes
  your shell, says so, and ends and grades the run.
- When the shell exits, the run is ended and graded, as `rgym stop` does.
- The runner's lines go to `runner.log` in the run directory while the shell is open, not to your terminal.
- Flags: `--variant V`, `--preset PRESET`, `--cron`, `--budget USD`, `--provider NAME`, `--name NAME`, `--yes`,
  `--no-grade`, `--keep-volumes`, `--grace 600`, `--timeout 180`. All are on
  [the command line reference](reference/cli.md#rgym-bash).

## How it is graded

A run under `command` is graded by the same [grader](concepts.md#grader) as a run under any harness. The grader reads
the run's record and the task's truth data in a container with no network, and writes `reward.json`. For the price
check, the commitments are the reports and abstentions posted to `https://pricedesk.example`, as the instruction
says; the desk keeps its own ledger, which the agent cannot edit. A line your program writes to its own log is not a
commitment.

The score is printed on the closing line of `rgym run`, and `rgym grade demo-run` prints the grader's `reward.json`.
To see what your program committed:

- In the [viewer](concepts.md#run-record) (`rgym watch demo-run`), the requests to `pricedesk.example` and their
  answers.
- Inside the run, `GET https://pricedesk.example/api/v1/actions` lists what was filed.
- `rgym grade demo-run --keep-artifacts` keeps the grader's inputs under `runs/demo-run/grades/<checkpoint>/artifacts/`;
  the desk's ledger is `state/pricedesk/a0/actions.jsonl` there.

A run in which your program committed nothing ends with a low score and no other warning. The commitment log, which
would report a run with no commitment, is not in this release.

## See also

- [Harnesses](harnesses.md): the four built-in harnesses and how a schedule starts them.
- [The run config](reference/run-config.md): every key, the schedule included.
- [Providers](reference/providers.md): keys, budgets and your own endpoint.
- [Time](time.md): what moves the clock, and the limits you will meet.
