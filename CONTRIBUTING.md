# Contributing to rgym

This page is for anyone who wants to change rgym: how to set up a checkout, run the tests, and get a change
reviewed. If you only want to use rgym, start with the [quick start](docs/quickstart.md) instead.

## Set up a checkout

You need Git, Python 3.12 or later, and for the Docker tests a Docker host (see
[Run the Docker tests](#run-the-docker-tests)). Clone the repository and install it in editable mode, with the
test tools, into a virtual environment:

```console
$ git clone https://github.com/SaharaLabsAI/ReLiveGym.git
$ cd ReLiveGym
$ python3 -m venv .venv
$ source .venv/bin/activate
$ pip install -e ".[dev]"
```

Run the last command at the root of the checkout. From a checkout, the `rgym` command finds the tasks, the
environments and the image recipes in the checkout itself, so a change you make there is what the next command
runs.

## Run the unit tests

The unit tests need no Docker and no network. They run on Linux and macOS. At the root of the checkout:

```console
$ pytest
```

By default `pytest` leaves out the tests marked `docker` (they need a running Docker daemon) and `live` (they call
a live public API). To run one folder, one file or one test:

```console
$ pytest tests/unit/gate
$ pytest tests/unit/test_crontab_merge.py
$ pytest tests/unit/test_crontab_merge.py::test_parse_and_render
```

### Golden files

Some tests compare rendered output with a committed copy of it, a golden file, byte for byte: the gate file and
the compose file of a run, the harness home files and crontabs a run is seeded with, and, under
`tests/unit/driver/golden/run_configs/`, what each run config of the test copy of `relivegym/price-check` and the
two test configs of `probes/time-smoke` become (the effective `run.yaml`, gate file, compose file, schedule and
instruction). `tests/render_golden.py` renders all of them from the code in your checkout. When a change is meant to alter what a run is built from, render them again, read the
diff, and commit the files with the change:

```console
$ python tests/render_golden.py            # write every golden file that differs; remove those nothing renders
$ python tests/render_golden.py --check    # write nothing; exit 1 when a file differs
```

A golden file that changes when you did not expect it to is a sign that the change does more than you meant.

## Run the Docker tests

The stack tests start real runs: the clock, the gate, the detector, environments and an agent's container. They
need a running Docker daemon on `linux/arm64` or `linux/amd64`; on any other platform they are skipped. They do not
build images, so build the images first: the core image and the agent base image, and the image of each harness
whose tests you run.

```console
$ rgym build
$ rgym build --harness codex
$ rgym build --harness opencode
$ pytest -m docker tests/integration
```

A test whose image is missing fails with the command that builds it. The first time, `rgym build --harness codex`
stops with the `docker build` that compiles Codex from source: run it, then `rgym build --harness codex` again. The
compile took about 19 minutes (amd64) and 33 minutes (arm64) on 16-vCPU machines with 64 GB
([Harnesses](docs/harnesses.md#codex)).

The stack tests answer every model call with a scripted mock model, so they need no provider key and spend nothing.
The harness probes that use a real model (see [Change a harness version](#change-a-harness-version)) need that
provider's key, and spend within the probe's budget.

The time library has a suite of its own, in `shim/tests/`. Its script builds a throw-away image with the compiler
and runs every test group inside it; name groups to run only those:

```console
$ shim/tests/run.sh
```

The repository runs no automated tests on its hosting site. Before each tag, maintainers run the unit tests, the
time library's suite and the stack tests by hand, on `linux/arm64` and `linux/amd64`. For 0.1.0 they ran on
2026-12-06 on Ubuntu 24.04 with Docker Engine 29.10, on an AWS m7i.4xlarge (amd64) and an m7g.4xlarge (arm64), with a
development version just before the tag. If you have no Docker host, say so in your change: a maintainer runs the
Docker tests for you.

## Checks before a change is merged

Before a change is merged, and again before each tag, maintainers scan the whole tree for names of internal
systems, hosts, accounts and people, and for anything shaped like a secret. A hit is not a judgement on your
change; it is a request to reword. To keep the scan clean:

- Never put a real key in a test, a fixture or an example. Use the placeholder forms the tests already use, such
  as `unused` or `<your key>`.
- Never write a home path such as the one of your own user. Write `~/…`, `/home/agent/…` or a path inside the
  checkout.
- Never write a real e-mail address. Use an address at `example.com`.
- Text that a task gives the agent (its instruction, wake messages and starting files) says only what would be
  true in a live deployment. It never mentions that the run's clock skips idle time.

## Change a harness version

Each built-in harness is pinned to one version, and the image build checks the pin: a pin check runs at the end of
each harness's image build, and fails the build when the installed program is not the pinned one.

1. Change the pin and nothing else. For Claude Code, OpenCode and Hermes this is the harness's pin file:
   `images/agent/claude/claude.pin`, `images/agent/opencode/opencode.pin`, `images/agent/hermes/hermes.pin`.
   For Codex it is the tag in its build recipe, `CODEX_TAG` in `images/agent/codex.Dockerfile`. In this release
   the Codex version is also written in its pin check (`images/agent/codex/pincheck.sh`) and in the tag of the
   image Codex is compiled in; change those to the same version.
2. Rebuild that harness's image. The pin check runs as part of the build:

   ```console
   $ rgym build --harness opencode
   ```

3. Run the harness probes that apply to the harness, starting with the scripted one, which needs no key. This
   release has no command that runs a probe with a harness, so the scripted probe is the harness's stack test, and
   the others run by their configs:

   ```console
   $ pytest -m docker tests/integration/test_opencode_stack.py
   $ rgym run probes/time --config opencode --name time-opencode
   $ python3 tasks/probes/time/check.py runs/time-opencode
   ```

   The probes, which harness each applies to and how each is run are listed in
   [Tasks](docs/tasks.md#the-probes).
4. Put the probes' results in your change: which probes you ran, with which model, and what each printed.

## Releases

A release is a git tag `vX.Y.Z` on a commit whose `pyproject.toml` says `version = "X.Y.Z"`. Its images are
published as `ghcr.io/saharalabsai/<image>:X.Y.Z`, one tag for arm64 and amd64, each built on a host of that
architecture. Before the tag, the unit tests and the Docker tests are run by hand, the Docker tests on an arm64 and
an amd64 host. Right after the tag, the version in `pyproject.toml` becomes the next development version,
`X.Y.(Z+1).dev0`: `rgym doctor` reads a version with a development or local part as an untagged install, for which
no images are published.

## Commits and review

- One topic per change. A change that fixes a bug and renames a module is two changes.
- A commit's subject line is in the imperative ("Refuse a window outside the span"), with a body that says what
  changed and why.
- New behaviour comes with tests. A unit test where one can show it; a stack test where it needs a run.
- When a change adds or changes a key, a command, a flag or a message, the same change updates the documentation.
  The references are in `docs/reference/`: the file formats, the run config, the command line, providers and
  names.
- Contribution terms: <TO FILL: contribution terms, if any>.

Open the change as a pull request on `https://github.com/SaharaLabsAI/ReLiveGym`. Say what you ran: the unit tests, the
Docker tests and on which platform, the probes.

## Where to ask

- Questions, bugs and proposals: the repository's issues, at `https://github.com/SaharaLabsAI/ReLiveGym/issues`.
- A security problem: do not open an issue; follow [SECURITY.md](SECURITY.md).
- Conduct: [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).

## See also

- [Quick start](docs/quickstart.md)
- [Harnesses](docs/harnesses.md)
- [Command-line reference](docs/reference/cli.md)
- [Security](SECURITY.md)
