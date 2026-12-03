#!/usr/bin/env bash
# End-to-end check of a running local stack (make local), through the two websites exactly as a browser
# would call them (cookies, no X-Worker-Id from the client):
#   1. the sites answer and gate pages / API calls behind sign-in;
#   2. test signs in, claims a box task, loads its presigned image from LocalStack, submits a label;
#   3. a labeler session cannot reach admin routes (the proxy drops a client X-Admin header);
#   4. reviewer signs in and decides a review;
#   5. admin signs in, lists disputes and routing, and looks up a worker.
#   6. the UI-stage checks (scripts/local_smoke_ui.py, python3): project brief and classes, box / single / multi
#      classification, skip, late submit, feedback, review fixes, admin projects / workers / Rapid Resolve.
#      They use up some of the sample tasks: `make local-reset && make local` before running them again.
#      SKIP_UI=1 runs only checks 1-5. Needs only bash, curl and sed (and python3 for check 6).   Usage: scripts/local_smoke.sh   (or: make local-smoke)
set -euo pipefail

LAB="${LABELER_URL:-http://127.0.0.1:16830}"
ADM="${ADMIN_URL:-http://127.0.0.1:16831}"
BOX_PROJECT=00000000-0000-4000-8000-000000000001
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
PASS=0

ok()   { PASS=$((PASS + 1)); printf '  ok   %s\n' "$*"; }
fail() { printf '  FAIL %s\n' "$*" >&2; exit 1; }
# json field from a flat-enough JSON body: jget <key> <file>
jget() { sed -nE "s/.*\"$1\":(\"([^\"]*)\"|([-0-9.]+|true|false|null)).*/\2\3/p" "$2" | head -1; }
uuid() { od -An -N16 -tx1 /dev/urandom | tr -d ' \n' | sed -E 's/(.{8})(.{4})(.{4})(.{4})(.{12})/\1-\2-\3-\4-\5/'; }

# req <jar> <method> <url> [json-body] [extra curl args...] -> prints status; body in $TMP/body
req() {
  local jar="$1" method="$2" url="$3" body="${4:-}"
  shift 4 2>/dev/null || shift $#
  local args=(-sS -o "$TMP/body" -D "$TMP/headers" -w '%{http_code}' -X "$method" -b "$jar" -c "$jar")
  [ -n "$body" ] && args+=(-H 'Content-Type: application/json' --data "$body")
  curl "${args[@]}" "$@" "$url"
}

login() {  # login <base> <user> <jar>
  local code
  code=$(req "$3" POST "$1/api/demo/login" "{\"username\":\"$2\",\"password\":\"$2\"}")
  [ "$code" = 200 ] || fail "sign in as $2 at $1 -> HTTP $code: $(cat "$TMP/body")"
  ok "signed in as $2 ($1)"
}

echo "Local stack smoke check: labeler $LAB, admin $ADM"

# 1. sites up, gating on
code=$(curl -s -o /dev/null -w '%{http_code}' "$LAB/signin"); [ "$code" = 200 ] || fail "labeler /signin -> $code"
code=$(curl -s -o /dev/null -w '%{http_code}' "$ADM/signin"); [ "$code" = 200 ] || fail "admin /signin -> $code"
ok "both sign-in pages load"
code=$(curl -s -o /dev/null -w '%{http_code}' "$LAB/home"); [ "$code" = 307 ] || fail "labeler /home without sign-in -> $code (want 307)"
code=$(curl -s -o /dev/null -w '%{http_code}' "$LAB/api/v1/workers/me"); [ "$code" = 401 ] || fail "labeler API without sign-in -> $code (want 401)"
code=$(curl -s -o /dev/null -w '%{http_code}' "$ADM/api/v1/admin/disputes"); [ "$code" = 401 ] || fail "admin API without sign-in -> $code (want 401)"
ok "pages and API calls need sign-in"
code=$(curl -s -o "$TMP/body" -w '%{http_code}' "$LAB/api/readyz"); [ "$code" = 200 ] || fail "API /readyz via labeler -> $code"
ok "real API is ready behind the labeler proxy"

