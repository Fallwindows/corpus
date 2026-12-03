PY := .venv/bin/python
COMPOSE := docker compose -f deploy/compose.yaml -p corpusplat

up:        ## base stack with 4 shards (tests/CI)
	$(COMPOSE) --profile four up -d
up1:       ## base stack with 1 shard (prod-like start)
	$(COMPOSE) up -d
stack:     ## everything: 4 shards + redis/redpanda/localstack/opensearch/toxiproxy (+retention job)
	$(COMPOSE) --profile four up -d
down:      ## stop and remove ONLY our containers/volumes
	$(COMPOSE) --profile four down -v
k3d-up:    ## k3d cluster cpx + metrics-server + KEDA + api/relay manifests
	deploy/k3d/k3d-up.sh
k3d-down:  ## delete ONLY cluster cpx
	deploy/k3d/k3d-down.sh
bootstrap1: ## seed 1 shard
	$(PY) -m corpus.cli bootstrap --shards 1
bootstrap4: ## seed 4 shards
	$(PY) -m corpus.cli bootstrap --shards 4
test:
	$(PY) -m pytest -q
# ---- local mode: the real backend + both websites on this computer (scripts/local.sh, deploy/local/) ----
local:       ## build, start, bootstrap and seed; prints links (SHARDS=4, WITH_OPENSEARCH=1, WITH_REBALANCER=1)
	scripts/local.sh up
local-sim:   ## simulated labelers against the local stack (USERS=4 RATE=1 THINK_MS=4000 DURATION=10m)
	scripts/local.sh sim
local-stop:  ## stop and remove local containers, keep the data
	scripts/local.sh stop
local-reset: ## remove local containers AND data volumes (project corpuslocal only)
	scripts/local.sh reset
local-logs:  ## follow local logs (SERVICE=api for one service)
	scripts/local.sh logs
local-smoke: ## end-to-end check against a running local stack
	scripts/local_smoke.sh
.PHONY: up up1 stack down k3d-up k3d-down bootstrap1 bootstrap4 test local local-sim local-stop local-reset local-logs local-smoke
