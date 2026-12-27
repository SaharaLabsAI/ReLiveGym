# syntax=docker/dockerfile:1.7
#
# glibc build of the OpenAI Codex CLI for the rgym agent image.
#
#   docker build -f images/agent/codex.Dockerfile -t rgym-codex-glibc:0.180.0 .
#
# (build context = the rgym/ directory). Another version of Codex:
#
#   docker build -f images/agent/codex.Dockerfile --build-arg CODEX_VERSION=0.181.0 -t rgym-codex-glibc:0.181.0 .
#
# which is what `rgym build --harness codex@0.181.0` runs when that version is not published. The resulting image holds
#   /out/codex                  stripped, glibc-dynamic, built from the
#                               unmodified upstream tag
#   /out/codex-code-mode-host   same, the V8 host that code-mode models need
#                               (only when WITH_CODE_MODE_HOST=1)
#   /out/BUILD_INFO             tag, commit, toolchain, flags
#   /out/build-stats.txt        wall time and memory high-water marks
#   /usr/share/licenses/codex/  Codex's LICENSE (Apache-2.0) and NOTICE, copied from
#                               the source tree the binaries are built from, SOURCE,
#                               and third-party/: the licence files of every crate
#                               fetched for the build, of the Rust standard library
#                               and of the code the source tree vendors, with an
#                               INDEX (images/agent/codex/licences.py), and MISSING
#                               when some texts are still lacking (SOURCE repeats it)
# and is consumed by the agent image's `codex` target, which copies the two binaries to
# /usr/local/bin (the host must sit in the same directory as codex; runtime needs
# libssl3) and the licence folder to the same place.
#
# Measured on an 8 GB / 12 CPU Docker Desktop VM: about 48 minutes from an
# empty cargo target cache, a few seconds when the layers are cached.
# Do not pass --no-cache unless you mean it: it also empties the cargo target
# cache mount, so the whole build starts over.
#
# Why a source build: the published Linux binaries (npm, install.sh, GitHub
# release) are static musl executables, so /etc/ld.so.preload cannot attach
# the time shim to them.
#
# Build arguments
#   CODEX_VERSION         the Codex release to build: upstream's tag rust-v<CODEX_VERSION>. The default is the
#                         version rgym is tested with (VERSION in src/rgym/harness/codex.py)
#   JOBS                  cargo -j for the first attempt. On an 8 GB Docker VM
#                         that attempt compiles ~1000 crates and is then
#                         OOM-killed on the last, largest workspace crates
#                         (codex-core, codex-tui, codex-app-server need 4-6 GB
#                         each and any two of them together do not fit). The
#                         same step then resumes with -j 1; the target dir is
#                         a cache mount, so nothing already compiled is redone
#   CODEX_RUSTFLAGS       RUSTFLAGS for the build; the default routes rustix
#                         through libc instead of raw syscalls
#   WITH_CODE_MODE_HOST   1 = also build codex-code-mode-host, 0 = codex only
#   DEBIAN_IMAGE          the toolchain's base: Debian 12 (glibc 2.36)
#   DEBIAN_SLIM_IMAGE     the final image's base: Debian 12, slim
#                         Both are pinned by the digest of the image's multi-architecture
#                         index, so one value serves arm64 and amd64.
#   RGYM_VERSION          the rgym version the image is published with, for its
#                         org.opencontainers.image.version label (dev for a local build)

ARG CODEX_VERSION=0.180.0
ARG JOBS=6
ARG CODEX_RUSTFLAGS="--cfg rustix_use_libc"
ARG WITH_CODE_MODE_HOST=1
ARG DEBIAN_IMAGE=debian:bookworm@sha256:1d04200c2ece1d4d75a2a6f8e11ebce7d86a2ae28b34bb2c9cbb3ee9f4953e75
ARG DEBIAN_SLIM_IMAGE=debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e

