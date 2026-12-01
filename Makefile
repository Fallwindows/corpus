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
.PHONY: up up1 stack down k3d-up k3d-down bootstrap1 bootstrap4 test
