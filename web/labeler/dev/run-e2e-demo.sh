#!/usr/bin/env bash
# Demo-mode e2e: build with CORPUS_API_URL UNSET (in-memory fake API served by app/api/[...path]/route.ts),
# `next start` on 127.0.0.1:${DEMO_PORT:-16821}, run Playwright against it, then stop only the server we started.
#   web/labeler/dev/run-e2e-demo.sh
set -euo pipefail
cd "$(dirname "$0")/.."
PORT="${DEMO_PORT:-16821}"
if lsof -nP -iTCP:$PORT -sTCP:LISTEN >/dev/null 2>&1; then
  echo "port $PORT is busy — stop whatever you started there first (not killing anything)." >&2
  exit 1
fi
unset CORPUS_API_URL
export NEXT_TELEMETRY_DISABLED=1
[ "${SKIP_BUILD:-}" = 1 ] || nice -n 5 ./node_modules/.bin/next build

./node_modules/.bin/next start -H 127.0.0.1 -p "$PORT" & PID=$!
trap 'kill $PID 2>/dev/null || true' EXIT
for i in $(seq 1 60); do
  curl -fsS -o /dev/null "http://127.0.0.1:$PORT/signin" 2>/dev/null && break
  sleep 0.5
done

export LABELER_URL="http://127.0.0.1:$PORT" FAKE_API_URL="http://127.0.0.1:$PORT/api" DEMO_E2E_USER=test
nice -n 5 ./node_modules/.bin/playwright test "$@"
