#!/bin/sh
# The browser layer of the agent image. Run by a task's agent layer, as root, at build time:
#
#     ARG RGYM_HARNESS_IMAGE
#     FROM ${RGYM_HARNESS_IMAGE}
#     ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
#     COPY --from=rgym-layers browser/ /tmp/rgym-browser/
#     RUN sh /tmp/rgym-browser/install.sh && rm -rf /tmp/rgym-browser
#
# (`rgym-layers` is the build context src/rgym/driver/images.py gives every task layer: images/agent/layers.)
# It installs, CLI-neutral:
# - Playwright MCP 0.0.81 (the browser tool of the ReLiveGym paper's runs), a global npm install, root-owned;
# - the Chromium of the Playwright it pins (1.64.0-alpha-2026-09-14: Chrome for Testing 154 and its headless
#   shell), with its system libraries, at /opt/ms-playwright, readable by the agent;
# - certutil (libnss3-tools), which the launcher uses to put the episode CA into Chromium's NSS store;
# - /usr/local/bin/playwright-mcp (the launcher a world's `agent.tools.mcp_servers` entry names) and its filter
#   /usr/local/lib/playwright-mcp/mcp-filter.js, which hides browser_evaluate and browser_run_code_unsafe;
# - PLAYWRIGHT_BROWSERS_PATH for login shells and PAM sessions (a firing's environment lacks the image's ENV);
# - the licence files of Playwright MCP and of Playwright, as their npm packages carry them, in
#   /usr/share/licenses/playwright-mcp/ and /usr/share/licenses/playwright/ (both Apache-2.0). The layer is built
#   on the user's machine, so a file a package lacks is skipped, not an error.
# The task's world registers the tool, for example:
#     tools: {mcp_servers: {playwright: {command: /usr/local/bin/playwright-mcp,
#             args: [--headless, --isolated, --browser, chromium, --idle-timeout, "60000"],
#             startup_timeout_sec: 60, tool_timeout_sec: 120}}}
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
export PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
npm install -g --no-fund --no-audit --no-update-notifier @playwright/mcp@0.0.81
(cd /usr/lib/node_modules/@playwright/mcp && npx --no-install playwright install --with-deps chromium)
apt-get install -y --no-install-recommends libnss3-tools
rm -rf /var/lib/apt/lists/*
npm cache clean --force
chmod -R a+rX /opt/ms-playwright
install -m 0755 "$HERE/playwright-mcp" /usr/local/bin/playwright-mcp
install -D -m 0644 "$HERE/mcp-filter.js" /usr/local/lib/playwright-mcp/mcp-filter.js
MCP=/usr/lib/node_modules/@playwright/mcp
for pair in "$MCP:playwright-mcp" "$MCP/node_modules/playwright:playwright" "$MCP/node_modules/playwright-core:playwright"; do
    src=${pair%%:*}
    dest=/usr/share/licenses/${pair##*:}
    for f in "$src"/LICENSE* "$src"/NOTICE* "$src"/ThirdPartyNotices*; do
        if [ -f "$f" ] && [ ! -e "$dest/${f##*/}" ]; then
            install -D -m 0644 "$f" "$dest/${f##*/}"
        fi
    done
done
printf 'export PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright\n' > /etc/profile.d/rgym-browser.sh
grep -q '^PLAYWRIGHT_BROWSERS_PATH=' /etc/environment 2>/dev/null \
    || echo 'PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright' >> /etc/environment
command -v certutil >/dev/null
test -x /opt/ms-playwright/chromium-*/chrome-linux*/chrome