# --------------------------------------------------------------------------
# toolchain: Debian bookworm (glibc 2.36) + C toolchain + rustup (no default
# toolchain; the pinned one is installed from the repo's rust-toolchain.toml)
# --------------------------------------------------------------------------
FROM ${DEBIAN_IMAGE} AS toolchain
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      build-essential pkg-config libssl-dev cmake clang \
      git curl ca-certificates python3 binutils file \
 && rm -rf /var/lib/apt/lists/*
ENV RUSTUP_HOME=/opt/rustup \
    CARGO_HOME=/opt/cargo \
    PATH=/opt/cargo/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \
    | sh -s -- -y --no-modify-path --profile minimal --default-toolchain none

# --------------------------------------------------------------------------
# src: the unmodified tag, the pinned toolchain, and every crate downloaded
# --------------------------------------------------------------------------
FROM toolchain AS src
ARG CODEX_VERSION
RUN git clone --depth 1 --branch "rust-v${CODEX_VERSION}" https://github.com/openai/codex /src/codex \
 && git -C /src/codex rev-parse HEAD
WORKDIR /src/codex/codex-rs
# Installs exactly what codex-rs/rust-toolchain.toml pins (channel + components).
RUN rustup toolchain install && rustc -vV && cargo -V
ENV CARGO_NET_GIT_FETCH_WITH_CLI=true
# The release tag bumps [workspace.package] version in Cargo.toml but leaves
# the workspace crates at 0.0.0 in Cargo.lock, so the first cargo command
# cannot run with --locked (upstream's release job does not pass it either).
# Let cargo rewrite those entries, then prove that nothing else moved: every
# changed line must be a workspace-crate version line. All later cargo
# commands run with --locked --offline against this lock file.
RUN set -eu; \
    cargo fetch --target "$(rustc -vV | sed -n 's/^host: //p')"; \
    ver="$(sed -n '/^\[workspace.package\]/,/^$/s/^version = "\(.*\)"$/\1/p' Cargo.toml)"; \
    git diff --unified=0 -- Cargo.lock | grep '^[-+]' | grep -v '^\(---\|+++\) ' > /tmp/lock.diff || true; \
    echo "Cargo.lock lines changed: $(wc -l < /tmp/lock.diff) (workspace version ${ver})"; \
    if grep -v -x -e '-version = "0.0.0"' -e "+version = \"${ver}\"" /tmp/lock.diff; then \
      echo "Cargo.lock changed beyond the workspace version bump" >&2; exit 1; \
    fi; \
    git status --short

# --------------------------------------------------------------------------
# build-codex: the expensive layer. Nothing above it changes between builds,
# so it is served from the layer cache; the target directory is additionally a
# cache mount, so a failed or re-parameterised build resumes incrementally.
# --------------------------------------------------------------------------
FROM src AS build-codex
ARG CODEX_VERSION
ARG JOBS
ARG CODEX_RUSTFLAGS
# Profile overrides (upstream release profile is thin LTO, 4 codegen units,
# line-table debug info): chosen so the build fits an 8 GB VM.
ENV CARGO_PROFILE_RELEASE_LTO=off \
    CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16 \
    CARGO_PROFILE_RELEASE_DEBUG=0 \
    CARGO_INCREMENTAL=0
COPY images/agent/codex/measure.sh /usr/local/bin/rgym-measure
RUN --mount=type=cache,id=rgym-codex-${CODEX_VERSION}-target,target=/src/codex/codex-rs/target,sharing=locked \
    set -eu; \
    export STABLE_GIT_COMMIT="$(git rev-parse HEAD)"; \
    export RUSTFLAGS="${CODEX_RUSTFLAGS}"; \
    mkdir -p /out; \
    used=""; for j in "${JOBS}" 1; do \
      if rgym-measure "codex -j${j}" /out/build-stats.txt \
           cargo build --locked --offline --release -j "${j}" -p codex-cli --bin codex; then \
        used="${j}"; break; \
      fi; \
      echo "cargo build -j${j} failed (OOM kill?); resuming with fewer jobs" >&2; \
    done; \
    [ -n "${used}" ]; \
    { \
      echo "codex_tag = rust-v${CODEX_VERSION}"; \
      echo "codex_commit = ${STABLE_GIT_COMMIT}"; \
      echo "target = $(rustc -vV | sed -n 's/^host: //p')"; \
      echo "rustc = $(rustc -V)"; \
      echo "cargo = $(cargo -V)"; \
      echo "glibc = $(ldd --version | head -n 1)"; \
      echo "rustflags = ${RUSTFLAGS}"; \
      echo "profile = release, lto=off, codegen-units=16, debug=0"; \
      echo "jobs = ${JOBS} requested, -j${used} on the attempt that finished"; \
      echo "rustix_backend = $(grep -h -x -e 'cargo:rustc-cfg=libc' -e 'cargo:rustc-cfg=linux_raw' target/release/build/rustix-*/output | sort -u | tr '\n' ' ')"; \
      echo "codex_unstripped_bytes = $(stat -c %s target/release/codex)"; \
    } > /out/BUILD_INFO; \
    strip --strip-debug --strip-unneeded -o /out/codex target/release/codex; \
    echo "codex_stripped_bytes = $(stat -c %s /out/codex)" >> /out/BUILD_INFO; \
    file /out/codex; /out/codex --version

