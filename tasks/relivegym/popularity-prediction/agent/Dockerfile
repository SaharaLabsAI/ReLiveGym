# Task layer of the popularity prediction agent image. Six of the ReLiveGym tasks use this same layer.
#
# It adds Debian's python3-requests, python3-pandas, python3-numpy and jq at build time, because nothing can be
# installed during a `sim` run (the `packages` environment refuses). Nothing is copied from the build context.
#
# The package manager's logs go in the layer that wrote them, as in the agent base image: they are dated by the
# build, which is later than the dates a `sim` run replays. The new packages' byte code is recompiled as
# unchecked-hash for the same reason as the base image's: a timestamp cache is compared with the source file's
# modification time, which a `sim` run reports on its own clock.
#
# The harness's image comes in as the build argument RGYM_HARNESS_IMAGE when rgym builds this layer for a harness;
# the layer is the same for every harness.
ARG RGYM_HARNESS_IMAGE
FROM ${RGYM_HARNESS_IMAGE}

RUN apt-get update \
 && apt-get install -y --no-install-recommends python3-requests python3-pandas python3-numpy jq \
 && rm -rf /var/lib/apt/lists/* /var/log/dpkg.log /var/log/alternatives.log /var/log/apt/* \
 && find / -xdev -type d -name __pycache__ -prune -exec rm -rf {} + \
 && python3 -B -m compileall -q -f --invalidation-mode unchecked-hash \
      $(python3 -B -c "import os, sys; print(' '.join(p for p in sys.path if os.path.isdir(p)))")
