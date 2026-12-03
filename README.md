# Corpus

Corpus is the backend of a data-labeling platform. Vendors supply images and video; the people who label them are a workforce of farmers, ranchers, growers and students in the US, Mexico and Colombia.

> **Status: backend v0. Local tests only. Not deployed. Frontends in progress.**
>
> **License: not yet chosen.** No license file is included, so all rights are reserved until one is added.

## What is in this repository

A Python backend core plus the stress and adversarial tests used to try to break it. It is a snapshot export without git history. The design lives in [`docs/SPEC.md`](docs/SPEC.md); where the spec and `docs/contracts/*` disagree, the contracts win.

## Architecture (summary of `docs/SPEC.md`)

The target design is AWS, one region, Python; the code here runs against local stand-ins (Docker Compose, k3d, LocalStack).

- **Tasks are a state machine** (queued, leased, submitted, reviewed or disputed, approved or rejected) enforced by database constraints.
- **Claiming** uses `SELECT ... FOR UPDATE SKIP LOCKED` and a time-limited lease; each lease has a version token so a submit from an expired lease is rejected.
- **Idempotency keys** on every write; label versions are append-only.
- **Outbox pattern**: events are written in the same transaction as the change and delivered to Kafka. Delivery can repeat, so consumers handle duplicates.
- **Sharded Postgres** for tasks, leases, labels and reviews, split by asset: SHA-256 maps to one of 4,096 fixed buckets, and a `bucket_shard_map` maps buckets to shards. A separate identity database holds workers, ladder status and the bucket map.
- **Other stores**: blob storage keyed by SHA-256, Redis as a rebuildable hot queue/cache, OpenSearch for admin search built from events.
- **Labeler ladder**: trial (scored against gold answers), standard (spot checks), reviewer. Configurable blind double-labeling, probation and cut-off rules. Nobody reviews or double labels their own work, enforced by the database.
- **Ingest**: new files arrive via events to workers that verify checksums, read media properties, and write the metadata row.
- **Rebalancer**: moves buckets between shards (split under load) with a short write fence.
- Contracts: `docs/contracts/` (schema, OpenAPI, events, invariants, behavior).

## Run Corpus on your computer

One command starts the real Corpus backend on local stand-ins (Postgres for the databases, LocalStack for S3/SQS/DynamoDB, Redpanda for Kafka, Redis), fills it with sample farm photos and accounts, and serves both websites connected to it.

**You need:** Docker Desktop (running), about 6 GB of free memory and 5 GB of free disk. Nothing else: no Python or Node on your computer.

```
make local          # build, start, seed, then print the links (first run: several minutes)
make local-sim      # optional: simulated labelers, so the admin pages show live activity (Ctrl-C stops)
make local-stop     # stop; your data is kept for next time
make local-reset    # delete this local copy's containers and data, to start fresh
make local-logs     # follow the logs (SERVICE=api make local-logs for one service)
make local-smoke    # end-to-end check of a running stack through both websites
```

| Site | Link | Accounts (username / password) |
| --- | --- | --- |
| Labeler | http://127.0.0.1:16830/signin | `test` / `test` (labeler), `reviewer` / `reviewer` (reviewer) |
| Admin | http://127.0.0.1:16831 | `admin` / `admin` |
| API docs | http://127.0.0.1:16833/docs | none (send `X-Worker-Id` yourself) |

What you get: a box-drawing project and a classification project made from 18 sample photos that went through the real ingest path (S3 drop, queue, checksum, thumbnail, database), 3 gold photos per project, and some labels already made so the review queue and the dispute queue are not empty. The labeler site's sign-in and sample accounts are for this local copy only; they are not real authentication.

Options: `SHARDS=4 make local` (four database shards instead of one; only on a fresh `make local-reset`), `WITH_OPENSEARCH=1` (adds the admin search index), `WITH_REBALANCER=1` (adds the shard rebalancer; it gets access to Docker and can start new containers, so it is off by default). For the simulation: `USERS=8 RATE=2 THINK_MS=2000 DURATION=10m make local-sim`.

Everything runs as the Docker Compose project `corpuslocal`, and only on 127.0.0.1. The commands above only ever touch that project.

**Troubleshooting**

- *"Docker is not running"*: start Docker Desktop and wait until it says it is running.
- *"port 1683x is already in use"*: another program uses one of the ports 16830 to 16833. Quit it (`lsof -nP -iTCP:16830 -sTCP:LISTEN` shows which) and run `make local` again.
- *"The test/stress stack (container cpx-shard-0) is running"*: the developer test stack is up. Stop it with `docker compose -p corpusplat -f deploy/compose.yaml --profile four stop`, then run `make local`.
- *No tasks left to label, or no reviews or disputes*: the sample set is small (about a dozen box tasks, a few reviews and disputes on a fresh stack; each `make local-smoke` uses one task and one review). `make local-reset && make local` starts over.
- *Images do not load*: LocalStack keeps no files across restarts; `make local` uploads the photos again, so re-run it after a restart.
- *Something else*: `make local-logs` (or `SERVICE=ingest make local-logs`) shows what each service is doing.

## Run the developer tests

Requires Docker, and Python 3.13 with a `.venv` that has the project installed (`pip install -e '.[dev]'`).

```
make up        # base stack with 4 shards (what tests use)
make test      # python -m pytest -q
make down      # stop and remove only this project's containers/volumes
```

Other targets: `up1` (1 shard), `stack` (4 shards plus Redis, Redpanda, LocalStack, OpenSearch, Toxiproxy), `bootstrap1` / `bootstrap4` (seed shards), `k3d-up` / `k3d-down` (local Kubernetes cluster). See the `Makefile`.

## Test and stress results

Everything below is quoted from [`handoff/breaker.md`](handoff/breaker.md), which has the full configuration, caveats and open risks. Environment: a single Mac M1 Max (Docker Desktop capped at 8 CPUs / 32 GB, shared with other work), so throughput numbers are lower bounds dominated by that machine's request path.

- **Single shard**: about 320 acknowledged actions/s per shard at p99 under 300 ms (about 9,600 labelers per shard at 1 action per 30 s), a lower bound; the shard was not saturated.
- **Self-scaling**: 0 errors in 1,556 s while API pods went 1 to 8 to 2 and shards split 1 to 2 to 3 to 4 under load, with 0 lost writes. Throughput did not rise with shards on this machine.
- **Races**: 1,200 rounds of 1,000 concurrent claimers on one task gave exactly 1 winner per round, with 0 double-applied submits.
- **Chaos under load**: 14 scheduled faults (13 executed) plus 104 mover crashes, 0 acknowledged writes lost; fleet-wide 503 outages and some 500s on shard crash were found and remain open (findings 304, 305).
- **Double labeling**: 9.955 % of labels double-labeled (target 10 %); 100 % of injected disagreements opened a dispute.
- **Ingest**: about 40.8 files/s for one worker against LocalStack.
- **Not completed**: the petabyte-scale metadata run was stopped by a disk-write safety cap (finding 307), so latency at that size is unmeasured.

Findings are in `findings/`; run logs in `stress/results/BREAKER_PROGRESS.md` and `stress/results/summary/`.

## Not included

Raw load-test outputs and internal business documents are excluded from this export.