# --------------------------------------------------------------------------
# build-code-mode-host: the V8-based host. Uses the Codex-published rusty_v8
# archive for the gnu target, verified against the checksum manifest pinned in
# the source tree (the same procedure as .github/actions/setup-rusty-v8).
# Kept in its own stage so a failure here never invalidates build-codex.
# --------------------------------------------------------------------------
FROM build-codex AS build-code-mode-host
ARG CODEX_VERSION
ARG JOBS
ARG CODEX_RUSTFLAGS
RUN set -eu; \
    target="$(rustc -vV | sed -n 's/^host: //p')"; \
    version="$(awk '/^name = "v8"$/{getline; gsub(/version = |"/, ""); print; exit}' Cargo.lock)"; \
    base="https://github.com/openai/codex/releases/download/rusty-v8-v${version}"; \
    profile=ptrcomp_sandbox_release; \
    archive="librusty_v8_${profile}_${target}.a.gz"; \
    binding="src_binding_${profile}_${target}.rs"; \
    sums="rusty_v8_${profile}_${target}.sha256"; \
    trusted="/src/codex/third_party/v8/rusty_v8_$(echo "${version}" | tr . _)_release_manifests.sha256"; \
    mkdir -p /opt/rusty_v8; cd /opt/rusty_v8; \
    curl -fsSL "${base}/${sums}" -o "${sums}"; \
    expected="$(grep -F "  ${sums}" "${trusted}" | cut -d ' ' -f 1)"; \
    actual="$(sha256sum "${sums}" | cut -d ' ' -f 1)"; \
    [ -n "${expected}" ] && [ "${expected}" = "${actual}" ] \
      || { echo "manifest checksum mismatch for ${sums}: ${expected} vs ${actual}" >&2; exit 1; }; \
    curl -fsSL "${base}/${archive}" -o "${archive}"; \
    curl -fsSL "${base}/${binding}" -o "${binding}"; \
    tr -d '\r' < "${sums}" | sha256sum --check -; \
    ln -s "${archive}" archive.a.gz; ln -s "${binding}" binding.rs; \
    echo "${version}" > VERSION
RUN --mount=type=cache,id=rgym-codex-${CODEX_VERSION}-target,target=/src/codex/codex-rs/target,sharing=locked \
    set -eu; \
    export STABLE_GIT_COMMIT="$(git rev-parse HEAD)"; \
    export RUSTFLAGS="${CODEX_RUSTFLAGS}"; \
    export RUSTY_V8_ARCHIVE=/opt/rusty_v8/archive.a.gz; \
    export RUSTY_V8_SRC_BINDING_PATH=/opt/rusty_v8/binding.rs; \
    used=""; for j in "${JOBS}" 1; do \
      if rgym-measure "codex-code-mode-host -j${j}" /out/build-stats.txt \
           cargo build --locked --offline --release -j "${j}" -p codex-code-mode-host --bin codex-code-mode-host; then \
        used="${j}"; break; \
      fi; \
      echo "cargo build -j${j} failed (OOM kill?); resuming with fewer jobs" >&2; \
    done; \
    [ -n "${used}" ]; \
    echo "rusty_v8 = $(cat /opt/rusty_v8/VERSION) (openai/codex release rusty-v8-v$(cat /opt/rusty_v8/VERSION), ptrcomp_sandbox_release)" >> /out/BUILD_INFO; \
    echo "code_mode_host_unstripped_bytes = $(stat -c %s target/release/codex-code-mode-host)" >> /out/BUILD_INFO; \
    strip --strip-debug --strip-unneeded -o /out/codex-code-mode-host target/release/codex-code-mode-host; \
    echo "code_mode_host_stripped_bytes = $(stat -c %s /out/codex-code-mode-host)" >> /out/BUILD_INFO; \
    file /out/codex-code-mode-host

