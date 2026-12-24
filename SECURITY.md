# Security

This page says what an agent can and cannot reach during a run, what rgym protects and what it leaves to Docker
and to you, where your keys go, and how to report a vulnerability. The words used here are defined in
[concepts](docs/concepts.md).

rgym is a test instrument. It decides what the agent's network traffic reaches and keeps a record of it, and it
relies on Docker's container isolation for everything else. It does not make safe code that you would not
otherwise run on your machine.

## What the agent can reach

Every request the agent makes leaves its container through the [gate](docs/concepts.md#gate) and goes either to a
model provider the run keeps or to exactly one environment. What happens then depends on the run's mode.
`real` mode is experimental ([sim and real](docs/time.md#sim-and-real)).

| the agent asks for | `sim` | `real` (experimental) |
|---|---|---|
| a host an environment of the world answers for | that environment answers, with its state at the run's time | that environment answers; a pass-through environment forwards to the live host |
| a model provider the run keeps | forwarded to the provider, with your key added by the gate, within the run's budget | the same |
| any other host | the name does not resolve; anything that still reaches the gate for such a host goes to the default environment, `web`, which refuses it | the default environment forwards it to the live internet |
| a package index or a code host | refused by the `packages` and `code` environments | forwarded to the live host |
| a request that changes something (for example a POST that the environment does not declare a read) | refused, unless the environment declares that request | refused, unless the run sets the environment's write policy to `forward`; never forwarded for an environment marked `money: true` |

The default environment `web` refuses, in both modes and whatever the policy says, transaction broadcasts and a short
list of unauthenticated write channels (messaging and webhook endpoints, a paste site's API).

**A `real` run acts on the real internet** with whatever the agent sends, through the environments that pass
through. Run it only with an agent and a world you would let loose on the live hosts it can reach.

## How the path is enforced

- The agent's container is attached to one internal Docker network whose only other member is the gate. The gate
  is the agent's name server and the end of every connection it opens.
- The gate presents certificates signed by a certificate authority made for the run. That authority is installed in
  the agent's container, so TLS from the agent ends at the gate, by design, inside the run. Its private key stays in
  the gate's own volume.
- Environments sit on a second internal network with the gate, the clock and the detector. An environment reaches an outside host
  only through the gate, and only the hosts its `env.yaml` lists in `sources`.
- Model keys, and the keys an environment uses for a paid service, are added by the gate on the way out. They never
  enter a container that the agent or an environment controls. Spend is metered at the gate and capped by the run's
  budgets.

## What the agent cannot reach

- **The grader.** It runs in a separate container with no network (`--network none`) and a read-only root file
  system, after or beside the run.
- **The truth data.** It is mounted only into the grader, never into the agent's container or an environment.
- **The run's record.** It is written by the runner, the gate and the detector, outside the agent's container.
- **The environments' data.** An environment's container holds data from after the run's current time. The agent
  reaches it only through the environment's declared routes, which answer with what was visible at the time of the
  request.

## What rgym protects and what it leaves to Docker

The facts below are the containers as rgym renders them:

- No container of a run is privileged.
- The agent's programs run as the non-root user `agent` (uid 1000). The container's start-up script runs as root to
  put the starting files in place, then hands over.
- The detector shares the agent container's process namespace, so that it can see the agent's processes from
  outside. It runs with one added capability, `SYS_PTRACE`, and a read-only file system.
- The agent's container runs under Docker's default seccomp profile. For a harness that needs a few system calls
  answered "not implemented" (OpenCode), rgym applies a copy of Docker's default profile with those calls answered
  that way.
- The viewer and the clock's control port listen on `127.0.0.1` only. The viewer answers only a request addressed
  to `127.0.0.1` or `localhost`, so that a web page whose own name is pointed at your machine cannot read a run's
  prompts, answers and files through your browser.

**The agent owns its container.** It may change its own files, its crontab, its instruction file and its harness's
settings. rgym records those changes; it does not block them.

What rgym leaves to Docker: the isolation between containers and between a container and your machine. What it
leaves to you: the Docker host itself, who can use its Docker daemon, and the keys you give it.

## Keys and run records

- **Where keys are read.** From your shell, then from a `.env` file in the folder you run `rgym` from. From `.env`
  rgym takes only the variables it uses. The names and the lookup order are in the
  [providers reference](docs/reference/providers.md#keys).
- **The folder you run rgym from is trusted like your shell.** Every `RGYM_*` line of its `.env` that your shell
  does not set is set for rgym: `RGYM_CONFIG_DIR` moves the folder of your provider files, `RGYM_DATA_ROOT` and
  `RGYM_DATA_<ENV>_<NAME>` choose the data folders that runs mount, and `RGYM_HOST_*` chooses the folders of your
  machine that an environment's sidecar mounts. The folder's own `tasks/`, `envs/`, `worlds/`, `examples/` and
  `datasets/` are also found before rgym's, by the same names (rgym prints one line when a name hides one of its
  own). A content repository you cloned may ship a `.env` and such folders, so do not run rgym from a folder whose
  `.env` you did not write.
- **Where keys go.** Into the gate's container only, by name. The compose file and the run's record hold the
  variable's name, never its value. The gate adds a key to the requests it forwards to one address, and that
  address and the variable can come from the task you run: its providers, a run config shipped with it, or an
  environment's `credentials`. Before a run is made (by `rgym run` or `rgym fork`), and in a dry run, rgym lists
  each variable with its address and who names it; read that list before you run a task from someone you do not
  know:

  ```text
  rgym: the gate adds these keys to the requests it forwards, each to this address only:
    OPENAI_API_KEY -> https://api.openai.com (provider openai)
  ```

- **A run directory you received.** rgym trusts the run directory it opens again: to resume, continue, fork or grade
  a run it reads the providers, with their addresses and key variables, from the run's `run.yaml`, and the data
  folders of your machine from its record. Resuming or forking a run directory someone sent you would send your keys
  where its `run.yaml` says. Open a run directory you received with `rgym watch` only, and resume, continue, fork or
  grade only runs you made.
- **Placeholders.** The images of the built-in harnesses carry placeholder credentials so that each harness starts.
  They are not secrets; the gate replaces them with your key on the way out.
- **What a record keeps.** By default a run's record keeps the bodies of requests and answers in full: what the
  agent sent to environments and received from them, and the model calls with their prompts and answers. A run
  directory may therefore hold anything the agent read, wrote or was told. Treat it like the data it contains
  before you share it.
- **Keeping hashes instead.** `store_bodies: hash_only` keeps a hash of each body in place of the body. A task sets
  it per environment, in `world.environments.<name>.capture.store_bodies`; a provider sets it in its `store_bodies`
  field, which a run config can change under `providers.<name>`. The keys are in the
  [task.yaml reference](docs/reference/task-yaml.md#world) and the
  [providers reference](docs/reference/providers.md#the-provider-file).

## Content you install

A content package, or a task you got from someone else, is code you chose to run. Some of it runs in a container,
and some on your machine, outside any container:

- An environment's code, the module its `env.yaml` names in `entry`, runs in a container behind the gate. An
  environment's sidecar (an extra container beside it; no shipped environment uses one) is also attached to the
  outside network.
- A grader runs in a container with no network.
- A task's `agent/Dockerfile` and an environment's `Dockerfile` are built on your machine.
- **A data recipe runs on your machine,** as a Python process of the interpreter rgym runs on, with every variable of
  rgym's environment: the model keys, `HF_TOKEN` and cloud credentials your shell holds, and the `RGYM_*` lines of
  `.env`. A registry entry of any content package may name one. It runs on `rgym data build`, and in `rgym run` and
  `rgym bash` when the list before the run has a line `no published copy; built from …` and you answer yes, or give
  `--yes`. A recipe may also import code of an environment on your machine: the exchanges' recipe imports the broker
  environment's own module.
- **A probe's script runs on your machine:** `check.py` of `probes/time` and `run.py` of `probes/codex-time`, when
  you run them.
- **A content package's module is imported on your machine** when the package is first needed: when a name under
  its prefix is looked up, when a path leads into it, when names are listed (`rgym tasks list`, `rgym envs list`,
  and the names offered for one that is not found), when `rgym data status` with no name or `rgym debug data gc`
  reads what every content file declares, and, for a package with a data registry, when a data entry is looked up.
  Installing the package does not import it ([content packages](docs/reference/names.md#content-packages)).
- **A task's paths are not kept inside its folder** in this release. The instruction, the wake messages, the trees
  of starting files and a service's files may name a path outside the task's folder, and the file is then put into
  the agent's container, and from there into the model's context. Read a task's `task.yaml` before you run it.

Read what you install as you would read any other code you run.

## Reporting a vulnerability

Report a vulnerability to <TO FILL: the reporting address>. Please do not open a public issue for a vulnerability.

Include:

- the rgym version (`rgym --version`) and how you installed it;
- your platform: the operating system, the architecture and the Docker Engine version (`docker version` prints the
  last two);
- what an agent, an environment or a task can do that it should not, and the steps that show it;
- for a key or a record that leaks, which file or which request carries it.

## Supported versions

| version | supported |
|---|---|
| 0.1.0 | yes |

## See also

- [Concepts](docs/concepts.md)
- [Environments](docs/environments.md)
- [Providers](docs/reference/providers.md)
- [Contributing](CONTRIBUTING.md)