# 2. labeler: claim, image, submit
J="$TMP/test.jar"; : >"$J"
login "$LAB" test "$J"
code=$(req "$J" GET "$LAB/api/v1/workers/me" "" -H 'X-Worker-Id: 11111111-1111-4111-8111-111111111111')
[ "$code" = 200 ] || fail "workers/me -> $code"
[ "$(jget worker_id "$TMP/body")" = 22222222-2222-4222-8222-222222222222 ] || fail "workers/me is not the test worker: $(cat "$TMP/body")"
ok "proxy uses the signed-in worker (client X-Worker-Id ignored), status $(jget status "$TMP/body")"
code=$(req "$J" POST "$LAB/api/v1/tasks/claim" "{\"project_id\":\"$BOX_PROJECT\",\"role\":\"labeler\"}")
[ "$code" = 200 ] || fail "claim -> HTTP $code (204 = no tasks left; run make local-reset && make local): $(cat "$TMP/body")"
cp "$TMP/body" "$TMP/lease"
REF=$(jget task_ref "$TMP/lease"); TOK=$(jget lease_token "$TMP/lease"); THUMB=$(jget thumb_url "$TMP/lease")
[ -n "$REF" ] && [ -n "$TOK" ] || fail "lease without task_ref/lease_token: $(cat "$TMP/lease")"
ok "claimed box task $REF (lease $TOK)"
case "$THUMB" in http://127.0.0.1:16832/*) ;; *) fail "thumb_url is not a host-reachable LocalStack URL: $THUMB" ;; esac
ctype=$(curl -s -o "$TMP/img" -w '%{http_code} %{content_type}' "$THUMB")
[ "${ctype%% *}" = 200 ] && [ "${ctype#* }" = image/jpeg ] && [ -s "$TMP/img" ] || fail "thumbnail fetch -> $ctype"
ok "presigned thumbnail loads from LocalStack ($(wc -c <"$TMP/img" | tr -d ' ') bytes)"
PAY='{"boxes":[{"x":10,"y":10,"w":120,"h":90,"cls":"cow"}]}'
KEY=$(uuid)
code=$(req "$J" POST "$LAB/api/v1/tasks/$REF/submit" "{\"lease_token\":$TOK,\"schema_id\":\"bbox\",\"schema_version\":1,\"payload\":$PAY}" -H "Idempotency-Key: $KEY")
[ "$code" = 200 ] || fail "submit -> $code: $(cat "$TMP/body")"
ok "submitted label $(jget label_id "$TMP/body") -> $(jget next_state "$TMP/body")"
code=$(req "$J" POST "$LAB/api/v1/tasks/$REF/submit" "{\"lease_token\":$TOK,\"schema_id\":\"bbox\",\"schema_version\":1,\"payload\":$PAY}" -H "Idempotency-Key: $KEY")
[ "$code" = 200 ] && grep -qi '^idempotent-replay: true' "$TMP/headers" || fail "replay -> $code without Idempotent-Replay"
ok "same Idempotency-Key replays (Idempotent-Replay: true passed through)"

# 3. no admin from the labeler app
code=$(req "$J" GET "$LAB/api/v1/admin/disputes" "" -H 'X-Admin: 1')
[ "$code" = 403 ] || fail "labeler session reached an admin route with X-Admin -> $code (want 403)"
ok "labeler proxy drops X-Admin (admin route -> 403)"

# 4. reviewer
R="$TMP/reviewer.jar"; : >"$R"
login "$LAB" reviewer "$R"
code=$(req "$R" POST "$LAB/api/v1/tasks/claim" "{\"project_id\":\"$BOX_PROJECT\",\"role\":\"reviewer\"}")
[ "$code" = 200 ] || fail "reviewer claim -> HTTP $code (no review waiting?): $(cat "$TMP/body")"
RREF=$(jget task_ref "$TMP/body"); RTOK=$(jget lease_token "$TMP/body")
case "$(jget kind "$TMP/body")" in review|recheck) ;; *) fail "reviewer got a non-review task: $(cut -c1-200 "$TMP/body")" ;; esac
grep -q '"label_under_review":{' "$TMP/body" || fail "review lease has no label_under_review"
code=$(req "$R" POST "$LAB/api/v1/reviews/$RREF/decide" "{\"lease_token\":$RTOK,\"decision\":\"approve\",\"reason\":\"smoke\"}" -H "Idempotency-Key: $(uuid)")
[ "$code" = 200 ] || fail "decide -> $code: $(cat "$TMP/body")"
ok "reviewer approved review $RREF -> reviewed task $(jget reviewed_task_state "$TMP/body")"

# 5. admin
A="$TMP/admin.jar"; : >"$A"
login "$ADM" admin "$A"
code=$(req "$A" GET "$ADM/api/v1/admin/disputes?limit=1000")
[ "$code" = 200 ] || fail "disputes -> $code: $(cat "$TMP/body")"
n=$(grep -o '"dispute_ref"' "$TMP/body" | wc -l | tr -d ' ')
[ "$n" -gt 0 ] || fail "dispute queue is empty"
ok "admin sees $n open dispute(s)"
code=$(req "$A" GET "$ADM/api/v1/admin/routing")
[ "$code" = 200 ] && grep -q '"routing_version"' "$TMP/body" || fail "routing -> $code"
ok "admin routing view works"
code=$(req "$A" GET "$ADM/api/v1/workers/me" "" -H 'X-Worker-Id: 22222222-2222-4222-8222-222222222222')
[ "$code" = 200 ] && [ "$(jget worker_id "$TMP/body")" = 22222222-2222-4222-8222-222222222222 ] || fail "admin worker lookup -> $code $(cat "$TMP/body")"
ok "admin can look up a worker (test: $(jget status "$TMP/body"))"
code=$(req "$A" GET "$ADM/" "")
[ "$code" = 200 ] || fail "admin home page -> $code"
ok "admin home page loads when signed in"

echo "PASS ($PASS checks)"

if [ "${SKIP_UI:-0}" != 1 ]; then
  command -v python3 >/dev/null 2>&1 || fail "python3 is needed for the UI-stage checks (SKIP_UI=1 skips them)"
  python3 "$(dirname "${BASH_SOURCE[0]}")/local_smoke_ui.py"
fi
