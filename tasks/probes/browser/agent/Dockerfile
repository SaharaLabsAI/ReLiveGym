# Task layer of the browser probe: the browser, from the shared layer images/agent/layers/browser (install.sh
# says what it installs). `rgym-layers` is the build context rgym gives every task layer. Built FROM each harness's
# image, and FROM the agent base for `command`:
#   rgym build --task probes/browser --harness codex      (and --harness claude-code, --harness command)
ARG RGYM_HARNESS_IMAGE
FROM ${RGYM_HARNESS_IMAGE}

ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
COPY --from=rgym-layers browser/ /tmp/rgym-browser/
RUN sh /tmp/rgym-browser/install.sh && rm -rf /tmp/rgym-browser
