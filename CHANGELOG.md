# Changelog

Every release of rgym, newest first, one section per release.

## 0.1.2, 2026-12-26

- **Codex no longer has to be compiled on your machine.** `rgym build --harness codex` downloads Codex compiled for
  rgym, for arm64 and amd64, in place of a build of 20 to 50 minutes.
- **Codex 0.180.0**, up from 0.160.0, and any other version on request: `rgym build --harness codex@VERSION`
  ([Another version of Codex](docs/harnesses.md#another-version-of-codex)). After you change a harness image, `rgym run`
  offers to rebuild the task images made from the old one.
- **Prices for GPT-6.3 Astra and GPT-6.2 Sol**, which Codex 0.160.0 could not run. A price row can now say what cache
  writes and long requests cost ([Prices](docs/reference/providers.md#prices)).
- **`rgym watch` shows two durations for a session**: how far the run's clock moved, and how long the model calls took
  in real time. They differ when the clock preset does not count model calls.
- **The project is called ReLiveGym.** The command, the Python package and the image names stay `rgym`.
- **New README and quickstart**, and shorter pages under `docs/`.

Rebuild your images after the upgrade: `rgym build`, and `rgym build --harness codex` for Codex.

## 0.1.1, 2026-12-25

- **Published data can come in bundles.** A Hugging Face repository may keep an artifact of many small files as a few
  `.tar` files with a `bundles.json`. rgym downloads the bundles that hold the files a run needs, unpacks those files
  and deletes the bundle; the files and their hashes are the same as before
  ([Data](docs/data.md#where-data-lives)). rgym 0.1.0 does not read bundles: it says that such files are not
  published. To upgrade:

  ```console
  $ pip install --upgrade "rgym[hf] @ git+https://github.com/SaharaLabsAI/ReLiveGym"
  ```

- **The time library works with either layout of glibc's condition variables.** A Debian 12 security update of glibc
  (`2.36-9+deb12u15`) moved a private field the library reads. An agent image built since then compiles the library
  with the new headers and runs it on the older glibc, so timed waits on the monotonic clock ended at once: a run
  with a browser open skipped no idle time. The library now asks the glibc it runs on. Rebuild your images after the
  upgrade: `rgym build`.
- **The check for free disk space** no longer counts a part of a file, left by a fetch that was killed, as fetched.

What 0.1.0 lists under "Not in this release" is not in 0.1.1 either, except for its last point: the news index, the
Polymarket store and the three truth sets are published, and were when 0.1.0 came out.

## 0.1.0, 2026-12-23

First public release.

Install it with `pip` from the git repository:

```console
$ pip install "rgym[hf] @ git+https://github.com/SaharaLabsAI/ReLiveGym"
```

rgym is not published on PyPI. Install it from the git URL above. Docker is the only infrastructure it needs.
The code is licensed under the Apache License 2.0; `NOTICE` lists the third-party software in the images.

It contains:

- The framework: the clock, the detector, the gate, the environment runtime, the runner, the grader, the viewer and
  the data registry, with the time library that makes every glibc program of the agent's container read and wait
  on the run's clock.
- The `rgym` command: `run`, `bash` (a shell in a world, or a graded run you drive by hand), `status`, `stop`,
  `resume`, `pause`, `continue`, `fork`, `watch`, `grade`, `doctor`, `build`, `tasks`, `envs`, `harnesses`, `data`
  and the `debug` group.
- Four built-in harnesses, `codex` (tag `rust-v0.160.0`, compiled from source for glibc), `claude-code` (2.1.319),
  `opencode` (2.0.32) and `hermes` (commit `88a1c1f`, with one patch to its idle polling), and the `command`
  harness for a program of your own, with the agent base image's `program` launcher that marks each firing.
- Five utility environments: `web`, `packages`, `code`, `search` and `usage`.
- The ReLiveGym environments `relivegym/exchanges`, `relivegym/edgar`, `relivegym/reddit` and `relivegym/newswire`,
  and eight tasks with their task cards: the tasks of the
  [ReLiveGym paper](https://arxiv.org/abs/2610.00710).
- The published data of five ReLiveGym tasks, in four public dataset repositories of the Hugging Face organisation
  `SaharaAI-ML`: the CC-NEWS index and the Polymarket store with their tasks' truth (breakout news, forecast
  portfolio, resolution detection), the SEC snapshot (filing tracking) and Binance's candles (broker ops). A run
  fetches published data by default.
- Four data recipes, which build the tasks' data from its public sources on your machine: SEC filings, exchange
  candles, Binance candles and Reddit. When a published copy cannot be fetched, a run offers to build it with its recipe. A run on
  data built this way is marked as a local build.
- The data commands: `rgym data status`, `fetch` (from a Hugging Face dataset repository at a pinned commit, with
  the optional `hf` extra), `build`, `verify`, `pack` and `push` (which writes the manifest, prints the registry
  entry to paste and uploads nothing), and `rgym debug data link`, `unlink` and `gc`.
- The probe tasks `probes/time-smoke`, `probes/time`, `probes/browser` and `probes/codex-time`, which check that a
  harness and a browser work on the run's clock, and the differential probe `rgym debug probe`, which compares a
  `real` run with a `sim` run of the same world.
- One example world, `examples/garden`.
- Two modes: `sim`, documented, and `real`, included but experimental.
- `rgym doctor`, which checks Docker and that it runs on this machine, the platform, memory, disk, the data root,
  file dates past 2126, the keys that are set (by name) and whether the images of this version are on the machine
  or published.
- The image recipes: the core image, the agent base image, the four harness images, and each task's layer,
  environment images and grader. Their base images are pinned by digest, and each image carries the licence texts
  of what it bundles under `/usr/share/licenses/`. rgym builds every image it uses on your machine and pulls none.
  Claude Code is in no published image: `rgym build --harness claude-code` downloads it on your machine.

Run on Ubuntu 24.04 with Docker Engine 29.10, on amd64 and arm64, with a development version just before the
release.

### Not in this release

- Pulling published images: rgym builds every image it uses.
- A command that runs a probe task with a harness and then its check: each probe's card says how it is run.
- The environment hooks `advance`, `next_due`, `on_due` and `finalize`.
- The journal and feed helpers.
- Composite environments.
- The commitment log as the grader's input.
- A model route for environments.
- Long poll and server-sent events; feeds are WebSockets.
- `rgym new` and `rgym env test`.
- Harnesses added by entry point.
- A stress-test example.
- Signing in with a consumer plan of a model provider. Model access is by API key.
- A published copy or a recipe of the news index, of the Polymarket store and of the three truth sets made from
  them, so three of the eight ReLiveGym tasks (breakout news, forecast portfolio, resolution detection) cannot be
  run with this release's data routes.
