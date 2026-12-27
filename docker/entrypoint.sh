#!/bin/sh
# Dispatch: api | worker | browser-worker | migrate | dbbootstrap. Client IP / scheme come from the trusted-proxy
# middleware in-app (PROXY__*), so uvicorn runs with --no-proxy-headers: it must never trust
# X-Forwarded-* itself (uvicorn defaults to trusting them from 127.0.0.1).
set -eu
cmd="${1:-api}"
[ "$#" -gt 0 ] && shift
case "$cmd" in
  api)         exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --no-proxy-headers "$@" ;;
  worker)      exec arq app.workers.tasks.WorkerSettings "$@" ;;
  browser-worker)
    # Fail fast when this image has no Chrome. Uses the app's own finder (PATH names such as chromium,
    # chromium-browser, google-chrome, plus the Playwright cache), so the check cannot disagree with the worker.
    python -c 'import os, sys
from app.core.automation.runtime.chrome import ChromeNotFound, find_chrome
try:
    find_chrome(os.environ.get("BROWSER__CHROMIUM_PATH"))
except ChromeNotFound as exc:
    sys.exit("browser-worker: %s (set BROWSER__CHROMIUM_PATH or install chromium/chromium-browser/google-chrome); this image has no browser, use a browser-capable image" % exc)' || exit 1
    exec arq app.workers.tasks.BrowserWorkerSettings "$@" ;;
  migrate)     exec python -m scripts.migrate "$@" ;;
  dbbootstrap) exec python -m scripts.dbbootstrap "$@" ;;
  *)           exec "$cmd" "$@" ;;
esac
