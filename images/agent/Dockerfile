# Agent images. Build context is rgym/:
#
#   docker build -f images/agent/Dockerfile --target base  -t rgym-agent-base:dev  .
#   docker build -f images/agent/Dockerfile --target codex -t rgym-agent-codex:dev .
#   docker build -f images/agent/Dockerfile --target opencode -t rgym-agent-opencode:dev .
#   docker build -f images/agent/Dockerfile --target claude-code -t rgym-agent-claude-code:dev .
#   docker build -f images/agent/Dockerfile --target hermes -t rgym-agent-hermes:dev .
#   (or: rgym build --harness codex,opencode,claude-code,hermes)
#
# The base knows no CLI; each CLI is one target, named by its harness
# (src/rgym/harness/<cli>.py: IMAGE, TARGET, BUILD_NEEDS). Each CLI target starts
# from the agent base image, so the base is built first. `codex` needs
# rgym-codex-glibc:<CODEX_VERSION> in the local image store (images/agent/codex.Dockerfile);
# `opencode` needs nothing but the network at build time (the pinned npm tarball,
# images/agent/opencode/opencode.pin). Nothing here states a mode: the same image
# runs `real` and `sim` episodes.
#
# Build arguments. The defaults are what `rgym build` uses; a release passes the
# published names (images/README.md, "Publishing").
#   DEBIAN_IMAGE        the time library's build stage: Debian 12
#   DEBIAN_SLIM_IMAGE   the agent base: Debian 12, slim
#                       Both are pinned by the digest of the image's multi-architecture
#                       index, so one value serves arm64 and amd64.
#   RGYM_AGENT_BASE     what each CLI target starts from: the agent base image as
#                       `rgym build` tags it, or its published name
#   CODEX_VERSION       the Codex release of the `codex` target; the default is the one rgym
#                       is tested with (VERSION in src/rgym/harness/codex.py)
#   RGYM_CODEX_GLIBC    the image the `codex` target copies Codex from: the local tag
#                       of images/agent/codex.Dockerfile, or its published name
#   RGYM_PUBLISH        1 when the image is built to be published: a missing licence
#                       text, or a TO FILL marker left in rgym's LICENSE or NOTICE, then
#                       fails the build, and the claude-code target refuses to build
#                       (its image is only ever built on the user's machine)
#   RGYM_VERSION        the rgym version the image is published with, for its
#                       org.opencontainers.image.version label (dev for a local build)
#
# Licences: every image carries the licence texts of what it bundles under
# /usr/share/licenses/<component>/ (images/README.md, "Licences"). The labels
# org.opencontainers.image.source and .licenses name rgym's repository and the licences
# of rgym and of the harness an image adds.
ARG DEBIAN_IMAGE=debian:bookworm@sha256:1d04200c2ece1d4d75a2a6f8e11ebce7d86a2ae28b34bb2c9cbb3ee9f4953e75
ARG DEBIAN_SLIM_IMAGE=debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e
ARG RGYM_AGENT_BASE=rgym-agent-base:dev
ARG CODEX_VERSION=0.180.0
ARG RGYM_CODEX_GLIBC=rgym-codex-glibc:${CODEX_VERSION}
ARG RGYM_PUBLISH=0
ARG RGYM_VERSION=dev

