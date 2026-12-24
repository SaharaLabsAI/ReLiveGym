# Throw-away image of the shim test suite. Build context is
# rgym/; shim/tests/run.sh builds and runs it:
#
#   docker build -f shim/tests/Dockerfile -t rgym-a-shimtest:dev .
#
# Debian bookworm, glibc 2.36: the libc of the agent base image. The clock
# (either implementation) runs without the shim; there is no
# /etc/ld.so.preload here, every subtest is started with LD_PRELOAD.
# The base: Python 3.12 on Debian 12, slim, pinned by the digest of its multi-architecture index (the
# core image's base).
ARG PYTHON_IMAGE=python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
FROM ${PYTHON_IMAGE}

# Node 22 from the NodeSource apt repository, as in the agent base (images/agent/Dockerfile):
# a dynamically linked glibc build. procps (ps, uptime) is for the procfs
# group, which reads process times the way an agent would.
RUN apt-get update \
 && apt-get install -y --no-install-recommends gcc make libc6-dev bash coreutils procps ca-certificates curl gnupg \
 && mkdir -p /etc/apt/keyrings \
 && curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key | gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg \
 && echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_22.x nodistro main" > /etc/apt/sources.list.d/nodesource.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends nodejs \
 && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore \
    VT_IN_TEST_IMAGE=1

WORKDIR /src

# `pip install .` in two layers (the same result): the dependencies pinned in
# pyproject.toml are cached until that file changes, so a code-only rebuild
# needs no network.
COPY pyproject.toml /src/pyproject.toml
RUN python -c "import tomllib; p = tomllib.load(open('/src/pyproject.toml', 'rb')); print('\n'.join(p['project']['dependencies'] + p['build-system']['requires']))" > /tmp/requirements.txt \
 && pip install -r /tmp/requirements.txt \
 && rm /tmp/requirements.txt
COPY src /src/src
RUN pip install --no-deps --no-build-isolation /src

# VT_P2B=1 (the default) builds the library with explicit file times (shim/src/files.c): run.sh passes it through.
ARG VT_P2B=1
COPY shim /src/shim
RUN make -C /src/shim clean && make -C /src/shim VT_P2B=${VT_P2B}

CMD ["/src/shim/tests/run.sh"]
