#!/bin/bash
# Headless CDP Chrome for the browser-harness (browser-use) daemon.
#
# WHY: browser-harness only discovers a Chrome that is ALREADY running
# (it scans the standard browser profile dirs for DevToolsActivePort; its
# auto-launch runs a GUI browser that cannot start on a headless WSL box
# and fails with "chrome-not-running: no supported Chromium-family
# browser is running -- start Chrome, then retry"). Launching the
# Playwright-managed headless chromium on the conventional CDP port 9222
# makes both the harness (via BU_CDP_WS, resolved by hermes
# browser_use_cli._resolve_backend_cdp) and the built-in browser tools
# (AGENT_BROWSER_CDP_URL) work headless.

set -u

PORT=9222
DATA_DIR="${HOME}/.config/browser-harness/chrome-headless"

if curl -sf --max-time 1 "http://127.0.0.1:${PORT}/json/version" >/dev/null 2>&1; then
  exit 0
fi

CHROME="$(ls -d "${HOME}"/.cache/ms-playwright/chromium-*/chrome-linux64/chrome 2>/dev/null | sort -V | tail -1)"
[ -z "${CHROME}" ] && CHROME="$(ls -d "${HOME}"/.cache/ms-playwright/chromium-*/chrome-linux/chrome 2>/dev/null | sort -V | tail -1)"

if [ -z "${CHROME}" ] || [ ! -x "${CHROME}" ]; then
  echo "headless_cdp_chrome.sh: no Playwright chromium binary found under ~/.cache/ms-playwright (run: playwright browser install chromium)" >&2
  exit 0  # non-fatal: the tool falls back to its built-in browser stack
fi

mkdir -p "${DATA_DIR}"
nohup "${CHROME}" \
  --headless=new \
  --no-sandbox \
  --disable-gpu \
  --disable-dev-shm-usage \
  --remote-debugging-port=${PORT} \
  --user-data-dir="${DATA_DIR}" \
  --no-first-run \
  --no-default-browser-check >/dev/null 2>&1 &

for _ in $(seq 1 20); do
  sleep 0.25
  curl -sf --max-time 1 "http://127.0.0.1:${PORT}/json/version" >/dev/null 2>&1 && break
done
