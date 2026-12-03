#!/usr/bin/env bash
# Run Corpus on this computer: the real backend on local stand-ins + both websites (deploy/local/compose.yaml).
#
#   scripts/local.sh up      # build, start, bootstrap, seed, print links      (make local)
#   scripts/local.sh sim     # simulated labelers against the local API         (make local-sim)
#   scripts/local.sh stop    # stop and remove the containers, KEEP the data    (make local-stop)
#   scripts/local.sh reset   # remove the containers AND the data volumes       (make local-reset)
#   scripts/local.sh logs    # follow logs (SERVICE=api for one service)        (make local-logs)
#
# Options (env): SHARDS=4 (four shards instead of one), WITH_OPENSEARCH=1, WITH_REBALANCER=1;
#   sim: USERS (default 4), RATE (users started per second, default 1), THINK_MS (default 4000),
#        SIM_TASKS (synthetic images added when the queue runs low, default 300), DURATION (e.g. 10m).
#
# Only Docker is needed on the host (plus bash, curl, lsof, which macOS and Linux ship). Everything runs as
# compose project `corpuslocal`; this script never touches any other project, container or volume.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
ENV_FILE="$ROOT/.env.local"
PROJECT=corpuslocal
ALL_PROFILES=(--profile four --profile opensearch --profile rebalancer --profile tools --profile sim)
PORTS=(16830 16831 16832 16833)
SIM_PROJECT=00000000-0000-4000-8000-000000000003

say()  { printf '\033[1m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[33m!!  %s\033[0m\n' "$*" >&2; }
die()  { printf '\033[31mxx  %s\033[0m\n' "$*" >&2; exit 1; }

compose() { docker compose -p "$PROJECT" -f deploy/local/compose.yaml --env-file "$ENV_FILE" "$@"; }

need_docker() {
  command -v docker >/dev/null 2>&1 || die "Docker is not installed. Install Docker Desktop, start it, and run this again."
  docker info >/dev/null 2>&1 || die "Docker is not running. Start Docker Desktop, wait until it says it is running, and run this again."
  docker compose version >/dev/null 2>&1 || die "'docker compose' is missing. Update Docker Desktop."
}

ensure_env() {
  if [ ! -f "$ENV_FILE" ] || ! grep -q '^DEMO_SESSION_SECRET=' "$ENV_FILE"; then
    local secret
    secret="$(LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c 48 || true)"
    [ ${#secret} -ge 32 ] || die "could not generate a random secret"
    printf '# Written by scripts/local.sh. Local only: never commit (ignored by .gitignore).\nDEMO_SESSION_SECRET=%s\n' \
      "$secret" >"$ENV_FILE"
    chmod 600 "$ENV_FILE"
    say "wrote a new random sign-in secret to .env.local"
  fi
}

refuse_if_stress_stack() {
  if [ -n "$(docker ps -q --filter name='^cpx-shard-0$' --filter status=running)" ]; then
    die "The test/stress stack (container cpx-shard-0) is running. Stop it first, keeping its data:
      docker compose -p corpusplat -f deploy/compose.yaml --profile four stop
    then run this again."
  fi
}

ours_on_port() {   # is one of our own containers already publishing this port?
  docker ps --filter "label=com.docker.compose.project=$PROJECT" --format '{{.Ports}}' | grep -q "127.0.0.1:$1->"
}

check_ports() {
  local p busy=0
  for p in "${PORTS[@]}"; do
    if lsof -nP -iTCP:"$p" -sTCP:LISTEN >/dev/null 2>&1 && ! ours_on_port "$p"; then
      warn "port $p is already in use by another program:"
      lsof -nP -iTCP:"$p" -sTCP:LISTEN >&2 || true
      busy=1
    fi
  done
  [ $busy = 0 ] || die "free the port(s) above (quit the program using them) and run this again. Nothing was started."
}

profiles() {
  PROFILE_ARGS=()
  DATA=(identity shard0 redis redpanda localstack)
  BACKEND=(api relay ladder sweeper ingest)
  SHARDS="${SHARDS:-1}"
  case "$SHARDS" in
    1) ;;
    4) PROFILE_ARGS+=(--profile four); DATA+=(shard1 shard2 shard3) ;;
    *) die "SHARDS must be 1 or 4" ;;
  esac
  if [ "${WITH_OPENSEARCH:-0}" = 1 ]; then
    PROFILE_ARGS+=(--profile opensearch); DATA+=(opensearch); BACKEND+=(readmodel)
  fi
  if [ "${WITH_REBALANCER:-0}" = 1 ]; then
    PROFILE_ARGS+=(--profile rebalancer); BACKEND+=(rebalancer)
  fi
}

rebalancer_warning() {
  warn "WITH_REBALANCER=1: the rebalancer container gets the Docker socket (/var/run/docker.sock)."
  warn "It can START NEW CONTAINERS on this computer (new shard databases) when load is high."
  warn "Those containers are not part of project '$PROJECT', so 'make local-reset' will not remove them."
}

