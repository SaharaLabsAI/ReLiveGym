# Images

The recipes of rgym's own images. `rgym build` builds them on your machine with local tags that end in `:dev`
([the command line](../docs/reference/cli.md#rgym-build)); a release publishes some of them at
`ghcr.io/saharalabsai` ([Publishing](#publishing-a-releases-images)). The build context of every recipe here is the repository's
root.

| image (local tag) | recipe | starts from | published |
|---|---|---|---|
| `rgym-core:dev` | `core/Dockerfile` | `PYTHON_IMAGE` | yes, `rgym-core` |
| `rgym-agent-base:dev` | `agent/Dockerfile`, target `base` | `DEBIAN_SLIM_IMAGE`; the time library is compiled on `DEBIAN_IMAGE` | yes, `rgym-agent-base` |
| `rgym-codex-glibc:0.180.0` | `agent/codex.Dockerfile` | `DEBIAN_IMAGE` for the compile, `DEBIAN_SLIM_IMAGE` for the result | yes, `rgym-codex-glibc` |
| `rgym-agent-codex:dev` | `agent/Dockerfile`, target `codex` | `RGYM_AGENT_BASE`; Codex from `RGYM_CODEX_GLIBC` | yes, `rgym-agent-codex` |
| `rgym-agent-opencode:dev` | `agent/Dockerfile`, target `opencode` | `RGYM_AGENT_BASE` | yes, `rgym-agent-opencode` |
| `rgym-agent-hermes:dev` | `agent/Dockerfile`, target `hermes` | `RGYM_AGENT_BASE` | yes, `rgym-agent-hermes` |
| `rgym-agent-claude-code:dev` | `agent/Dockerfile`, target `claude-code` | `RGYM_AGENT_BASE` | never: a build-only image ([below](#claude-code-a-build-only-image)) |

The images of tasks are built on your machine only: a task's agent layer (`<task>/agent/Dockerfile`, on a harness
image or the agent base), an environment's image (on `RGYM_CORE_IMAGE`) and a grader's image (on `PYTHON_IMAGE`).

## Bases

Every `FROM` names a build argument. A public base's default is pinned by the digest of the image's
multi-architecture index, so the same value serves arm64 and amd64 and a build never picks up a newer image by
itself. Our own images are named by their local tags, which a release replaces with the published names.

| build argument | default | used by |
|---|---|---|
| `PYTHON_IMAGE` | `python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64` | the core image; the time library's test image (`shim/tests/Dockerfile`) |
| `PYTHON_IMAGE` | `python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016` | the graders of the 8 tasks in the ReLiveGym paper |
| `DEBIAN_IMAGE` | `debian:bookworm@sha256:1d04200c2ece1d4d75a2a6f8e11ebce7d86a2ae28b34bb2c9cbb3ee9f4953e75` | the time library's build stage; the Codex compile |
| `DEBIAN_SLIM_IMAGE` | `debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e` | the agent base; the result of the Codex build |
| `RGYM_AGENT_BASE` | `rgym-agent-base:dev` | each harness target |
| `CODEX_VERSION` | `0.180.0` | the Codex release: `agent/codex.Dockerfile` compiles it, and the `codex` target checks it |
| `RGYM_CODEX_GLIBC` | `rgym-codex-glibc:<CODEX_VERSION>` | the `codex` target, which copies Codex from it |
| `RGYM_CORE_IMAGE` | `rgym-core:dev` | the environments with a Dockerfile of their own |

The digests were read on 2026-12-06.

**Labels.** rgym's images carry these labels:

| label | value |
|---|---|
| `org.opencontainers.image.base.name` | the image the recipe starts from: the base argument above (a harness image: `RGYM_AGENT_BASE`; an environment's image: `RGYM_CORE_IMAGE`) |
| `org.opencontainers.image.source` | `https://github.com/SaharaLabsAI/ReLiveGym`, which also links a published package to the repository |
| `org.opencontainers.image.licenses` | the licences of rgym and of the harness the image adds, as an SPDX expression; [Licences](#licences) lists the rest |
| `org.opencontainers.image.version` | the build argument `RGYM_VERSION`: the rgym version of a published image (the Codex version for `rgym-codex-glibc`), `dev` for a local build |
| `rgym.harness` | the harness of a harness image |
| `rgym.publish` | `never` on the Claude Code image ([below](#claude-code-a-build-only-image)) |

An image built on one of these inherits their labels. A task's agent layer sets none of its own, so its
`org.opencontainers.image.base.name` names the base of the image it starts from, not that image.

```console
$ docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.base.name"}}' rgym-core:dev
```

**Moving a base to a newer image.** Read the index digest, the `Digest:` line at the top of the output, never the
digest of one platform's manifest further down:

```console
$ docker buildx imagetools inspect python:3.12-slim-bookworm
```

Then change the default in every file that names the same base (`grep -rn 'python:3.12-slim-bookworm@' .`),
rebuild, and run the tests a harness version change asks for ([Contributing](../CONTRIBUTING.md)). A new
`DEBIAN_IMAGE` digest also reruns the Codex compile, which takes 20 to 50 minutes
([Harnesses](../docs/harnesses.md#codex)).

## Licences

Each image carries the licence texts of what it bundles, one folder per component under `/usr/share/licenses/`.
A `SOURCE` file in a third-party folder names the version and where it came from.

| folder | files | in |
|---|---|---|
| `rgym/` | `LICENSE`, `NOTICE`: the repository's own, Apache-2.0 | the core image, the agent base and every image built on it |
| `nodejs/` | `LICENSE`, `SOURCE`: Node.js 22 from the NodeSource repository | the agent base and every image built on it |
| `codex/` | `LICENSE` (Apache-2.0), `NOTICE`, `SOURCE`: copied from the Codex source tree the binaries are built from. `third-party/`: the licence files of every crate fetched for the build (a superset of what the binaries link), found anywhere in its package, so those of the code a crate vendors come along (the code-mode host links V8 through the `v8` crate); of the Rust standard library; and of the code the Codex source tree vendors. `third-party/INDEX` lists each crate with the licence its `Cargo.toml` states and its files, or that its package carries none, and flags a crate whose files all lie deeper in its package, which then has no licence of its own there (`agent/codex/licences.py`). Texts a crate's package leaves out are added from `agent/codex/licences-added/`: the `v8` crate's own, V8's, and those of the libraries bundled with them | `rgym-codex-glibc`, `rgym-agent-codex` |
| `opencode/` | `LICENSE` (MIT), `SOURCE`: upstream's text for the pinned version, from `agent/opencode/LICENSE`, since the npm package carries none | `rgym-agent-opencode` |
| `hermes/` | `LICENSE` (MIT), `SOURCE`, `patches/`: Hermes Agent, with the patch rgym applies; `SOURCE` names each patch with the `Subject:` line at its top | `rgym-agent-hermes` |
| `cpython/` | `LICENSE.txt` (CPython's own), `SOURCE`: the Python that Hermes runs on, from python-build-standalone | `rgym-agent-hermes` |
| `playwright-mcp/`, `playwright/` | the licence files of Playwright MCP and Playwright (Apache-2.0), as their npm packages carry them | a task's layer that installs the browser layer (`agent/layers/browser/`) |

Elsewhere in the same images:
- Debian's packages keep theirs in `/usr/share/doc/<package>/copyright`.
- Python packages keep theirs in their `.dist-info` folders: the core image's in
  `/usr/local/lib/python3.12/site-packages/`, Hermes's in `/opt/hermes/.venv/lib/python3.14/site-packages/`. The
  core image's Python has its own in `/usr/local/lib/python3.12/LICENSE.txt`, from its base image.
- npm packages keep theirs in their folders under `/usr/lib/node_modules/`.

Not in any image: uv, which the Hermes build uses and removes, and Docker's seccomp profile in `agent/seccomp/`,
which rgym reads on your machine (its licence is in that folder's README).

**Not yet carried.** Two sets of licence texts are missing:
- `rgym-agent-hermes`: the libraries python-build-standalone links into Hermes's Python. The `install_only` archive
  the build installs holds CPython's own `LICENSE.txt` only; the texts of the others are in the `licenses/` folder
  of the same release's full archive. The image's `SOURCE` file says so.
- `rgym-agent-opencode`: the code compiled into OpenCode's binary, a single executable built with Bun that holds
  the Bun runtime and the JavaScript dependencies OpenCode bundles. The npm package lists none of them. The image's
  `SOURCE` file says so.

An agent image built on a Codex build image made before a text was added to `agent/codex/licences-added/` lacks
that text: its build prints what is lacking and the command that rebuilds the build image, and a build for
publishing stops.

If OpenCode's npm package carries no licence file and `agent/opencode/LICENSE` is gone, a local build prints a
line and goes on, its `SOURCE` says the text is missing, and a build for publishing (`RGYM_PUBLISH=1`) fails.

To list an image's licences:

```console
$ docker run --rm --entrypoint find rgym-agent-codex:dev /usr/share/licenses -maxdepth 2
```

## Claude Code: a build-only image

`rgym-agent-claude-code` is built on the user's machine and never published. Its build downloads the unmodified
Claude Code binary from its npm package there and checks it against the sha256 in `agent/claude/claude.pin`; the
user installs and runs Claude Code under their own agreement with Anthropic, with an API key
([Harnesses](../docs/harnesses.md#claude-code)). So that no published image holds the binary:
- the image carries the label `rgym.publish=never`, which every image built on it inherits;
- a build with `--build-arg RGYM_PUBLISH=1` stops at the start of the target, before anything is downloaded;
- the publishing commands below never name it.

## Publishing the compiled Codex

For maintainers. `rgym build --harness codex` downloads `ghcr.io/saharalabsai/rgym-codex-glibc`, tagged with the
Codex version (`release` in `src/rgym/harness/codex.py`), and compiles nothing. The image holds no rgym
code, so it is published once per Codex version, before the rgym release that names it. It needs write access to
the organisation's packages (`docker login ghcr.io`). On one arm64 and one amd64 machine, from the same commit:

```console
$ CODEX=0.180.0 IMAGE=ghcr.io/saharalabsai/rgym-codex-glibc
$ ARCH=$(docker version --format '{{.Server.Arch}}')          # arm64 or amd64
$ docker build -f images/agent/codex.Dockerfile --build-arg CODEX_VERSION=$CODEX --build-arg RGYM_VERSION=$CODEX \
    -t $IMAGE:$CODEX-$ARCH .
$ docker run --rm $IMAGE:$CODEX-$ARCH                         # prints Codex's version
$ docker run --rm --entrypoint sh $IMAGE:$CODEX-$ARCH -c 'ls /usr/share/licenses/codex/third-party/MISSING'
$ docker push $IMAGE:$CODEX-$ARCH
```

The third command must find no such file. Then, on one machine, join the two:

```console
$ docker buildx imagetools create -t $IMAGE:$CODEX $IMAGE:$CODEX-arm64 $IMAGE:$CODEX-amd64
```

A package pushed for the first time is private: step 6 below makes it public.

## Publishing a release's images

For maintainers. Publishing needs write access to the organisation's packages at `ghcr.io/saharalabsai`
(`docker login ghcr.io`). Each architecture is built on a native host, one arm64 and one amd64, from a checkout of
the same commit; the two builds are then joined into one multi-architecture tag per image. Every image is tagged
with the rgym version, since the core image holds the `rgym` package and must match the installed command; each
harness image also gets a tag with the harness version.

**Before the first publish.** `RGYM_PUBLISH=1` stops a build of the core image or the agent base while rgym's
`LICENSE` or `NOTICE` still holds a `TO FILL` marker. Decide what to do about the licence texts in
[Not yet carried](#licences) before `rgym-agent-hermes` and `rgym-agent-opencode` are published.

**1. On each host: the core image, the agent base and the Codex build.**

```console
$ VERSION=0.1.2 REG=ghcr.io/saharalabsai
$ git clone https://github.com/SaharaLabsAI/ReLiveGym && cd ReLiveGym
$ ARCH=$(docker version --format '{{.Server.Arch}}')          # arm64 or amd64
$ docker build -f images/core/Dockerfile --build-arg RGYM_PUBLISH=1 --build-arg RGYM_VERSION=$VERSION \
    -t $REG/rgym-core:$VERSION-$ARCH .
$ docker build -f images/agent/Dockerfile --target base --build-arg RGYM_PUBLISH=1 --build-arg RGYM_VERSION=$VERSION \
    -t $REG/rgym-agent-base:$VERSION-$ARCH .
$ docker build -f images/agent/codex.Dockerfile --build-arg RGYM_VERSION=$VERSION \
    -t $REG/rgym-codex-glibc:$VERSION-$ARCH .
$ for i in rgym-core rgym-agent-base rgym-codex-glibc; do docker push $REG/$i:$VERSION-$ARCH; done
```

**2. On one machine, once both hosts have pushed: join the architectures, and read the digests the harness
images start from.**

```console
$ for i in rgym-core rgym-agent-base rgym-codex-glibc; do
    docker buildx imagetools create -t $REG/$i:$VERSION $REG/$i:$VERSION-arm64 $REG/$i:$VERSION-amd64
  done
$ docker buildx imagetools inspect $REG/rgym-agent-base:$VERSION      # the Digest: line at the top
$ docker buildx imagetools inspect $REG/rgym-codex-glibc:$VERSION
```

**3. On each host: the harness images, from the published base and Codex build.** Put the two digests of step 2
in `BASE` and `GLIBC`.

```console
$ BASE=$REG/rgym-agent-base:$VERSION@sha256:<digest of step 2>
$ GLIBC=$REG/rgym-codex-glibc:$VERSION@sha256:<digest of step 2>
$ for h in codex opencode hermes; do
    docker build -f images/agent/Dockerfile --target $h --build-arg RGYM_PUBLISH=1 \
      --build-arg RGYM_AGENT_BASE=$BASE --build-arg RGYM_CODEX_GLIBC=$GLIBC \
      -t $REG/rgym-agent-$h:$VERSION-$ARCH . || break
  done
```

**4. On each host: check each image before it is pushed.** Each must list the folders of [Licences](#licences)
for its image, carry `org.opencontainers.image.source` and the version, and none may carry `rgym.publish=never`.
The last command looks for Claude Code, which no published image may hold, not even as a file another package
brings with it (a Python package that bundles the Claude Code command, for one). It must print nothing: look at
anything it finds, and do not push the image until it is gone.

```console
$ for i in rgym-core rgym-agent-base rgym-codex-glibc rgym-agent-codex rgym-agent-opencode rgym-agent-hermes; do
    echo "== $i"
    docker run --rm --entrypoint find $REG/$i:$VERSION-$ARCH /usr/share/licenses -maxdepth 2
    docker image inspect --format '{{json .Config.Labels}}' $REG/$i:$VERSION-$ARCH
    docker run --rm --entrypoint sh $REG/$i:$VERSION-$ARCH -c \
      'find / -xdev \( -name claude -o -name "claude-code*" -o -name "claude_agent_sdk*" \) -print 2>/dev/null'
  done
$ for h in codex opencode hermes; do docker push $REG/rgym-agent-$h:$VERSION-$ARCH; done
```

**5. On one machine: join the harness images, with the harness version as a second tag.** The versions are read
from the pins at this tag: `CODEX_VERSION` in `agent/codex.Dockerfile`, `agent/opencode/opencode.pin` and
`agent/hermes/hermes.pin` (its commit, shortened).

```console
$ codex=$(sed -n 's/^ARG CODEX_VERSION=//p' images/agent/codex.Dockerfile)
$ opencode=$(. images/agent/opencode/opencode.pin; echo "$VERSION")
$ hermes=$(. images/agent/hermes/hermes.pin; echo "$COMMIT" | cut -c1-7)
$ for h in codex:$codex opencode:$opencode hermes:$hermes; do
    name=rgym-agent-${h%%:*}
    docker buildx imagetools create -t $REG/$name:$VERSION -t $REG/$name:$VERSION-${h#*:} \
      $REG/$name:$VERSION-arm64 $REG/$name:$VERSION-amd64
  done
```

The tags that end in `-arm64` and `-amd64` stay in the registry as the sources of the joined tags.

**6. Once, for a package's first publish: make it public.** A package pushed for the first time is private, and an
anonymous pull of it fails; until it is public, `rgym doctor` on a user's machine reports the images as not
published. The label `org.opencontainers.image.source` links each package to the repository when it is pushed. In
the organisation's settings, under Packages, public packages must be allowed. Then, for each of the six packages,
open it under `https://github.com/orgs/SaharaLabsAI/packages`, go to its package settings, and change its
visibility to public. GitHub does not let a public package be made private again. Check from a shell with no
registry login, as a fresh install would pull:

```console
$ export DOCKER_CONFIG=$(mktemp -d)          # an empty configuration: no stored login
$ for i in rgym-core rgym-agent-base rgym-codex-glibc rgym-agent-codex rgym-agent-opencode rgym-agent-hermes; do
    docker manifest inspect $REG/$i:$VERSION > /dev/null && echo "$i: public" || echo "$i: NOT PUBLIC"
  done
$ unset DOCKER_CONFIG
```
