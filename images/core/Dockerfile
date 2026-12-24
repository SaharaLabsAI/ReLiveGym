# rgym-core:dev — the image of every harness service (clock, gate, detector,
# world services). Build context is rgym/:
#
#   docker build -f images/core/Dockerfile -t rgym-core:dev .      (or: rgym build --only core)
#
# Services are started by Compose as `python -m rgym.<module>`; the healthcheck
# is `python -m rgym.ctl GET http://127.0.0.1:<port>/health`. The image has no
# ENTRYPOINT and runs as root (the gate binds 53/80/443, the detector reads
# the agent's /proc).
#
# Build arguments
#   PYTHON_IMAGE   the base: Python 3.12 on Debian 12, slim, pinned by the digest of its
#                  multi-architecture index, so one value serves arm64 and amd64
#   RGYM_PUBLISH   1 when the image is built to be published: a TO FILL marker left in
#                  rgym's LICENSE or NOTICE then fails the build
#   RGYM_VERSION   the rgym version the image is published with, for its
#                  org.opencontainers.image.version label (dev for a local build)
#
# Licences (/usr/share/licenses/, images/README.md): rgym's own LICENSE and NOTICE in
# rgym/. Python's is the base image's /usr/local/lib/python3.12/LICENSE.txt, each
# installed Python package keeps its own in its .dist-info folder, and each Debian
# package its /usr/share/doc/<package>/copyright.
ARG PYTHON_IMAGE=python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
FROM ${PYTHON_IMAGE}
ARG PYTHON_IMAGE
LABEL org.opencontainers.image.base.name="${PYTHON_IMAGE}" \
      org.opencontainers.image.source="https://github.com/SaharaLabsAI/ReLiveGym" \
      org.opencontainers.image.licenses="Apache-2.0"

# git: the detector's workspace journal (src/rgym/detector/journal.py).
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates git \
 && rm -rf /var/lib/apt/lists/*

# Unbuffered stdio so `docker compose logs` shows a service's last lines when
# it dies.
ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

# Layer 1: the dependencies exactly as pinned in pyproject.toml (plus the
# build backend), cached until pyproject.toml changes.
COPY pyproject.toml /src/pyproject.toml
RUN python -c "import tomllib; p = tomllib.load(open('/src/pyproject.toml', 'rb')); print('\n'.join(p['project']['dependencies'] + p['build-system']['requires']))" > /tmp/requirements.txt \
 && pip install -r /tmp/requirements.txt \
 && rm /tmp/requirements.txt

# Layer 2: the package itself (`pip install .`). The dependencies and the
# build backend are already present, so a code-only rebuild needs no network.
COPY src /src/src
RUN pip install --no-deps --no-build-isolation /src \
 && rm -rf /src \
 && pip check

# The only copy of `rgym` is the installed one in site-packages.
WORKDIR /

# rgym's licence and notice: the repository's own LICENSE and NOTICE (src/rgym/roots.py
# ships both with an installed copy, so this file builds from either).
COPY --chmod=0644 LICENSE NOTICE /usr/share/licenses/rgym/
ARG RGYM_PUBLISH=0
RUN if [ "$RGYM_PUBLISH" = 1 ] && grep -q 'TO FILL' /usr/share/licenses/rgym/LICENSE /usr/share/licenses/rgym/NOTICE; then \
      echo "rgym's LICENSE or NOTICE still holds a TO FILL marker: fill it in before publishing" >&2; exit 1; \
    fi
# Last, so that a new version reruns no step above. The images built on this one inherit the label.
ARG RGYM_VERSION=dev
LABEL org.opencontainers.image.version="${RGYM_VERSION}"