links() {
  cat <<EOF

  Corpus is running on this computer.

    Labeler site   http://127.0.0.1:16830/signin     test / test        (labeler)
                                                     reviewer / reviewer (reviewer)
    Admin site     http://127.0.0.1:16831            admin / admin      admin2 / admin2 (a second admin)
    Projects       box ...0001   classify ...0002   multi-tag ...0004   (labeler: sign-in page > project id)
    API            http://127.0.0.1:16833/docs        (no sign-in: send X-Worker-Id yourself)

    Live activity:  make local-sim      Logs: make local-logs [SERVICE=api]
    Stop (keep data): make local-stop   Wipe everything: make local-reset

EOF
}

cmd_up() {
  need_docker
  refuse_if_stress_stack
  ensure_env
  profiles
  [ "${WITH_REBALANCER:-0}" = 1 ] && rebalancer_warning
  check_ports

  say "building images (the first run takes several minutes)"
  compose build api
  compose ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} build ingest labeler admin $([ "${WITH_REBALANCER:-0}" = 1 ] && echo rebalancer)

  say "starting data services: ${DATA[*]}"
  compose ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} up -d --wait --wait-timeout 300 "${DATA[@]}"
  compose run --rm --no-deps topic-init >/dev/null

  say "bootstrap (schemas, routing, demo project) for $SHARDS shard(s)"
  compose run --rm --no-deps -e SHARDS="$SHARDS" tools python -m corpus.localseed bootstrap

  say "starting backend: ${BACKEND[*]}"
  compose ${PROFILE_ARGS[@]+"${PROFILE_ARGS[@]}"} up -d --wait --wait-timeout 300 --no-deps "${BACKEND[@]}"

  say "seeding projects, accounts, sample photos (through ingest) and pre-made labels"
  compose run --rm --no-deps tools python -m corpus.localseed seed

  say "starting websites"
  compose up -d --wait --wait-timeout 300 --no-deps labeler admin
  links
}

cmd_sim() {
  need_docker
  [ -f "$ENV_FILE" ] || die "the local stack is not set up: run 'make local' first"
  docker ps --filter "label=com.docker.compose.project=$PROJECT" --filter "label=com.docker.compose.service=api" \
    --filter status=running -q | grep -q . || die "the local API is not running: run 'make local' first"
  local users="${USERS:-4}" rate="${RATE:-1}" think="${THINK_MS:-4000}" tasks="${SIM_TASKS:-300}"
  local reviewers=$(( users / 4 > 0 ? users / 4 : 1 ))
  say "preparing simulated workers and images"
  compose run --rm --no-deps tools python -m corpus.localseed sim-prep \
    --labelers "$users" --reviewers "$reviewers" --tasks "$tasks"
  say "simulated labelers: $users users, started at $rate/s, up to ${think} ms per task. Ctrl-C to stop."
  local dur=()
  [ -n "${DURATION:-}" ] && dur=(-t "$DURATION")
  compose --profile sim run --rm --no-deps \
    -e CORPUS_STRESS_PROJECT="$SIM_PROJECT" -e CORPUS_STRESS_THINK_MS="$think" \
    -e CORPUS_STRESS_POOL_LABELERS="$users" -e CORPUS_STRESS_POOL_REVIEWERS="$reviewers" \
    -e CORPUS_STRESS_POOL_ADMINS=1 -e CORPUS_STRESS_W_LABELER=80 -e CORPUS_STRESS_W_REVIEWER=20 \
    -e CORPUS_STRESS_DISAGREE="${DISAGREE:-0.3}" -e CORPUS_STRESS_REJECT="${REJECT:-0.2}" \
    sim -u "$users" -r "$rate" ${dur[@]+"${dur[@]}"}
}

cmd_stop() {
  need_docker
  [ -f "$ENV_FILE" ] || ensure_env
  compose "${ALL_PROFILES[@]}" down --remove-orphans
  say "stopped (data kept; 'make local' starts it again)"
}

cmd_reset() {
  need_docker
  [ -f "$ENV_FILE" ] || ensure_env
  # The ONLY destructive command: our own project's containers, network and named volumes.
  compose "${ALL_PROFILES[@]}" down -v --remove-orphans
  say "removed project '$PROJECT' containers and data volumes ('make local' starts fresh)"
}

cmd_logs() {
  need_docker
  [ -f "$ENV_FILE" ] || die "nothing to show: run 'make local' first"
  compose "${ALL_PROFILES[@]}" logs -f --tail=100 ${SERVICE:-}
}

case "${1:-up}" in
  up) cmd_up ;;
  sim) cmd_sim ;;
  stop) cmd_stop ;;
  reset) cmd_reset ;;
  logs) cmd_logs ;;
  *) die "usage: scripts/local.sh {up|sim|stop|reset|logs}" ;;
esac
