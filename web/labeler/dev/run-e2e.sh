#!/usr/bin/env bash
# Build, start the fake API (127.0.0.1:16810) + `next start` (127.0.0.1:16811), run Playwright,
# then stop ONLY the two PIDs this script started (coexistence.md: never kill by name).
#   web/labeler/dev/run-e2e.sh            # e2e
#   SCREENSHOTS=1 web/labeler/dev/run-e2e.sh screenshots   # refresh docs/screenshots
set -euo pipefail
cd "$(dirname "$0")/.."
REPO="$(cd ../.. && pwd)"
PY="${PY:-$REPO/.venv/bin/python}"
[ -x "$PY" ] || PY=<repo>/.venv/bin/python

for port in 16810 16811; do
  if lsof -nP -iTCP:$port -sTCP:LISTEN >/dev/null 2>&1; then
    echo "port $port is busy — stop whatever you started there first (not killing anything)." >&2
    exit 1
  fi
done

export CORPUS_API_URL="http://127.0.0.1:16810" NEXT_TELEMETRY_DISABLED=1
[ "${SKIP_BUILD:-}" = 1 ] || nice -n 5 ./node_modules/.bin/next build

PIDS=()
cleanup() { for p in "${PIDS[@]}"; do kill "$p" 2>/dev/null || true; done; }
trap cleanup EXIT

PYTHONPATH="$REPO" "$PY" dev/fake_api.py & PIDS+=($!)
./node_modules/.bin/next start -H 127.0.0.1 -p 16811 & PIDS+=($!)

for i in $(seq 1 60); do
  if curl -fsS http://127.0.0.1:16810/healthz >/dev/null 2>&1 && curl -fsS -o /dev/null http://127.0.0.1:16811/signin 2>/dev/null; then break; fi
  sleep 0.5
done

nice -n 5 ./node_modules/.bin/playwright test "$@"