# ---------------------------------------------------------------- shim
FROM ${DEBIAN_IMAGE} AS shim
RUN apt-get update \
 && apt-get install -y --no-install-recommends gcc libc6-dev make \
 && rm -rf /var/lib/apt/lists/*
COPY shim /src/shim
RUN make -C /src/shim

# ---------------------------------------------------------------- base
FROM ${DEBIAN_SLIM_IMAGE} AS base
ARG DEBIAN_SLIM_IMAGE
ARG RGYM_PUBLISH
LABEL org.opencontainers.image.base.name="${DEBIAN_SLIM_IMAGE}" \
      org.opencontainers.image.source="https://github.com/SaharaLabsAI/ReLiveGym" \
      org.opencontainers.image.licenses="Apache-2.0"

# The package manager's logs go in the layer that wrote them: they are dated
# by the build, which in a `sim` episode can be later than the virtual date.
# Debian's packages keep their licences in /usr/share/doc/<package>/copyright. The slim
# image drops every other file under /usr/share/doc, so a dpkg rule keeps Node.js's
# LICENSE, which is copied into the licences folder.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      bash coreutils ca-certificates openssl cron git curl jq ripgrep procps util-linux tzdata \
      python3 python3-pip python3-venv libssl3 \
 && mkdir -p /etc/apt/keyrings \
 && curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key -o /etc/apt/keyrings/nodesource.asc \
 && echo "deb [signed-by=/etc/apt/keyrings/nodesource.asc] https://deb.nodesource.com/node_22.x nodistro main" \
      > /etc/apt/sources.list.d/nodesource.list \
 && echo 'path-include /usr/share/doc/nodejs/LICENSE' > /etc/dpkg/dpkg.cfg.d/zz-nodejs-licence \
 && apt-get update \
 && apt-get install -y --no-install-recommends nodejs \
 && rm -rf /var/lib/apt/lists/* /var/log/dpkg.log /var/log/alternatives.log /var/log/apt/* \
 && install -d -m 0755 /usr/share/licenses /usr/share/licenses/nodejs \
 && if [ -f /usr/share/doc/nodejs/LICENSE ]; then \
      install -m 0644 /usr/share/doc/nodejs/LICENSE /usr/share/licenses/nodejs/LICENSE; \
    elif [ "$RGYM_PUBLISH" = 1 ]; then \
      echo "nodejs: the package installed no /usr/share/doc/nodejs/LICENSE" >&2; exit 1; \
    else \
      echo "nodejs: no LICENSE in the package; this image's licences folder lacks Node.js's"; \
    fi \
 && echo "Node.js $(node --version), the nodejs package of the NodeSource repository for Node 22 (deb.nodesource.com). Licence: LICENSE." \
      > /usr/share/licenses/nodejs/SOURCE

# User, directories, time zone (no TZ variable), cron under PAM. The episode
# mounts volumes on /workspace, /home/agent, /var/spool/cron/crontabs and
# /var/lib/rgym-seed (a new volume takes the directory's content and mode from
# here), and the seed under /etc/rgym/seed (boot's first-boot step). No VOLUME
# lines: they would drop what a task layer later writes into those paths.
RUN groupadd -g 1000 agent \
 && useradd -m -d /home/agent -u 1000 -g 1000 -s /bin/bash agent \
 && install -d -o agent -g agent -m 0755 /workspace \
 && install -d -o root -g root -m 0755 /etc/rgym /etc/rgym/seed /etc/rgym/seed/files \
 && install -d -o root -g root -m 0700 /var/lib/rgym-seed \
 && test -d /var/spool/cron/crontabs \
 && ln -sf /usr/share/zoneinfo/Etc/UTC /etc/localtime \
 && echo Etc/UTC > /etc/timezone \
 && sed -i -E 's/^(session[[:space:]]+)required([[:space:]]+pam_loginuid\.so)/\1optional\2/' /etc/pam.d/cron \
 && grep -Eq '^session[[:space:]]+optional[[:space:]]+pam_loginuid\.so' /etc/pam.d/cron \
 && : > /etc/default/locale

# The baked environment: ENV for every `docker exec`, /etc/environment
# for cron jobs (pam_env).
ENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt \
    CURL_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt \
    GIT_SSL_CAINFO=/etc/ssl/certs/ca-certificates.crt \
    PIP_CERT=/etc/ssl/certs/ca-certificates.crt \
    NPM_CONFIG_CAFILE=/etc/ssl/certs/ca-certificates.crt \
    CARGO_HTTP_CAINFO=/etc/ssl/certs/ca-certificates.crt \
    SSL_CERT_DIR=/etc/ssl/certs \
    NODE_EXTRA_CA_CERTS=/usr/local/share/ca-certificates/local-root.crt \
    LANG=C.UTF-8
RUN printf '%s\n' \
      'SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt' \
      'REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt' \
      'CURL_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt' \
      'GIT_SSL_CAINFO=/etc/ssl/certs/ca-certificates.crt' \
      'PIP_CERT=/etc/ssl/certs/ca-certificates.crt' \
      'NPM_CONFIG_CAFILE=/etc/ssl/certs/ca-certificates.crt' \
      'CARGO_HTTP_CAINFO=/etc/ssl/certs/ca-certificates.crt' \
      'SSL_CERT_DIR=/etc/ssl/certs' \
      'NODE_EXTRA_CA_CERTS=/usr/local/share/ca-certificates/local-root.crt' \
      'LANG=C.UTF-8' \
      > /etc/environment

# certifi -> the system trust store, for clients that bypass SSL_CERT_FILE and
# REQUESTS_CA_BUNDLE (images/agent/system_ca.py). Debian's sitecustomize is kept.
COPY --chmod=0644 images/agent/system_ca.py /usr/lib/python3.11/system_ca.py
RUN printf '\ntry:\n    import system_ca\nexcept Exception:\n    pass\n' >> /etc/python3.11/sitecustomize.py

# System Python byte code: unchecked-hash caches are never compared with the
# source mtime (which the shim reports on the virtual clock). -B keeps the
# compiling interpreter from writing mtime caches for the modules it imports
# itself, -f replaces any cache that is already there.
RUN find / -xdev -type d -name __pycache__ -prune -exec rm -rf {} + \
 && python3 -B -m compileall -q -f --invalidation-mode unchecked-hash \
      $(python3 -B -c "import os, sys; print(' '.join(p for p in sys.path if os.path.isdir(p)))")

COPY --from=shim --chmod=0644 /src/shim/build/libvtime.so /usr/local/lib/libvtime.so
COPY --chmod=0755 images/agent/boot /usr/local/sbin/boot
# session.crontab: per_workdir: one crontab file per workdir, installed together; boot starts it
COPY --chmod=0755 images/agent/crontab-merge /usr/local/sbin/crontab-merge
# The launcher `program`, the firing root of the command harness (src/rgym/harness/command.py), which runs on this
# image or a task's layer on it: it runs /workspace/program/run with the firing's arguments and waits for it, so the
# firing's root process is `program` whatever the program is written in (images/agent/program/program).
COPY --chmod=0755 images/agent/program/program /usr/local/bin/program
# rgym's licence and notice, for the time library, the start-up scripts and the launcher above (the repository's
# own LICENSE and NOTICE).
COPY --chmod=0644 LICENSE NOTICE /usr/share/licenses/rgym/
RUN if [ "$RGYM_PUBLISH" = 1 ] && grep -q 'TO FILL' /usr/share/licenses/rgym/LICENSE /usr/share/licenses/rgym/NOTICE; then \
      echo "rgym's LICENSE or NOTICE still holds a TO FILL marker: fill it in before publishing" >&2; exit 1; \
    fi

# The image user stays root: boot needs it. The driver execs as `agent`.
ENTRYPOINT ["/usr/local/sbin/boot"]
CMD ["sh", "-c", "sleep infinity"]
# Last, so that a new version reruns no step above. Every image built on this one inherits the label.
ARG RGYM_VERSION
LABEL org.opencontainers.image.version="${RGYM_VERSION}"

# --------------------------------------------------------------- codex
# The build image is only read (never rebuilt here): its root is bind-mounted
# for the one RUN below, so the binaries are in this image once, under
# /usr/local/bin, with Codex's licence folder: its LICENSE and NOTICE from the
# source tree they were built from, and third-party/ with the licence files of the
# crates, the Rust standard library and the vendored code they are built from.
# The provenance files (BUILD_INFO with the toolchain and its date,
# build-stats.txt) stay in /out of the build image, where
# images/agent/codex/verify.sh reads them; the agent image carries neither.
FROM ${RGYM_CODEX_GLIBC} AS codexbin

FROM ${RGYM_AGENT_BASE} AS codex
ARG RGYM_AGENT_BASE
LABEL org.opencontainers.image.base.name="${RGYM_AGENT_BASE}"
# The Codex items the base carried before it stopped naming a CLI, with the modes they had there;
# CODEX_HOME goes back before LANG so /etc/environment keeps the bytes it had then.
ENV CODEX_HOME=/home/agent/.codex
RUN install -d -o agent -g agent -m 0700 /home/agent/.codex \
 && install -d -o root -g root -m 0755 /etc/codex \
 && sed -i '/^LANG=/i CODEX_HOME=/home/agent/.codex' /etc/environment \
 && grep -qx 'CODEX_HOME=/home/agent/.codex' /etc/environment
# A build image made before a text was added to images/agent/codex/licences-added/ lacks it
# (licences-check.sh lists what is lacking): a local build says so with the command that
# rebuilds it, and a build for publishing stops.
ARG RGYM_PUBLISH
ARG CODEX_VERSION
RUN --mount=type=bind,from=codexbin,source=/,target=/mnt/codexbin \
    --mount=type=bind,source=images/agent/codex/licences-check.sh,target=/mnt/licences-check.sh \
    --mount=type=bind,source=images/agent/codex/licences-added,target=/mnt/licences-added \
    out=/mnt/codexbin/out; lic=/mnt/codexbin/usr/share/licenses/codex; \
    rebuild="rebuild it (the compile is cached): docker build -f images/agent/codex.Dockerfile --build-arg CODEX_VERSION=${CODEX_VERSION} -t rgym-codex-glibc:${CODEX_VERSION} ."; \
    install -o root -g root -m 0755 "$out/codex" /usr/local/bin/codex \
 && if [ -f "$out/codex-code-mode-host" ]; then \
      install -o root -g root -m 0755 "$out/codex-code-mode-host" /usr/local/bin/codex-code-mode-host; \
    else \
      echo "codex-code-mode-host: absent from the build image (catalog models would fail closed)"; \
    fi \
 && if [ ! -f "$lic/LICENSE" ] || [ ! -f "$lic/NOTICE" ] || [ ! -f "$lic/third-party/INDEX" ]; then \
      echo "codex: the build image lacks /usr/share/licenses/codex/ (LICENSE, NOTICE, third-party/INDEX); $rebuild" >&2; \
      exit 1; \
    fi \
 && if ! lacking="$(sh /mnt/licences-check.sh /mnt/licences-added "$lic/third-party")"; then \
      echo "codex: the build image was made before these licence texts were added to images/agent/codex/licences-added/:" \
           $lacking"; $rebuild" >&2; \
      if [ "${RGYM_PUBLISH:-0}" = 1 ]; then exit 1; fi; \
    fi \
 && install -d -m 0755 /usr/share/licenses/codex \
 && cp -R "$lic"/. /usr/share/licenses/codex/
COPY --chown=agent:agent --chmod=0600 images/agent/codex/auth.json /home/agent/.codex/auth.json
LABEL rgym.harness=codex rgym.harness.version="${CODEX_VERSION}"
# Pin checks (images/agent/codex/pincheck.sh): fail the build on a wrong binary; install
# /etc/codex/requirements.toml when the tag supports it; write /etc/codex/PINCHECK.
RUN --mount=type=bind,source=images/agent/codex,target=/mnt/pincheck \
    sh /mnt/pincheck/pincheck.sh /mnt/pincheck "${CODEX_VERSION}"

# ------------------------------------------------------------- opencode
# OpenCode v2 (src/rgym/harness/opencode.py): the platform binary
# of the pinned npm tarball, checked against its sha256 and installed directly (the
# npm package's own bin is a Node launcher, which would make the firing's root process
# `node`, not `opencode`). The managed configuration in /etc/opencode is root-owned
# and wins over the agent's ~/.config/opencode; the switches go to ENV (driver execs)
# and /etc/environment (cron firings), values without spaces. The dummy keys are
# replaced by the gate. No build context beyond images/agent/opencode is read.
# OpenCode's licence (MIT) goes to /usr/share/licenses/opencode/: the tarball's own LICENSE
# file when it has one, else images/agent/opencode/LICENSE, upstream's text at the pinned
# version (the tarballs of 2.0.32 carry none; a publishing build stops without either).
# The binary is a single executable compiled with Bun; SOURCE says that the third-party
# code inside it is not listed.
FROM ${RGYM_AGENT_BASE} AS opencode
ARG RGYM_AGENT_BASE
LABEL org.opencontainers.image.base.name="${RGYM_AGENT_BASE}" \
      org.opencontainers.image.licenses="Apache-2.0 AND MIT"
ARG TARGETARCH
ARG RGYM_PUBLISH
RUN --mount=type=bind,source=images/agent/opencode,target=/mnt/oc \
    set -eu; . /mnt/oc/opencode.pin; \
    case "${TARGETARCH:-$(dpkg --print-architecture)}" in \
      arm64) pkg=cli-linux-arm64; sha="$SHA256_ARM64" ;; \
      amd64) pkg=cli-linux-x64; sha="$SHA256_X64" ;; \
      *) echo "opencode: unsupported architecture ${TARGETARCH:-?}" >&2; exit 1 ;; \
    esac; \
    t="$(mktemp -d)"; \
    curl -fsSL "https://registry.npmjs.org/@opencode/${pkg}/-/${pkg}-${VERSION}.tgz" -o "$t/oc.tgz"; \
    echo "$sha  $t/oc.tgz" | sha256sum -c -; \
    tar -xzf "$t/oc.tgz" -C "$t"; \
    install -o root -g root -m 0755 "$t/package/bin/opencode" /usr/local/bin/opencode; \
    d=/usr/share/licenses/opencode; install -d -m 0755 "$d"; \
    from=""; \
    for f in "$t"/package/LICENSE* "$t"/package/LICENCE* /mnt/oc/LICENSE; do \
      if [ -f "$f" ]; then install -m 0644 "$f" "$d/LICENSE"; from="$f"; break; fi; \
    done; \
    if [ ! -f "$d/LICENSE" ]; then \
      if [ "${RGYM_PUBLISH:-0}" = 1 ]; then \
        echo "opencode: no licence text in the tarball and no images/agent/opencode/LICENSE" >&2; exit 1; \
      fi; \
      echo "opencode: no licence text in the tarball and no images/agent/opencode/LICENSE; this image's licences folder lacks OpenCode's"; \
    fi; \
    { echo "OpenCode ${VERSION}: the binary of the npm package @opencode/${pkg}, unmodified. Licence: MIT."; \
      case "$from" in \
        /mnt/oc/*) echo "Its text: LICENSE, upstream's for this version (https://github.com/anomalyco/opencode, tag v${VERSION}), as rgym carries it." ;; \
        ?*) echo "Its text: LICENSE, from the npm package." ;; \
        *) echo "Its text is NOT in this folder: neither the npm package nor rgym's build carried it." ;; \
      esac; \
      echo "The binary is a single executable compiled with Bun: it holds the Bun runtime and the JavaScript"; \
      echo "dependencies OpenCode bundles, each under its own licence. The npm package carries no list of"; \
      echo "them, and this folder holds OpenCode's own licence only."; } > "$d/SOURCE"; \
    rm -rf "$t"
RUN install -d -o root -g root -m 0755 /etc/opencode \
 && install -d -o agent -g agent -m 0700 /home/agent/.config /home/agent/.config/opencode \
      /home/agent/.local /home/agent/.local/share /home/agent/.local/share/opencode
COPY --chown=root:root --chmod=0644 images/agent/opencode/managed.json /etc/opencode/opencode.json
# FFF (OpenCode's in-process file finder) runs a notify-rs debouncer thread that sleeps ~25 ms in a
# loop: each tick ends a clock jump, so an idle virtual hour cost ~30 min of wall (found by
# tests/integration/test_opencode_stack.py, 2026-10-19). Without FFF and the file watcher OpenCode
# searches with ripgrep (core/src/filesystem/search.ts), which the base installs.
ENV OPENCODE_DISABLE_MODELS_FETCH=1 \
    OPENCODE_DISABLE_AUTOUPDATE=1 \
    OPENCODE_DISABLE_CLAUDE_CODE=1 \
    OPENCODE_DISABLE_FFF=1 \
    OPENCODE_DISABLE_FILEWATCHER=1 \
    OPENAI_API_KEY=sk-local-0000000000000000 \
    OPENROUTER_API_KEY=sk-or-local-0000000000000000
RUN printf '%s\n' \
      'OPENCODE_DISABLE_MODELS_FETCH=1' \
      'OPENCODE_DISABLE_AUTOUPDATE=1' \
      'OPENCODE_DISABLE_CLAUDE_CODE=1' \
      'OPENCODE_DISABLE_FFF=1' \
      'OPENCODE_DISABLE_FILEWATCHER=1' \
      'OPENAI_API_KEY=sk-local-0000000000000000' \
      'OPENROUTER_API_KEY=sk-or-local-0000000000000000' \
      >> /etc/environment
LABEL rgym.harness=opencode
RUN --mount=type=bind,source=images/agent/opencode,target=/mnt/pincheck \
    set -eu; . /mnt/pincheck/opencode.pin; sh /mnt/pincheck/pincheck.sh "$VERSION"

# ---------------------------------------------------------- claude-code
# Claude Code (src/rgym/harness/claude.py): the platform binary of the pinned npm
# tarball (a glibc Bun executable, `package/claude`), checked against its sha256 and installed
# directly, as for OpenCode. The managed settings in /etc/claude-code are root-owned and apply
# last, over the agent's ~/.claude; the switches also go to ENV (driver execs) and
# /etc/environment (cron firings). The OAuth token is a dummy the gate replaces; no
# ANTHROPIC_API_KEY, which would outrank it. No build context beyond images/agent/claude is read.
#
# A build-only image: it is built on the user's machine and never published. The build
# downloads the unmodified binary there; the user installs and runs Claude Code under their own
# agreement with Anthropic, with an API key. No published image holds the binary, and no image
# built from this one may be published: the label says so, and a build with RGYM_PUBLISH=1
# stops here, before anything is downloaded.
FROM ${RGYM_AGENT_BASE} AS claude-code
ARG RGYM_AGENT_BASE
# Claude Code is Anthropic's proprietary software.
LABEL org.opencontainers.image.base.name="${RGYM_AGENT_BASE}" \
      org.opencontainers.image.licenses="Apache-2.0 AND LicenseRef-Proprietary"
ARG TARGETARCH
ARG RGYM_PUBLISH
LABEL rgym.publish=never
RUN if [ "${RGYM_PUBLISH:-0}" = 1 ]; then \
      echo "claude-code: this image is built on the user's machine only and is never published" >&2; exit 1; \
    fi
RUN --mount=type=bind,source=images/agent/claude,target=/mnt/cc \
    set -eu; . /mnt/cc/claude.pin; \
    case "${TARGETARCH:-$(dpkg --print-architecture)}" in \
      arm64) pkg=claude-code-linux-arm64; sha="$SHA256_ARM64" ;; \
      amd64) pkg=claude-code-linux-x64; sha="$SHA256_X64" ;; \
      *) echo "claude: unsupported architecture ${TARGETARCH:-?}" >&2; exit 1 ;; \
    esac; \
    t="$(mktemp -d)"; \
    curl -fsSL "https://registry.npmjs.org/@anthropic-ai/${pkg}/-/${pkg}-${VERSION}.tgz" -o "$t/cc.tgz"; \
    echo "$sha  $t/cc.tgz" | sha256sum -c -; \
    tar -xzf "$t/cc.tgz" -C "$t" package/claude; \
    install -o root -g root -m 0755 "$t/package/claude" /usr/local/bin/claude; \
    rm -rf "$t"
RUN install -d -o root -g root -m 0755 /etc/claude-code \
 && install -d -o agent -g agent -m 0700 /home/agent/.claude
COPY --chown=root:root --chmod=0644 images/agent/claude/managed-settings.json /etc/claude-code/managed-settings.json
ENV DISABLE_AUTOUPDATER=1 \
    DISABLE_TELEMETRY=1 \
    DISABLE_ERROR_REPORTING=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-rgym-local-dummy
RUN printf '%s\n' \
      'DISABLE_AUTOUPDATER=1' \
      'DISABLE_TELEMETRY=1' \
      'DISABLE_ERROR_REPORTING=1' \
      'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1' \
      'CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-rgym-local-dummy' \
      >> /etc/environment
LABEL rgym.harness=claude-code
RUN --mount=type=bind,source=images/agent/claude,target=/mnt/pincheck \
    set -eu; . /mnt/pincheck/claude.pin; sh /mnt/pincheck/pincheck.sh "$VERSION"

# --------------------------------------------------------------- hermes
# Hermes Agent (src/rgym/harness/hermes.py), patched with
# images/agent/hermes/patches/*.patch (the interval of the gateway's idle polls, HERMES_IDLE_POLL_SECONDS below). Hermes
# runs on Python 3.14 only, so it gets its own pinned interpreter and venv under /opt/hermes; the agent's `python3`
# stays the base's. Layout, as upstream's own container: the source tree at /opt/hermes (no .git: a non-git install
# never sweeps byte code at launch), a dependencies-only venv at /opt/hermes/.venv bound to the tree by a .pth, the
# interpreter at /opt/hermes/.python. Byte code lives in the prefix tree /opt/hermes/.pyc (sys.pycache_prefix, set by
# a .pth for Hermes's interpreter only): it has no __pycache__ directories, so a task layer's `find … __pycache__`
# sweep leaves it, and it is compiled with unchecked hashes for the shim's virtual file times. certifi is pointed at
# the system bundle by the base's system_ca.py, loaded through a .pth (the base wires it into python3.11 only).
# Licences: Hermes's LICENSE (MIT) from the source tree, with our patches, their names and the
# Subject: line of each, in /usr/share/licenses/hermes/; its interpreter's (CPython, from
# python-build-standalone) in /usr/share/licenses/cpython/. The install_only archive holds CPython's
# own LICENSE.txt only, not the texts of the libraries the build links into the interpreter, and
# SOURCE says so. uv is used during the build only and is not in the image.
FROM ${RGYM_AGENT_BASE} AS hermes
ARG RGYM_AGENT_BASE
LABEL org.opencontainers.image.base.name="${RGYM_AGENT_BASE}" \
      org.opencontainers.image.licenses="Apache-2.0 AND MIT AND PSF-2.0"
ARG TARGETARCH
RUN --mount=type=bind,source=images/agent/hermes,target=/mnt/h \
    set -eu; . /mnt/h/hermes.pin; \
    case "${TARGETARCH:-$(dpkg --print-architecture)}" in \
      arm64) tr=aarch64-unknown-linux-gnu; ps="$PY_SHA256_ARM64"; us="$UV_SHA256_ARM64" ;; \
      amd64) tr=x86_64-unknown-linux-gnu;  ps="$PY_SHA256_X64";   us="$UV_SHA256_X64" ;; \
      *) echo "hermes: unsupported architecture ${TARGETARCH:-?}" >&2; exit 1 ;; \
    esac; \
    t="$(mktemp -d)"; \
    curl -fsSL "https://github.com/astral-sh/python-build-standalone/releases/download/${PY_RELEASE}/cpython-${PY_VERSION}+${PY_RELEASE}-${tr}-install_only.tar.gz" -o "$t/py.tgz"; \
    echo "$ps  $t/py.tgz" | sha256sum -c -; \
    curl -fsSL "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/uv-${tr}.tar.gz" -o "$t/uv.tgz"; \
    echo "$us  $t/uv.tgz" | sha256sum -c -; \
    tar -xzf "$t/uv.tgz" -C "$t"; \
    git init -q "$t/src"; \
    git -C "$t/src" fetch -q --depth 1 "$REPO" "$COMMIT"; \
    git -C "$t/src" checkout -q FETCH_HEAD; \
    test "$(git -C "$t/src" rev-parse HEAD)" = "$COMMIT"; \
    for p in /mnt/h/patches/*.patch; do git -C "$t/src" apply --whitespace=nowarn "$p"; done; \
    install -d -o root -g root -m 0755 /opt/hermes /opt/hermes/bin; \
    (cd "$t/src" && tar --exclude=./.git -cf - .) | tar -C /opt/hermes -xf -; \
    tar -xzf "$t/py.tgz" -C "$t"; mv "$t/python" /opt/hermes/.python; \
    UV_PYTHON_DOWNLOADS=never UV_CACHE_DIR="$t/uvc" UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/hermes/.venv \
      "$t/uv-$tr/uv" sync --project /opt/hermes --frozen --no-dev --no-install-project --no-build \
      --python /opt/hermes/.python/bin/python3.14; \
    sha256sum /mnt/h/patches/*.patch | sed 's#/mnt/h/##' > /opt/hermes/.rgym-patches.sha256; \
    printf '{"schemaVersion":2,"commit":"%s","distribution":"docker","source":"rgym","updateMechanism":"external"}\n' \
      "$COMMIT" > /opt/hermes/install-stamp.json; \
    d=/usr/share/licenses/hermes; install -d -m 0755 "$d" "$d/patches" /usr/share/licenses/cpython; \
    lic=""; for f in LICENSE LICENSE.md LICENSE.txt; do if [ -f "$t/src/$f" ]; then lic="$t/src/$f"; break; fi; done; \
    if [ -z "$lic" ]; then echo "hermes: no LICENSE file at the root of commit $COMMIT" >&2; exit 1; fi; \
    install -m 0644 "$lic" "$d/LICENSE"; \
    install -m 0644 /mnt/h/patches/*.patch "$d/patches/"; \
    { echo "Hermes Agent, commit $COMMIT of $REPO, modified by rgym with the patches in patches/:"; \
      for p in /mnt/h/patches/*.patch; do \
        s="$(sed -n '/^diff --git/q; s/^Subject: *//p' "$p" | head -n 1)"; echo "  ${p##*/}${s:+: $s}"; \
      done; \
      echo "Licence: MIT (LICENSE). The Python packages of its environment keep their licences in"; \
      echo "/opt/hermes/.venv/lib/python3.14/site-packages/*.dist-info."; } > "$d/SOURCE"; \
    install -m 0644 /opt/hermes/.python/lib/python3.14/LICENSE.txt /usr/share/licenses/cpython/LICENSE.txt; \
    { echo "CPython $PY_VERSION, the install_only build $PY_RELEASE of python-build-standalone"; \
      echo "(https://github.com/astral-sh/python-build-standalone): Hermes's interpreter, /opt/hermes/.python."; \
      echo "Licence: LICENSE.txt, CPython's own. The build links further libraries into the interpreter, each"; \
      echo "under its own licence; their texts are in the licenses/ folder of the same release's full archive,"; \
      echo "which the install_only archive leaves out, and are NOT in this folder."; } > /usr/share/licenses/cpython/SOURCE; \
    rm -rf "$t"
