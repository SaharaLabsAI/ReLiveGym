# Task layer of the web broker ops agent image:
# - the packages of the resolution detection task's layer (Debian's python3-requests, python3-pandas, python3-numpy and jq, installed at build
#   time, because in sim nothing can be installed at run time; byte code recompiled as unchecked-hash for the same
#   reason as the base image's);
# - the browser affordance from the shared layer images/agent/layers/browser (install.sh there says what it installs:
#   Playwright MCP 0.0.81 and its Chromium, certutil, the playwright-mcp launcher and its tool filter). `rgym-layers` is
#   the build context rgym gives every task layer.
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

ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
COPY --from=rgym-layers browser/ /tmp/rgym-browser/
RUN sh /tmp/rgym-browser/install.sh && rm -rf /tmp/rgym-browser
