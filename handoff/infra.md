# Handoff: infra (`deploy/`)

## Built
- `deploy/compose.yaml`: existing services unchanged (names/ports kept). Added:
  - `opensearch` (cpx-opensearch, 127.0.0.1:16920, security off, heap 1g, data on tmpfs uid 1000, healthcheck).
  - `toxiproxy` (cpx-toxiproxy, API 127.0.0.1:16474). Proxies come from `deploy/toxiproxy/proxies.json`
    (loaded with `-config`, regenerate with `deploy/toxiproxy/gen.py`): shard-N listens 1664N and forwards to
    `host.docker.internal:1654N`. **Port clash:** coexistence.md gives 16644 to both Redpanda admin and the
    shard-4 proxy; the shard-4 proxy is therefore published on host **16648** (container port 16644).
    Other shards: 16640-16643, 16645-16647. Verified: `pg_isready` through 16640 works.
  - `redpanda-init` (cpx-redpanda-init, runs once, exits 0): `rpk cluster config set log_retention_ms 3600000`
    and `retention_bytes 2147483648`. Verified applied (config version 4) on the running broker.
  - Redpanda gets a third listener `pods://` on 127.0.0.1:16093 advertising `host.k3d.internal:16093`.
- `deploy/api.Dockerfile` (python:3.13-slim, `pip install .`, uvicorn factory on 8000), `.dockerignore`. Image `cpx-api:dev` builds.
- `deploy/k3d/k3d-up.sh`, `k3d-down.sh`, `manifests/api.yaml` (ConfigMap, Deployment cpx-api, Service, Traefik Ingress, HPA), `manifests/relay.yaml` (Deployment cpx-relay + KEDA ScaledObject on Kafka lag).
- `deploy/terraform/` AWS skeleton (VPC 3 AZ, EKS+Karpenter, Aurora Serverless v2 module with `shard_count` + identity, S3 Object Lock/versioning/Intelligent-Tiering, CloudFront signed URLs + WAF, MSK Serverless, OpenSearch, ElastiCache, SQS). `tofu fmt` clean and `tofu validate` passes (OpenTofu; `terraform` is not installed). Never applied.
- Makefile: `stack`, `k3d-up`, `k3d-down`, `bootstrap1`, `bootstrap4` (calls `python -m corpus.cli bootstrap --shards N`).

## COORDINATION NEEDED
1. **Redpanda must be recreated once** (`docker compose -p corpusplat -f deploy/compose.yaml up -d redpanda`) to pick up the `pods` listener and port 16093. I did NOT recreate it (others are using it). The listener flags were tested on a throwaway broker. Until then, KEDA's Kafka trigger and pod Kafka clients cannot connect (pod to 16093 is refused; all other host services were verified reachable). The retention config set by `redpanda-init` is cluster config and may reset if Redpanda's data is wiped: re-run `up -d redpanda-init`.
2. cpx-relay assumes `python -m corpus.cli relay` (api builder) and the KEDA consumer group `identity-ladder` on topic `corpus.events`; adjust `deploy/k3d/manifests/relay.yaml` if the CLI/group differ.
3. `create_app` does not exist yet in this worktree, so the api Deployment was server-side dry-run only, not run live.

## How pods reach host services
`host.k3d.internal` + 16xxx ports via ConfigMap `cpx-config` (`CORPUS_IDENTITY_DSN`, `CORPUS_REDIS_URL`, `CORPUS_KAFKA=host.k3d.internal:16093`, `CORPUS_AWS_ENDPOINT`, `CORPUS_OPENSEARCH`). Verified from a pod: redis 16379, identity 16530, opensearch 16920, localstack 16566, toxiproxy 16474 OK.

## k3d verification (cluster `cpx`, now deleted)
- Create + metrics-server + KEDA 2.16.1 (kubectl server-side apply; helm not installed): about 108 s total. `kubectl top nodes` works. LB 127.0.0.1:16880 answers (Traefik 404 with no app). API server 127.0.0.1:16443. Kubeconfig is written to `/tmp/cpx-kubeconfig` (override `CPX_KUBECONFIG`), never to `~/.kube/config`.
- HPA test (CPU-burn deployment, request 250m / limit 500m, target 60%, max 4, same behaviour block as the real HPA, scaleDown stabilization 30 s): load started, `<unknown>` for the first metrics window, then 200%/60% at about +40 to 60 s after deploy and 4/4 pods Ready about 25 s after that (roughly 70 s total from deploy). Load removed (pods replaced with idle ones): metrics 0% about +29 s, scale to 2 at +45 s, to 1 at +58 s. So expect about 1 min up and about 1 min down in the demo (HPA metrics lag 15-30 s).
- KEDA ScaledObject validated by server-side dry-run only (Kafka trigger not exercised).

## Gaps
- No live API pod test; Kafka lag scaling untested (needs item 1 plus the relay CLI).
- Terraform not applied; `terraform` binary absent (validated with OpenTofu); Aurora/MSK sizes are placeholders; no remote state backend; the CloudFront key must be supplied.
- k3d containers are named `k3d-cpx-*` (k3d naming), labelled `com.corpusplat=1`.

## Commands
`make stack` / `make down`; `make k3d-up` (builds image; `SKIP_APP=1`, `SKIP_KEDA=1`, `SKIP_BUILD=1` supported); `export KUBECONFIG=/tmp/cpx-kubeconfig`; `make k3d-down`.
New compose services only on a live stack: `docker compose -p corpusplat -f deploy/compose.yaml up -d --no-recreate opensearch toxiproxy redpanda-init`.