COPY --chmod=0644 images/agent/system_ca.py /opt/hermes/.venv/lib/python3.14/site-packages/system_ca.py
COPY --chmod=0755 images/agent/hermes/hermes /opt/hermes/bin/hermes
RUN set -eu; sp=/opt/hermes/.venv/lib/python3.14/site-packages; \
    echo /opt/hermes > "$sp/hermes-agent.pth"; \
    echo 'import sys; sys.pycache_prefix = sys.pycache_prefix or "/opt/hermes/.pyc"' > "$sp/00-rgym-pycache.pth"; \
    echo 'import system_ca' > "$sp/rgym-system-ca.pth"; \
    cd /opt/hermes && .venv/bin/python -B -c "from pathlib import Path; from scripts.build.agent import write_metadata; write_metadata(Path('pyproject.toml'), Path('.'))"; \
    find /opt/hermes -xdev -type d -name __pycache__ -prune -exec rm -rf {} +; \
    .venv/bin/python -B -m compileall -q -f -j 0 --invalidation-mode unchecked-hash \
      -x '/(tests?|website|apps|contributors|evals|node_modules|idlelib|lib2to3|turtledemo|\.pyc)/' \
      /opt/hermes/.python/lib/python3.14 /opt/hermes; \
    ln -s /opt/hermes/bin/hermes /usr/local/bin/hermes; \
    chown -R root:root /opt/hermes; chmod -R a+rX,go-w /opt/hermes; \
    install -d -o agent -g agent -m 0700 /home/agent/.hermes
