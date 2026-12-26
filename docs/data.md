# Data

This page explains where the data of a task comes from, how it gets onto your machine, where it is kept, and under
which terms its sources are. Read the [quick start](quickstart.md) first; the words used here are defined in
[concepts](concepts.md).

Status: `rgym debug data link`, `rgym data verify` and `rgym data status` were run on two Linux machines, amd64 and
arm64, on 2026-12-06, with a development version just before release 0.1.0: `rgym data verify` hashed thirteen
artifacts of the tasks, the 1.2 GB Reddit store among them, in under a minute on each machine. A fetch from Hugging
Face and the recipes' `rgym data build` were not run there. On 2026-12-16 every published artifact was fetched from
Hugging Face with no token, through `rgym data fetch` and the `hf` extra: the 33.7 GB news index on an arm64 Linux
machine in AWS, the eight others on an arm64 Mac. The sizes, request counts and times given for the recipes are
estimates, counted from page sizes and row counts, except the one measurement the [Tasks](tasks.md#data) page names.

## What a data artifact is

A task's [environments](concepts.md#environment) answer from recorded data, and its
[grader](concepts.md#grader) scores against data the agent never sees. Both come as data artifacts.

- A **data artifact** is a read-only folder of files, named by its digest. The digest is computed over the list of
  its files, so two folders with the same digest hold the same bytes.
- Its **manifest** lists every file with its size and SHA-256 hash, and gives the digest. The manifest is a file
  named `<artifact>.rgym-artifact.json`, committed in the repository beside the environment that mounts the
  artifact (in the environment's `artifacts/` folder) or beside the grader's `grader.yaml`.
- The **registry**, `datasets/registry.yaml`, gives each artifact name its digest, its size in bytes and files, its
  audience (`agent` or `grader`), its status, its licence, its sources and how to get it.

An artifact of the audience `agent` is mounted read-only into the environment that declares it, at the `mount` its
data entry names (always under `/data`). The environment answers from it with what was visible at the time of each
request. An artifact of the audience `grader` is **truth data**: it is mounted only into the grader, which runs
after the run in a container with no network. Truth data never enters the agent's container or an environment.

A grader declares its truth data in `grader/grader.yaml`. This is the file of `relivegym/price-check`:

```yaml
schema: rgym/grader/v1
data:
  - name: closes                          # mounted read-only at /artifacts/truth/closes, in the grader only
    artifact: relivegym-crypto-truth-v2
```

An environment declares its data in the `data` list of its `env.yaml`; the keys are in the
[env.yaml reference](reference/env-yaml.md#data-entries).

## Two routes

There are two ways to get an artifact onto your machine.

| route | command | what happens |
|---|---|---|
| fetch | `rgym data fetch NAME` | rgym downloads a published copy, checks every file's hash against the committed manifest, and places the folder in your data folder |
| build | `rgym data build NAME` | rgym runs a recipe kept in the repository. The recipe builds the artifact from its public source, on your machine |

Both routes exist because some sources do not allow a copy of their data to be published: for those, the only way to
the data is to build it yourself from the source. A recipe is also how a later window of a task can be made once its
environment declares the longer time range; this release ships no such window.

**A run fetches a published copy by default, and builds what has none.** An artifact that has both a published copy
and a recipe is fetched. When its published copy cannot be fetched (Hugging Face cannot be reached, refuses access,
or lacks the files), the run prints why, lists again what it will now build from the sources on your machine (the
artifact and every artifact of the same recipe, so that a grader's truth comes from the same rows as the data), and
asks a second time: `build them from their sources now?`. `--yes` answers both questions. A build in place of a
published copy is a local build: it changes what a score means (next section). When no client on your machine reads
the published copy (the `hf` extra is not installed), the artifact is listed as built from the start, and its row
says why. An artifact with no recipe has fetching as its only route: the news index, the Polymarket store and the
three truth sets made from them. When a recipe runs anyway, every artifact it makes is taken from that run. That is
how the quick start gets the exchanges' incident traces without a download: the candle recipe makes them in the same
run.

## Local builds

A **local build** is what a recipe made on your machine when its bytes are not those of the registered artifact.
Sources change over time (an exchange serves its history again, a post is deleted), so the bytes you build will often
differ from ours. A local build is an artifact of its own, with its own digest, kept in your data folder beside the
registered copies.

- **A run uses a local build only when no registered copy is on your machine.**
- **The run says so.** The run prints one line for each entry on a local build, and its closing line, like
  `rgym status`, adds that the score is not a benchmark score:

  ```text
  rgym: exchanges.candles is a local build (digest <12 hex>, built <date>): scores on local builds are not the benchmark's
  rgym: window end · graded: score <score> · openai $<spend> · <wall time> · local build of the data: not a benchmark score
  ```

  The run's record keeps the build. Each row of `scores.jsonl` carries `"data": "local build"`, and the line
  `rgym grade` prints with the score ends with the same words as the closing line.
- **What a run's build covers.** A build started by a run covers the environment's time range from its first day up
  to the run's end, rounded up to the next UTC midnight, so every day the agent can ask about is there. For the price
  check's `quickstart` that is two days, because the exchanges' data starts where the window starts. For the two
  Reddit tasks, whose environment starts on 2026-03-01, a `quickstart` run that ends on 2026-04-03 builds 33 days. A
  shell, `rgym bash --world`, builds up to its `--end`, else the whole time range.
- **A later run with a later end builds again,** and the earlier build stays. A local build is never removed
  automatically: an ended run may be graded again or forked, and each needs the bytes it was made on.
  `rgym debug data gc` lists the local builds that no run directory names, and removes them only with `--yes`.
- **Truth comes from the same build.** One recipe run builds an environment's data and the truth sets derived from it,
  so a run on a local build is graded with that build's truth, and a run on registered data with the registered
  truth. A truth set is never fetched for a run on local data, and never built for a run on registered data.
- **Later commands keep the run's build.** `rgym grade`, `rgym fork` and `rgym continue --end` use the build the run
  recorded, never a newer one. A fork or a later end that lies outside that build's window is refused, because another
  build has other bytes than the ones the run has seen:

  ```text
  rgym: run demo-run uses a local build of exchanges.candles that covers 2026-03-01 → 2026-03-03; an end of 2026-03-05T00:00:00Z lies outside it. Another build has other bytes than the ones demo-run has seen: start a new run for the longer window
  ```

  If the build was removed from your machine, the run can no longer be graded or continued on it, and the command says
  so.

## The recipes in this release

This release has four recipes. The news index, the Polymarket store and the three truth sets made from them
(forecast portfolio, resolution detection and breakout news) have no recipe in this release.

| recipe | builds | builds a part of the time range |
|---|---|---|
| SEC filings | the EDGAR snapshot and the filing-tracking truth | no: a snapshot of the SEC's data on the day you build |
| exchange candles | the three exchanges' candles of price-check; the incident traces, from rgym's own generator with no network; the price-check truth | yes |
| Binance candles | the Binance candles of broker-ops and the broker-ops truth, when the build's window reaches the broker's two weeks, 2026-04-01 to 2026-04-15 (a build for a run that ends inside them goes on to 2026-04-15). It asks Binance alone. Built over the whole time range on 2026-12-16, both came out as the registered artifacts, byte for byte | yes |
| Reddit | the Reddit store, and the popularity-prediction and daily-digest truths | yes |

The recipes are the scripts under `worlds/relivegym/<environment>/build/` that the registry entries name; the
Binance candles' is `worlds/relivegym/exchanges/build/binance.py`, which runs the code of the exchange candles'.

### What each recipe calls

| recipe | hosts it calls | requests | downloads and time (estimated) | needs |
|---|---|---|---|---|
| SEC filings | `www.sec.gov`, `data.sec.gov` | 71, at most 10 a second | 179 MB; about two minutes | `SEC_USER_AGENT` |
| exchange candles | `data-api.binance.vision`, `www.okx.com`, `api.kucoin.com` | 8 for two days; about 450 for the whole time range | 0.5 MB and about a minute for two days; 32 MB and a few minutes for the whole time range | nothing |
| Binance candles | `data-api.binance.vision` | 10 for the broker's two weeks; 90 for the whole time range | 1.4 MB and seconds for two weeks; 15 MB and under a minute for the whole time range | nothing |
| Reddit | `arctic-shift.photon-reddit.com` | one per post and about 2,300 listing pages: at least about 232,000 for the whole time range | 1.19 GB for the whole time range; about 5 minutes for each day of a window at five requests a second, about 13 hours for the whole time range | nothing |

- **The candles are built from all three exchanges or not at all.** If one exchange refuses your machine, nothing is
  built and the run is not started:

  ```text
  rgym: www.okx.com refused this machine (HTTP 451, restricted location)
  rgym: the data cannot be built from here: the price check needs candles of all three exchanges, the broker task Binance's; the Data page of the rgym documentation (docs/data.md in the repository) lists the hosts the recipe calls
  rgym: nothing was built; the run was not started
  ```

- **The SEC asks every client for a name and a contact address.** Set `SEC_USER_AGENT` in your shell or in `.env`,
  as `"<your name> <your address>"`, before you build the SEC data. It is checked only when the SEC data is about to
  be built; a fetch of the published copy does not need it. Without it the build is refused:

  ```text
  rgym: the SEC asks every client for a name and a contact address: set SEC_USER_AGENT="<your name> <your address>" and run again
  ```

- **What a recipe sends.** Its requests carry `User-Agent: rgym-recipe/<rgym version>` and no other identifying
  header; the SEC recipe sends your `SEC_USER_AGENT`.
- **A recipe resumes.** It keeps a work folder under the data folder between runs, so a build that was stopped goes on
  where it stopped. `rgym data build NAME --clean` empties the work folder first.

## Statuses

Each registry entry has a status, which says which route applies.

| status | what it means for you | where the bytes are |
|---|---|---|
| `public` | anyone may fetch it | a public dataset repository on Hugging Face |
| `gated` | you accept the terms on the dataset repository's page, then fetch it with a Hugging Face token | a gated dataset repository on Hugging Face |
| `build-only` | nothing is hosted; you build it from its source with its recipe | your machine |
| no route | there is no published copy and no recipe | wherever you put it yourself |

Two kinds of entry have no route:

- **An artifact that cannot be had in this release.** rgym's own registry has none in 0.1.1; the registry of a
  content package may. The entry carries one sentence that says so, and a run that needs it and does not find it on
  your machine is refused with that sentence, whatever `--yes` says:

  ```text
  not available: <the entry's availability sentence>
  ```

- **Test data**: a made-up folder that a test registers.

For both, `rgym data fetch` and `rgym data build` refuse, and name the two ways to put a folder in place yourself:
`rgym debug data link NAME DIR`, or a host variable ([Where data lives](#where-data-lives)).

## A registry entry

A registry is a file named `datasets/registry.yaml`, a list of entries. rgym reads four of them, in this order: the
one in the current folder; the one beside the content being loaded (the first `datasets/registry.yaml` found walking
up from the folder of the `env.yaml` or `grader.yaml`, which is how a clone runs with no install); the one of each
installed [content package](reference/names.md#content-packages); and rgym's own. The same name in two files must
have the same digest: the first file gives the whole entry, so a project may repeat an entry to add a remote of its
own, and the two must agree on `audience` and `layout`. This is the entry of the exchanges' candles in rgym's own
registry, with the licence's text and two of its three sources left out:

```yaml
- name: relivegym-exchanges-candles-2026h1-v2
  digest: 8dc6798c8dae59d1f42f15f0cb33e39cf44890f536b2c587dea2b09bc49e9dc0
  bytes: 32444554
  files: 13
  audience: agent
  status: build-only
  licence: "Not redistributed by rgym. …"
  sources:
    - {name: Binance, url: "https://data-api.binance.vision/api/v3/klines", what: "5-minute BTCUSDT and ETHUSDT spot candles"}
  build:
    recipe: worlds/relivegym/exchanges/build/recipe.py
    source: "the public market-data endpoints of Binance, OKX and KuCoin"
    time: "about a minute for two days; a few minutes for the whole span"
    size: "0.5 MB for two days (8 requests); 32 MB for the whole span (about 450 requests)"
    window: true
  note: "5-minute BTC and ETH spot candles of Binance, OKX and KuCoin, 2026-03-01 to 2026-07-31 …"
```

| key | type | meaning |
|---|---|---|
| `name` | text, `^[a-z0-9]+(-[a-z0-9]+)+$` | `<family>-<content>-<version>`. Required |
| `digest` | 64 hex characters | the digest of the committed manifest. Required |
| `bytes`, `files` | whole numbers | the manifest's sums. Required |
| `audience` | `agent` or `grader` | who may mount it: an environment, or a grader as truth data. Required |
| `status` | `public`, `gated`, `build-only`, or absent | the route ([Statuses](#statuses)) |
| `licence` | text | the terms the bytes carry; for a `build-only` entry, the source's terms that the person who builds accepts. Required |
| `sources` | list of `{name, …}` | where the rows come from; the other keys (`url`, `what`, `days`) are free text |
| `remotes` | list of URLs | where a published copy is fetched from, in order: `hf://datasets/<org>/<repo>@<commit>/<folder>`, with a commit of 40 hex characters and never a branch, or `file:///absolute/path`. An `https://` remote, or one of another scheme, loads and is refused when a fetch opens it |
| `build` | `{recipe, source, time, size, window, needs, checked}` | the recipe: `recipe` is the script's path from the folder that holds `datasets/`; `source` completes "built from …"; `time` and `size` say how long it takes and what it downloads; `window: true` when it can build a part of the time range; `needs` lists the variables it refuses to start without, such as `SEC_USER_AGENT`; `checked` is the maintainers' last successful run |
| `layout` | `{base, day_files}` | only for an artifact a run may hold in part (below) |
| `availability` | text | one sentence: what of the artifact can be had now. It is printed on a `not available` line, by `rgym data status`, and under the line of an entry that is fetched in the list before a run |
| `note` | text | what the artifact holds |
| `retired` | a date, `YYYY-MM-DD` | the entry stays as history, and every check refuses it |

What each status requires: `public` needs a remote, a licence that is a real statement and a source; `gated` the
same, and an `availability` that names the page where the terms are accepted; `build-only` needs a `build` and no
remote; an entry with no status has neither. Any other key is an error. Entries that name the same `recipe` are
built together, by one run of it: that is how a truth set comes from the same local build as the data it describes.

**`layout`.** An artifact whose files are kept by stream and by day can be given to a run in part. Its layout says
which file is which:

```yaml
layout:
  base: ["meta.json", "api/*"]                                    # the files every run is given
  day_files: ["<stream>/<YYYYMMDD>.jsonl.zst", "<stream>/<YYYYMMDD>.idx.json"]
```

- `base` holds patterns over the manifest's paths, matched as Python's `fnmatch.fnmatchcase` does, so `*` also
  matches `/`.
- `day_files` holds templates, each with exactly one `<stream>` (one path part) and exactly one day, `<YYYYMMDD>`
  or `<YYYY-MM-DD>`. A path that matches is the file of that stream for that day.
- Every path of the manifest is a base file or a day file, never both and never neither; an entry whose manifest
  breaks the rule is refused, with the paths named.
- Which days of which streams a run needs is not in the registry: the environment's
  [`fetch` block](reference/env-yaml.md#fetch) says it. An artifact with no layout is given whole.

No artifact of this release has a layout.

## Where data lives

**The data folder.** Fetched and built artifacts are kept in the folder named by `RGYM_DATA_ROOT`, by default
`~/.cache/rgym/data`. Each artifact is a folder named after the artifact and the first 12 hex characters of its
digest; a local build is named after its own digest and has its manifest and a record of the build beside it:

```text
~/.cache/rgym/data/
  relivegym-exchanges-traces-v1-<first 12 hex of the digest>/                  a registered copy
  relivegym-exchanges-candles-2026h1-v2-<first 12 hex of its own digest>/      a local build
  relivegym-exchanges-candles-2026h1-v2-<first 12 hex of its own digest>.rgym-artifact.json
  relivegym-exchanges-candles-2026h1-v2-<first 12 hex of its own digest>.rgym-build.json
```

You can set `RGYM_DATA_ROOT` in your shell or in a `.env` file in the folder you run `rgym` from. To move the data
to another disk, move the whole data folder and point the variable at its new place:

```console
$ export RGYM_DATA_ROOT=/srv/rgym-data
```

**A copy you already have.** Two ways bind a folder of your own to one data entry. In both, rgym checks the folder
against the committed manifest before a run uses it, and refuses a folder whose files differ.

- A host variable, read when a run is created. For an environment's entry it is `RGYM_DATA_<ENV>_<NAME>`, for a
  grader's entry `RGYM_DATA_GRADER_<NAME>`: the environment's name and the entry's name in upper case, with `-`
  written as `_`. For `relivegym/price-check`, whose `exchanges` environment has the entry `candles` and whose
  grader has the entry `closes`:

  ```console
  $ export RGYM_DATA_EXCHANGES_CANDLES=~/data/candles
  $ export RGYM_DATA_GRADER_CLOSES=~/data/closes
  ```

- A link in the data folder, which every later run finds without a variable. `rgym debug data link NAME DIR`
  checks `DIR` against the registered manifest of `NAME`, then links it into the data folder. rgym never writes into
  a linked folder, and never stamps it as verified, since the folder is not rgym's to keep unchanged.
  `rgym debug data unlink NAME` removes the link and leaves the folder:

  ```console
  $ rgym debug data link relivegym-exchanges-candles-2026h1-v2 ~/data/candles
  ```

**Inside a container.** An environment finds the mount of each of its data entries in the variable
`RGYM_DATA_<NAME>`, for example `RGYM_DATA_CANDLES=/data/candles`. The grader sees its truth data at the entry's
`mount`, by default `/artifacts/truth/<name>`.

**The days a run is given.** For an entry that is fetched by day, the environment also gets
`RGYM_DATA_<NAME>_DAYS`: a JSON object with the first and last day of each part the run has, both included, such as
`{"core":{"first":"2026-04-26","last":"2026-05-04"}}`. The folder at the mount is the artifact's folder in your data
folder, and it may hold more days than these, because another run fetched them. An environment answers from the
days in the variable and from no other, and never works its days out from what the folder holds: that is what keeps
a run the same on every machine. `rgym.env.runtime.data_days(name)` reads the variable; it gives `None` when the run
has the whole artifact. `rgym.env.runtime.data_has_day(name, part, day)` says whether the run was given one day of a
part: an environment asks it before it opens or lists a day's file, so that a day another run fetched is never
served. A run's record keeps the same days, with the streams of each part and a digest of exactly the files they
name, and `rgym resume` checks the folder against that record, not against the registry or the environment's
`fetch` block as they are now. A recorded folder that has since been replaced by a link is refused, at a resume and
at a grade: a linked folder is not rgym's to keep unchanged.

**What `verified` covers.** A run's record says `verified: true` when the folder's stamp counted as the run was
made: every file in it had been hashed, when it was fetched or by `rgym data verify`. The checks that a run, a
resume and a grade make themselves compare file names and sizes and hash nothing, and the stamp keeps the number of
files and their bytes. So a file that is edited in place and keeps its size is found by neither; `rgym data verify`
hashes the folder again. When other files than the run's own were put into a recorded folder or taken out of it
outside a fetch, a resume and a grade go on and say that the record's `verified` is no longer known to hold.

**What the grader is given.** A grader's truth entry may name an environment's data entry instead of an artifact
(`env` and `data` in `grader.yaml`), so that it scores against exactly the data the environment served.
`rgym grade` takes that entry from the run's record and finds nothing anew: the folder the run was given, checked against the manifest the
run was checked against, for the files of the days the run was given. A host variable set or unset since the run was
made, a changed registry, or a newer local build change nothing; a file of those days that is gone refuses the grade
and names the file. `grade.json`, which the grader reads, gives the days under `truth.<name>.days`, the same object
the environment got in `RGYM_DATA_<NAME>_DAYS` (`null` when the run had the whole artifact), so the grader reads
exactly the days the environment served. Each truth entry in `grade.json` also has `origin` (`registered` or
`local build`), and `data_local_build` says whether the run used a local build.

**Data for tests.** A data entry may name a `manifest` and no `artifact`. Such data is in no registry: it cannot be
fetched, and its folder is found only through the host variable. This is the form for test data and for an
environment under development. `rgym data pack DIR --out MANIFEST` writes the manifest for a folder.

**Published copies** are kept in dataset repositories of the Hugging Face organisation
`https://huggingface.co/SaharaAI-ML`, and rgym fetches each at a pinned commit, never at a branch. Published, all
public:

| repository | artifacts |
|---|---|
| `SaharaAI-ML/rgym-news-ccnews` | `relivegym-newswire-ccnews-v3` |
| `SaharaAI-ML/rgym-polymarket` | `relivegym-polymarket-2026h1-v3`, `relivegym-bnpm-truth-v2`, `relivegym-forecast-truth-v3`, `relivegym-resolution-truth-v2` |
| `SaharaAI-ML/rgym-sec-edgar` | `relivegym-edgar-snapshot-20260916-v1`, `relivegym-edgar-truth-v1` |
| `SaharaAI-ML/rgym-binance-candles` | `relivegym-exchanges-binance-2026h1-v1`, `relivegym-broker-truth-v3` |

Each repository holds one folder per artifact, named as the artifact, and `manifests/` with their manifests. The
folder holds the files at the paths the manifest gives them.

**Bundles.** An artifact of many small files can be published as bundles instead: plain `.tar` files that each hold a
part of its files, for example one month. The folder then has a `bundles.json`, which says which file is in which
bundle:

```json
{"schema": "rgym/bundles/v1",
 "bundles": {"bundles/2026-05.tar": {"bytes": 104857600, "sha256": "<64 hex characters>",
                                     "files": ["book/2026-05-01.parquet", "book/2026-05-02.parquet"]}}}
```

- Every path is relative to the folder. A file's name inside the `.tar` is its path in the manifest. A file that is
  in no bundle lies in the folder as before.
- rgym downloads the bundles that hold the files a run needs, one after another. It unpacks those files, deletes the
  bundle, and checks each file's hash against the manifest as for any other file. On your machine the artifact is the
  same folder of files either way.
- A bundle can hold files the run does not need, so the download can be larger than what is kept. The sizes shown
  before you are asked count the files that are kept. The line that starts the fetch gives both sizes:
  `in 3 bundles: 4.4 GB to download`.
- The free space must also hold the largest bundle, beside the files. rgym checks this once it has asked the
  repository, before it downloads the data.
- A bundle that cannot be read, or lacks a file `bundles.json` says it holds, is downloaded once more. If it is still
  no good, the fetch stops and says that the published bundle is faulty.
- Only a Hugging Face remote is read this way: a `file://` remote holds every file at its manifest path.

No artifact of this release is published in bundles.

- **Fetching from Hugging Face needs the `huggingface_hub` package,** version 1.2 or later. It is optional: the quick
  start makes no Hugging Face call. Install rgym with its `hf` extra to have it from the start:

  ```console
  $ pip install "rgym[hf] @ git+https://github.com/SaharaLabsAI/ReLiveGym"
  ```

  Without it, a run builds from its recipe what it would have fetched, and its row says so; an artifact with no
  recipe refuses the run before the question. Either way the row gives the line that adds the package to any install
  of rgym, from git, editable or from a wheel, without installing rgym again:

  ```console
  $ pip install "huggingface_hub>=1.2"
  ```

- **A token is sent only when `HF_TOKEN` is set,** in your shell or in `.env`, and only to Hugging Face. A gated
  repository needs it; public data does not. A login stored by other Hugging Face tools is not used, so a fetch of
  public data is anonymous. The token is never printed or written into a run's record.
  - `RGYM_UPSTREAM_HF_TOKEN`, when it is set, is used in its place, as
    [a key of rgym's own](reference/providers.md#keys) is for every key variable. A message about a refused token
    names the variable that was used.
  - The Hugging Face client sends the token to the host it talks to. That is `huggingface.co` unless the client's
    own variable `HF_ENDPOINT` names another host; then the token goes there.
- **When Hugging Face cannot be reached,** or answers with a server error, its client tries the first request five
  more times by itself, which takes 20 seconds or more, and prints a line of its own for each try. After that rgym
  reports the failure (`cannot reach huggingface.co`, or the error the host answered with) and takes the artifact's
  next remote, when it has one.
- **A fetch resumes.** Files arrive in a staging folder inside the data folder, are hashed there, and only then move
  into the artifact's folder. A fetch that was stopped, by Ctrl-C or a lost network, keeps what it has, and the same
  command goes on from there.

## What a first run asks

Before a run starts, `rgym run` and `rgym bash` list everything the run needs that is not on your machine, in one
list: the environments' data, for a graded run the grader's truth data, and the images that must be built. Then they
ask once.

Illustrative output:

```console
$ rgym run relivegym/price-check --harness codex --model gpt-5.6-luna --name demo-run
rgym: this run needs things that are not on this machine:
  data    exchanges.candles    2026-03-01 → 2026-03-03    no published copy; built from the public market-data endpoints of Binance, OKX and KuCoin (about a minute for two days; a few minutes for the whole span; 0.5 MB for two days (8 requests); 32 MB for the whole span (about 450 requests))
  data    exchanges.traces     whole    built with exchanges.candles
  truth   closes               built with exchanges.candles
  image   rgym-agent-relivegym.price-check-codex    the task's layer    built here (a few minutes)
  image   rgym-grader-relivegym.price-check         the grader          built here
rgym: nothing to download from a data remote; 1 recipe to run, 2 images to build
rgym: build them now? [Y/n]
```

Each line names a data entry as `<environment>.<entry>`, or a truth entry by its name, then what of it is missing and
how it will be had: the days, the file count and the bytes `from Hugging Face`; `no published copy; built from …` for
an entry with a recipe; `built with <entry>` for an artifact the same recipe run makes; `fetched when the run is
graded` for truth data with a published copy; or `not available:` and the reason. An entry that is fetched and whose
registry entry says what of it is published (its `availability` sentence) has that sentence on a line below its
own, so you read it before you answer. Sizes come from the committed manifests, so the list needs no network.

- **Checks that need no data come first:** a key that is not set, a provider with no budget, a missing harness image,
  a window outside an environment's time range. A run that would be refused for one of these never asks.
- Enter or `y` goes on: rgym first asks each data repository whether it holds the files, before a byte moves; then it
  runs the recipes, fetches, and builds the images. `n` prints `rgym: nothing was fetched or built; the run was not
  started` and exits with code 1.
- When a published copy cannot be fetched and a recipe builds it, the list is printed once more with what is now
  built (`its published copy could not be fetched; built from …`), and a second question follows: `build them from
  their sources now?`. `n` prints `rgym: nothing more was fetched or built; the run was not started`.
- `--yes` skips the question. When the input is not a terminal and `--yes` is not given, there is no question:
  rgym prints `rgym: the run needs data or images (listed above); run again with --yes: rgym run … --yes`, with
  the command you typed, and exits with code 2.
- A line that says `not available` refuses the run whatever `--yes` says. Too little free space refuses it too.
- **Truth data is listed before a graded run**, not at its end, so that a run of hours does not fail at its last
  step. Truth with a published copy is fetched only when the run is graded; its repository is asked at the start
  whether it holds the files. Truth that a recipe builds is built before the run, with the data it is derived from. A
  run with `--no-grade`, and `rgym bash --world`, list no truth data.
- `rgym fork` shows the same list, for the window of the new run. `rgym grade` lists the truth data that grades the
  run and is not on your machine, and asks the same question before it fetches it; `rgym grade --yes` answers it.
  When the list you agreed to before the run, by an answer or with `--yes`, held truth that is fetched at the
  grade, the run's record says so, and the grade that `rgym run` makes at the window's end fetches that truth
  without asking again. A run whose list held no such truth, a run with `--no-grade` among them, has agreed to no
  fetch of it, and `rgym grade` by hand always asks. When the fetch at the window's end fails, for example with no
  network at the end of a long run, the run is not graded, its record is complete, and `rgym grade RUN` grades it
  later. Truth that a recipe gives is never built at the grade: a run on a local build is graded with the truth
  that build made before the run, and a truth built later would describe other rows. Every other command
  that needs data refuses missing data with the command that fetches it: `rgym data fetch --task T [--variant V]
  [--config NAME]` fetches what one run of the task is given, and `rgym data fetch NAME` one artifact. For data
  that only a recipe gives, the refusal names `rgym data build NAME --window START END` with the window a run
  would build.
- `rgym run` never builds a harness image; the [command-line reference](reference/cli.md#the-prompt-before-a-run)
  has what it does instead.

To see whether an artifact is on your machine, and in which state, give `rgym data status` its name. Given a task, it
lists the data one run of that task is given, entry by entry, with what is not on your machine yet and the command
that puts it in place. With no name it lists every artifact that the environments, tasks and graders rgym finds
declare: those of the current folder, of installed content packages and of rgym itself.

```console
$ rgym data status relivegym-edgar-snapshot-20260916-v1
$ rgym data status relivegym/filing-tracking
```

## Commands

| command | what it does | exit codes |
|---|---|---|
| `rgym data status [TASK \| NAME] [--variant V] [--config NAME] [--json]` | with `NAME`, one row for that registered artifact; with `TASK`, the data of one run of that task (below); with no argument, one row per artifact that the environments, tasks and graders rgym finds declare (the current folder's `envs/`, `worlds/`, `tasks/` and `examples/`, then the environments and tasks of installed content packages, then rgym's own), with the other entries that declare the same artifact listed under it and the file each comes from, a content package's file with ` of <distribution>` after it and one of rgym's own content with ` of rgym`; an entry that names no artifact, or whose override variable is set, has a row of its own, and a content file that does not load is a row of state `manifest error` with what is wrong. An installed content package that is not loaded has no row: one line on standard error says why, and that the data its content declares is not shown. A row gives the artifact, its status, its state on this machine, and the bytes present of the total. Under it: where the folder is; for an artifact fetched by day, the days present, streams with the same days on one line and days with a gap as several ranges; for a local build, its build id, the day it was built and its window; for an artifact that is not here, the commands that put it in place. The states: `verified` (every file is there, and its stamp says every file was hashed), `present`, `partly present` (a part of the artifact and nothing else: the base files and some days of an artifact fetched by day, or what a fetch that was stopped has brought so far, with the number of files still missing; `partly present, verified` with a stamp), `local build`, `missing`, `mismatch` (the folder holds a file that is not the artifact's, or a file of another size), `manifest error`, `not available` (no route). A linked folder is never `verified`. `--json` prints the rows as JSON. **With a task** (its name, or a path that starts with `./`, `../` or `/`; the argument is tried as an artifact's name first): one row for each data entry a run of the task is given, then one for each truth artifact of its grader. The run is the one `rgym run TASK [--variant V] [--config NAME]` would make: `--config` names one of the task's shipped configs, which may leave an optional entry out or switch a part on, and is by default the task's `defaults.run_config`; with no config, the run is given every entry the task declares. Under a row, for an entry that is fetched by day, the days present of each part, a part the run is not given marked `off by default`; then one line with what the run is given of the entry (the whole artifact, or the days of each part), how much of that is not on your machine, and the command that puts it in place. An entry the config leaves out is named in a last line. With `--json` each row also has `entry`, `truth`, `optional`, `given` (`whole`, `parts`, `files`, `bytes`), `missing` (`files`, `bytes`), `problem` (why the run cannot be given the entry, such as a window of which the artifact holds no day) and `route`: `here`, `fetch`, `build`, `built with` (a recipe that the run starts for another entry builds it too), `local build`, `own folder`, `not available` or `broken` | 0; 1 when a row is `mismatch` or `manifest error`; 2 for a name that is neither an artifact's nor a task's, a task that does not load, a variant or a config the task does not have, a window that lies outside an environment's span (refused in the words of `rgym run`), `--variant` or `--config` without a task |
| `rgym data fetch NAME [--days FIRST LAST] [--manifest FILE] [--yes] [--jobs N]` | downloads the published copy of an artifact from the first of its remotes that holds the files, and checks every file's hash before it enters the data folder (`--manifest FILE` names the manifest to check against). `--days` (both days included) takes the files every use needs and those days of every stream, for an artifact that can be fetched by day (none of this release's). Prints the size, asks unless `--yes`, fetches 8 files at a time unless `--jobs` ([bundles](#where-data-lives) come one after another), and prints the artifact's folder. A fetch that was stopped resumes. rgym never writes into a linked folder, so a fetch that would add files to one is refused, with the days it lacks | 0 fetched or already there; 1 no published copy, no manifest found for the artifact, a file not at the remote, access refused, a wrong hash, no network, a linked folder that lacks files, two file names that some file systems hold as one; 2 an unknown name, `--days` for an artifact that is not fetched by day or a range in which it holds no day, a bad date, a `--manifest` file that cannot be read or is not the registry's, `--jobs` below 1, input not a terminal and no `--yes` |
| `rgym data fetch --task TASK [--variant V] [--config NAME] [--truth] [--yes] [--jobs N]` | fetches what one run of the task is given, entry by entry: each data artifact of its environments that has a published copy, whole, or the files every use needs and the days the run's window needs for an artifact that is fetched by day. The run is chosen as for `rgym data status TASK`; `--truth` adds the grader's truth data. It prints one line per entry (what the run is given of it, and whether that is here, is fetched, or cannot be fetched), then the size, asks unless `--yes`, and prints each artifact's folder. Nothing is built: an entry that only a recipe gives is named with `rgym data build NAME`. An entry whose folder is one of your own (its override variable, or a linked folder) is never written into | 0 everything the run is given is on your machine (a local build counts); 1 an entry is still not here and a fetch does not bring it, or a fetch failed; 2 a task that is not found or does not load, a variant or a config the task does not have, a window that lies outside an environment's span or of which an artifact holds no day, `--jobs` below 1, `--task` together with `NAME`, `--days` or `--manifest`, input not a terminal and no `--yes` |
| `rgym data build NAME [--window START END] [--clean] [--yes]` | runs the artifact's recipe on your machine, with every artifact that recipe makes. `--window` builds a part of the time range, for a recipe that can; without it, the whole range. `--clean` empties the recipe's work folder first. Asks unless `--yes`. The result is a local build, unless its bytes are the registered artifact's | 0 built; 1 failed or skipped; 2 a wrong name or flag, input not a terminal and no `--yes` |
| `rgym data verify NAME`, or `rgym data verify DIR MANIFEST` | hashes every file that is there: of the registered artifact's folder in the data folder, or of the folder `DIR` against a manifest file. A whole artifact must have every file; an artifact fetched by day, its base files (absent days are accepted). Prints `ok: <files> files, <size> hashed` and, for an artifact fetched by day, the days present, and stamps the folder. A file with other bytes, of another size or outside the manifest is listed and removes the stamp. Files that are only absent are listed too, with exit code 1, and the folder is stamped over the files that are there, so a fetch that was stopped keeps what it hashed. A linked folder is hashed and never stamped | 0; 1 problems (listed), or not on this machine; 2 an unknown name |
| `rgym data pack DIR --out MANIFEST [--note TEXT]` | writes the manifest of the folder `DIR`: every file's size and hash, and the digest | 0; 1 |
| `rgym data push DIR --name NAME --out MANIFEST [--manifest PATH] [--note TEXT]` | for maintainers: writes the manifest of the folder `DIR` to `--out`, refuses a `NAME` that a registry holds with other bytes, and prints the registry entry to paste into `datasets/registry.yaml`. `--manifest PATH` reuses a manifest from `rgym data pack` instead of hashing `DIR` again. Nothing is uploaded in this release: the files reach another machine by your own means, where `rgym debug data link` puts them in place | 0; 1 a name held with other bytes, a folder that does not match `--manifest`; 2 a `NAME` that is not of the form `<family>-<content>-<version>` |

Under `rgym debug`:

| command | what it does |
|---|---|
| `rgym debug data link NAME DIR [--manifest FILE]` | checks `DIR` against the registered manifest of `NAME` and links it into the data folder; for an artifact fetched by day, `DIR` needs the base files, and absent days are accepted. rgym never writes into a linked folder or stamps it, so a run records it as not verified |
| `rgym debug data unlink NAME` | removes the link and leaves the folder; a folder rgym fetched or built is refused |
| `rgym debug data gc --dry-run \| --yes` | lists, and with `--yes` deletes, the `<name>-<digest12>` folders and links of the data folder that no environment, task or grader rgym finds declares (those of the current folder, of installed content packages and of rgym itself) and no unfinished run under the runs folder recorded. A local build is kept while any run directory there names it, ended runs included; one that is deleted goes with its manifest and build record. A link is removed and its folder stays. It lists nothing when a content file does not load, the manifest of a declared entry cannot be read or an installed content package is not loaded, since it cannot then tell what to keep. Run it from the folder you run tasks from: content it does not see there is not kept |

Exit codes follow the [conventions](reference/cli.md#conventions) of every command; Ctrl-C during a fetch or a build
prints `rgym: stopped; run the same command again to resume` and exits 130.

## Sources and licences

The table lists the data artifacts of the ReLiveGym tasks: six that environments mount and eight truth sets. Task
names are shortened to their last part: price-check is `relivegym/price-check`.

| artifact | used by | size | source | status |
|---|---|---|---|---|
| `relivegym-exchanges-candles-2026h1-v2` | `relivegym/exchanges` of price-check | 32 MB, 13 files | 5-minute BTC and ETH spot candles from the public market-data endpoints of Binance, OKX and KuCoin, 2026-03-01 to 2026-07-31 | `build-only` |
| `relivegym-exchanges-binance-2026h1-v1` | `broker` of broker-ops | 15 MB, 5 files | the Binance rows of the candles above, byte for byte | `public` |
| `relivegym-exchanges-traces-v1` | `relivegym/exchanges` of price-check | 17.7 MB, 72 files | the exchanges' incident traces and rate-limit rules, made by rgym's own generator | `build-only` (built in seconds with the candles) |
| `relivegym-crypto-truth-v2` | grader of price-check | 6.4 MB for the whole time range | the close of every candle per symbol and exchange, from the same candles | `build-only` |
| `relivegym-broker-truth-v3` | grader of broker-ops | 35 KB | derived from the Binance candles and the broker's account | `public` |
| `relivegym-edgar-snapshot-20260916-v1` | `relivegym/edgar` of filing-tracking | 179 MB, 73 files | SEC EDGAR (`data.sec.gov`), fetched on 2026-09-16: filing indexes and XBRL facts of 35 companies | `public` |
| `relivegym-edgar-truth-v1` | grader of filing-tracking | 27 KB | derived from the SEC data above | `public` |
| `relivegym-reddit-ai-cascades-2026h1-v2` | `relivegym/reddit` of popularity-prediction and daily-digest | 1.19 GB, 1 file | posts and comments of ten AI subreddits, 2026-03-01 to 2026-07-31, from a community archive of Reddit (Arctic Shift); it holds usernames and text | `build-only` |
| `relivegym-reddit-popularity-truth-v2` | grader of popularity-prediction | 5.7 MB | counted from the Reddit store | `build-only` |
| `relivegym-reddit-digest-truth-v2` | grader of daily-digest | 224 KB | counted from the Reddit store | `build-only` |
| `relivegym-polymarket-2026h1-v3` | `markets` of breakout-news; `forecasts` of forecast-portfolio; `questions` of resolution-detection | 74 MB, 2 files | 1,126 markets from Polymarket's public API, with minute prices for 350 of them | `public`, no recipe |
| `relivegym-forecast-truth-v3` | grader of forecast-portfolio | 350 KB | derived from the Polymarket data | `public`, no recipe |
| `relivegym-resolution-truth-v2` | grader of resolution-detection | 86 KB | whether, when and how each roster question resolved | `public`, no recipe |
| `relivegym-bnpm-truth-v2` | grader of breakout-news | 175 KB | labels over Polymarket prices and CC-NEWS articles | `public`, no recipe |
| `relivegym-newswire-ccnews-v3` | `relivegym/newswire` of breakout-news, forecast-portfolio and resolution-detection | 33.7 GB, 34 files | a full-text index of 8.49 million English articles from Common Crawl's CC-NEWS, crawled 2026-03-01 to 2026-07-07 | `public`, no recipe |

Five of the eight tasks have every artifact published: breakout-news, forecast-portfolio, resolution-detection,
filing-tracking and broker-ops. Price-check and the two Reddit tasks are built on your machine from their sources.
What one run of each task needs is on [Tasks](tasks.md#data).

- The truth sets derive from the same sources as the data the environments mount. The breakout-news labels also
  rest on article attributions that a model made in hindsight, in the paper's pipeline.
- When you build an artifact, your machine calls its source's public API under that source's terms. Read those
  terms before you build. This page gives no reading of them.
- A published copy carries the licence its registry entry and its dataset card state.

## What this page does not cover

Fetching an artifact in part by days, which no artifact of this release uses, is described with the keys that
declare it: `layout` in [A registry entry](#a-registry-entry), `fetch` in the
[env.yaml reference](reference/env-yaml.md#fetch), and the switch of a part in the
[run config reference](reference/run-config.md#environments).

## See also

- [Quick start, example 2](quickstart.md#example-2-a-graded-run): the first run that builds data.
- [Tasks](tasks.md): the eight tasks and what data each needs.
- [env.yaml reference](reference/env-yaml.md#data-entries): the keys of a data entry.
- [Command-line reference](reference/cli.md#rgym-data): the data commands among the others.