# --------------------------------------------------------------------------
# licences: the licence files of what the binaries are built from (see the
# script), with the texts a crate's package leaves out from
# images/agent/codex/licences-added/. It starts from the cached `src` stage and
# reads no network, so it never reruns the compile.
# --------------------------------------------------------------------------
FROM src AS licences
RUN --mount=type=bind,source=images/agent/codex/licences.py,target=/mnt/licences.py \
    --mount=type=bind,source=images/agent/codex/licences-added,target=/mnt/licences-added \
    python3 /mnt/licences.py /licences "$CARGO_HOME" "$(rustc --print sysroot)" /src/codex /mnt/licences-added

# --------------------------------------------------------------------------
# artifacts: /out from whichever build stage was asked for
# --------------------------------------------------------------------------
FROM build-codex AS artifacts-0
FROM build-code-mode-host AS artifacts-1
FROM artifacts-${WITH_CODE_MODE_HOST} AS artifacts

# --------------------------------------------------------------------------
# inspect: throw-away stage with binutils, for `nm -D` on the artifacts
#   docker build -f images/agent/codex.Dockerfile --target inspect \
#       -t rgym-codex-inspect:0.180.0 .
# --------------------------------------------------------------------------
FROM toolchain AS inspect
COPY --from=artifacts /out/ /out/

# --------------------------------------------------------------------------
# final: just enough runtime to execute the binaries for verification. The
# agent image copies /out/codex out of this image; it does not run on it.
# Codex's LICENSE and NOTICE come from the source tree of the `src` stage and
# third-party/ from the `licences` stage, both on the cached source, so adding
# them never reruns the compile.
# --------------------------------------------------------------------------
FROM ${DEBIAN_SLIM_IMAGE} AS final
ARG DEBIAN_SLIM_IMAGE
LABEL org.opencontainers.image.base.name="${DEBIAN_SLIM_IMAGE}" \
      org.opencontainers.image.source="https://github.com/SaharaLabsAI/ReLiveGym" \
      org.opencontainers.image.licenses="Apache-2.0"
RUN apt-get update \
 && apt-get install -y --no-install-recommends libssl3 ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && install -d -m 0755 /usr/share/licenses/codex
COPY --from=artifacts /out/ /out/
COPY --chmod=0644 --from=src /src/codex/LICENSE /src/codex/NOTICE /usr/share/licenses/codex/
COPY --from=licences /licences/ /usr/share/licenses/codex/third-party/
ARG CODEX_VERSION
RUN { echo "OpenAI Codex, tag rust-v${CODEX_VERSION} of https://github.com/openai/codex, built from unmodified source for glibc"; \
      echo "(the build's record is /out/BUILD_INFO in the rgym-codex-glibc image). Licence: Apache-2.0 (LICENSE, NOTICE)."; \
      echo "third-party/ holds the licence files of the crates, the Rust standard library and the vendored code the"; \
      echo "binaries are built from; third-party/INDEX lists them."; \
      if [ -f /usr/share/licenses/codex/third-party/MISSING ]; then \
        echo "Not in third-party/ yet (third-party/MISSING, and \"still missing\" on the crate's line of INDEX):"; \
        cat /usr/share/licenses/codex/third-party/MISSING; \
      fi; } > /usr/share/licenses/codex/SOURCE
ENV PATH=/out:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
CMD ["/out/codex", "--version"]
ARG RGYM_VERSION=dev
LABEL org.opencontainers.image.version="${RGYM_VERSION}"