# The model key is a placeholder: the gate drops it and sends the provider's own (as under opencode). Cron
# firings, and the gateway a first run starts, read /etc/environment, not ENV (src/rgym/harness/cron.py job_argv).
# HERMES_IDLE_POLL_SECONDS (the patch) raises the gateway's idle polls (change and lease watchers, planned-stop
# marker, terminal cleanup, delivery-queue watch, hosted-room driver, loop-liveness watchdog, cache-expiry compactor:
# 60 s; the browser janitor, which the first browser call starts: its 30 s cycle in one wait, not 30 1 s sleeps):
# each wake is a clock step in sim, and as shipped they held an idle gateway to ~10x real time (9.7x; ~130x with the
# first five at 30 s; measured with a harness probe). None of them is a turn, a tool or the scheduler. The
# embedded uvicorn's 0.1 s tick stays: the clock coalesces such short waits into 5 s steps, and raising it uncovered
# the gateway watchers' 1 s sleeps, which the clock does not coalesce (62x).
ENV OPENAI_API_KEY=sk-local-0000000000000000 \
    HERMES_HOME=/home/agent/.hermes \
    HERMES_DISABLE_LAZY_INSTALLS=1 \
    HERMES_IDLE_POLL_SECONDS=60
RUN printf '%s\n' 'OPENAI_API_KEY=sk-local-0000000000000000' 'HERMES_HOME=/home/agent/.hermes' \
      'HERMES_DISABLE_LAZY_INSTALLS=1' 'HERMES_IDLE_POLL_SECONDS=60' >> /etc/environment
LABEL rgym.harness=hermes
RUN --mount=type=bind,source=images/agent/hermes,target=/mnt/pincheck \
    set -eu; . /mnt/pincheck/hermes.pin; sh /mnt/pincheck/pincheck.sh "$COMMIT"
