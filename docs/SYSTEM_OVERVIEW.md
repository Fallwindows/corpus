# Corpus platform: system overview

This document describes the whole Corpus platform as it exists in this repository on branch `main`: what each part is, how it works, what has been tested and measured, and what is still missing.

**Snapshot.** Written against `main` at commit `a66d854` (2026-11-30). While it was being written, other agents were editing `web/labeler` (uncommitted changes, including a new `app/onboarding/` page); the labeler description reflects the committed code and the tree as read, and may already be out of date.

**How it was written.** It was built by reading the code first and the documents second. Every component cites the file paths it comes from. Where the code and a document disagree, the document says so and describes what the code does. Section 19 collects every disagreement found.

**Where the numbers come from.** Stress numbers come only from `reports/stress-test.md` and `stress/results/summary/` (mainly `headline.json`, `findings.csv`, `e_chaos.csv`), with `stress/results/BREAKER_PROGRESS.md` and `handoff/breaker.md` used to explain them. Numbers that builders measured during development (for example fence times and ingest rates in the handoffs) appear only in the component sections and are labelled **builder measurement**. Every number is either **measured on the laptop** or **projected for AWS**, and each is labelled.

**Source of truth for the design.**

| File | Role |
|---|---|
| `docs/SPEC.md` | The approved plan, kept verbatim. Its header says the contracts win when they conflict with it. |
| `docs/contracts/schema.sql` | Database contract: shard schema (part 1) and identity schema (part 2). |
| `corpus/contracts/interfaces.py` | Code contract: Pydantic models and Python Protocols. (The brief lists it under `docs/contracts/`; it actually lives in `corpus/contracts/`.) |
| `docs/contracts/behavior.md` | The exact flows (routing, claim, submit, review, ladder, rebalancer, events, ingest, API). |
| `docs/contracts/openapi.yaml` | HTTP contract. |
| `docs/contracts/events.json` | Event envelope and every payload. |
| `docs/contracts/buckets.md` | Routing summary. |
| `docs/contracts/invariants.md` | The 13 invariants the checker enforces (I13 checks an export file). |
| `docs/contracts/ssd-budget.md` | The SSD write budget (a hard rule from the user). |
| `docs/contracts/wiring.md` | Constructors and module ownership. |
| `docs/contracts/coexistence.md` | Rules for sharing the machine with other agents (ports, labels, no global prune). |
| `docs/decisions.md` | Append-only log of rulings (41 entries). |
| `handoff/*.md` | One hand-off note per builder, reviewer, fixer and the breaker. |
| `findings/*.md` | 23 bug reports, 001 to 307. |

## Contents

1. [Executive summary](#1-executive-summary)
2. [Architecture overview](#2-architecture-overview)
3. [Data model and sharding](#3-data-model-and-sharding)
4. [Task engine](#4-task-engine)
5. [Review, consensus and double labeling](#5-review-consensus-and-double-labeling)
6. [Identity and the labeler ladder](#6-identity-and-the-labeler-ladder)
7. [The rebalancer](#7-the-rebalancer)
8. [Events and consumers](#8-events-and-consumers)
9. [Ingest pipeline](#9-ingest-pipeline)
10. [The API](#10-the-api)
11. [The frontends](#11-the-frontends)
12. [Deployment](#12-deployment)
13. [Testing strategy and results](#13-testing-strategy-and-results)
14. [Stress experiments A to G](#14-stress-experiments-a-to-g)
15. [Findings 001 to 307](#15-findings-001-to-307)
16. [Decisions log highlights](#16-decisions-log-highlights)
17. [Known gaps and next steps](#17-known-gaps-and-next-steps)
18. [Glossary](#18-glossary)
19. [Appendix: inconsistencies found while writing this document](#19-appendix-inconsistencies-found-while-writing-this-document)

---

## 1. Executive summary

### What Corpus is

Corpus is a data-labeling service. Vendors supply images and video through cloud bucket transfers. The people who label them are farmers, ranchers, growers and students in the US, Mexico and Colombia; the user calls them "our customers". The v1 goals in `docs/SPEC.md` are: hold 1 PB, scale itself automatically, never lose data, and stay correct under concurrency, retries and rework.

### What is built

| Area | What exists | Where |
|---|---|---|
| Backend core | A sharded task, lease, label and review engine on Postgres, with idempotent writes, fencing tokens, a database-enforced state machine and a transactional outbox | `corpus/core/`, `corpus/common/` |
| Routing | 4,096 hash buckets mapped to shards; a router that retries on `WrongShard` | `corpus/core/routing/router.py`, `corpus/common/ids.py` |
| Self-scaling | A rebalancer that provisions a new Postgres shard and moves half the buckets of a hot shard online (copy, catch up, fence, switch, clean) | `corpus/rebalancer/` |
| Quality control | 10% blind double labeling with comparers, spot-check reviews, disputes, admin resolution | `corpus/core/consensus/`, `corpus/core/review/` |
| Labeler ladder | Trial against gold answers, spot checks, probation, flagged, cut-off, promotion to reviewer, with resumable recheck sagas | `corpus/identity/` |
| Events | Outbox relay to Kafka (Redpanda locally), idempotent consumers: ladder, OpenSearch admin read model, S3 audit log, metrics | `corpus/events/` |
| Ingest | S3 drop, SQS, checksum check, ffprobe, ffmpeg thumbnail, DynamoDB catalog, asset and task rows | `corpus/ingest/` |
| API | Stateless FastAPI with header auth (v0), idempotency keys and a uniform error envelope | `corpus/api/app.py` |
| Frontends | Labeler PWA (offline outbox, bbox tool, EN/ES) and admin dashboard (disputes, workers, routing, EN/ES), both with a Vercel demo mode | `web/labeler/`, `web/admin/` |
| Infrastructure | Docker Compose stack of local stand-ins, k3d cluster with HPA and KEDA, Toxiproxy, an AWS Terraform skeleton (never applied) | `deploy/` |
| Testing and stress | Unit, integration, property, race and invariant tests; a Locust harness, chaos tools, a 20M-asset seeder and an SSD write guard | `tests/`, `stress/` |

### What is proven by tests

The final full suite after the UI stage step 10 collected **986 tests**, all passing with no xfail (the FINDING-102 xfail was removed once the API's ladder got a publisher, see section 13). Every race, property and stress run ends with the invariant checker (`tests/invariants/check.py`), which checks 13 invariants (I13 = an export file against the databases), including "no acknowledged write lost", "no duplicate effects", "single winner per lease", "nobody checks their own work" and "single bucket ownership".

### Headline stress numbers

All of these were **measured on one M1 Max laptop** (10 cores, 64 GB RAM, Docker capped at 8 CPUs and 32 GB), shared with other heavy jobs. Sources: `reports/stress-test.md`, `stress/results/summary/headline.json`.

| # | Experiment | Measured on the laptop |
|---|---|---|
| A | Capacity of one shard (6 API pods, 1 Postgres) | **310 to 323 acknowledged actions/s with p99 under 300 ms**, 0 errors, 0 lost or duplicated writes. Ramp stopped at 140 users (p99 310 ms). 5-minute hold at 50 users: 223.6 acks/s, p99 120 ms, 0 errors. |
| A | Labelers per shard at 1 action per 30 s | **About 9,600** (report: 320 × 30). `headline.json` gives the range 9,300 to 9,700. The first run, before the keep-alive fix, gave about 6,400. A lower bound. |
| B | Self-scaling demo | API pods **1 → 8 → 2**, shards **1 → 2 → 3 → 4**, **3,584 bucket moves**, **0 errors** over the run (1,567 s per `b_summary.json`; 1,556 s in the breaker narrative). Fence p50 184 ms, p99 466 ms, max 1.7 s. Checker: 0 violations over 226,916 acks. |
| C | Metadata at about petabyte size (17.8M assets, 53.4M tasks, 70 GB shard) | **Measured, confounded, not quotable as capacity.** 23.6 acks/s, p99 2.8 s, against 223.6 acks/s on the small shard. Claim query 1.9 ms by EXPLAIN ANALYZE. Cold cache and other heavy jobs on the machine. |
| D | Races | **1,200 rounds × 1,000 concurrent claimers on one task = 1.2M claims, exactly 1 winner every round.** 0 double-applied submits. 9 of 9 race tests passed. |
| E | Chaos under load | **13 faults executed (14 scheduled) plus 104 SIGKILLs of the bucket mover; 0 acknowledged writes lost over 240,626 acks.** Clients recovered in 24 s or less, except one shard-0 kill (73 s, FINDING-304) and a deliberate 180 s Redpanda stop (186 s, 0 client errors). |
| F | Double labeling | **9.955% double-labeled** (95% CI 9.75 to 10.17%; target 10%). **1,587 of 1,587 disagreements (100%) reached the admin queue.** |
| G | Ingest | **40.8 files/s with 1 worker**, plateauing near 52 files/s with 2 to 4 workers (LocalStack and host bound). 0 messages dead-lettered. |

### Measured on the laptop vs projected for AWS

| Statement | Kind | Basis |
|---|---|---|
| One shard sustains about 320 acks/s at p99 < 300 ms | **Measured** | Experiment A rerun, `headline.json` `A_rerun_post_fix` |
| About 9,600 labelers per shard | **Derived from measured** | 320 acks/s × 30 s per action |
| At least 9,600 labelers per Aurora shard | **Projected** | An Aurora writer has more cores and RAM than the 8 Docker cores used here (`reports/stress-test.md`) |
| About 6 shards for 50,000 concurrent labelers | **Projected** | 9,600 each (`reports/stress-test.md`) |
| About 2 ingest workers (3 for headroom) for 10 TB/day of 2 MB images | **Projected** | 5M files/day ≈ 58 files/s against 40.8 files/s per worker; byte costs were not measured |
| Latency at petabyte-sized metadata | **Not known** | C is confounded; a quiet-machine rerun is needed |
| Aurora failover, Serverless v2 scaling, Karpenter, CloudFront signed URLs, AWS FIS chaos | **Not tested** | Needs an AWS staging environment |

### The biggest open items

1. Experiment C must be rerun on a quiet machine before its latency can be quoted.
2. The fixes for FINDING-304 and FINDING-305 are unit-tested only; they have not been checked live.
3. Nothing has run on AWS. The Terraform is a validated skeleton and the Aurora provisioner is a stub.
4. The frontends run on fake APIs; the backend lacks several endpoints they need, and there is no real authentication.

---

## 2. Architecture overview

### 2.1 Production target (AWS, one region)

From `docs/SPEC.md` ("Architecture" and "Database structure"). Each kind of data goes to a store built for that job, and each service owns its store.

| Data or function | Production store or service | Why (from the SPEC) |
|---|---|---|
| Media bytes (almost all of the 1 PB) | S3 keyed by SHA-256, versioning and Object Lock on, tiering by age; served by CloudFront with short-lived signed URLs and WAF | Never stored in a database |
| Asset catalog (hundreds of millions of rows) | DynamoDB keyed by asset hash | Huge, simple lookups |
| Tasks, leases, labels, reviews | Sharded Aurora PostgreSQL Serverless v2, split by asset through our own router | Needs transactions and constraints |
| Workers, ladder status, scores, bucket map | One identity Aurora PostgreSQL | One global record per person |
| Events between services | Kafka (MSK), fed by an outbox table in each database | Backbone that keeps stores in sync |
| Admin search and queues | OpenSearch built from events | Admin reads never touch the core databases |
| Hot cache | ElastiCache Redis | Speed only; can be rebuilt |
| Analytics and exports | S3 Parquet plus Athena | Heavy reads away from production |
| Audit log | S3 with Object Lock | Tamper-proof |
| Compute | FastAPI on EKS behind an ALB; HPA on request rate and CPU; Karpenter adds nodes; KEDA scales queue workers | Stateless services |
| Ingest | S3 Batch Operations or DataSync, SQS, ingest workers, MediaConvert HLS renditions | |
| Operations | Terraform, OpenTelemetry, audit log | |

Several SPEC items have **no code yet**. A grep of `corpus/` finds no read-replica routing, no HLS or MediaConvert step, no Parquet export and no OpenTelemetry. They are listed in section 17.

### 2.2 Local stand-ins

Everything runs on one laptop with each AWS service replaced by a local stand-in (`deploy/compose.yaml`, `docs/SPEC.md` "Running everything locally").

| Production (AWS) | Local stand-in | Container and host port (`deploy/compose.yaml`, `docs/contracts/coexistence.md`) |
|---|---|---|
| Aurora shard clusters | Postgres 16 containers, 1 to 8 | `cpx-shard-0` on 16540; `cpx-shard-1..3` on 16541 to 16543 come from compose profile `four` (4-shard stacks) or, in a one-shard start such as experiment B, from the rebalancer's `LocalDockerProvisioner`, which also creates `cpx-shard-4..7` on 16544 to 16547 on demand |
| Identity Aurora | Postgres 16 | `cpx-identity` on 16530 |
| (tests only) | RAM-backed Postgres, `fsync` off | `cpx-testpg` on 16531 (decision #19) |
| S3, SQS, DynamoDB | LocalStack 3.8 | `cpx-localstack` on 16566 |
| MSK (Kafka) | Redpanda v24.2.7 | `cpx-redpanda` on 16092 (host), 16093 (k3d pods), 16644 (admin) |
| OpenSearch | OpenSearch 2.17.1 | `cpx-opensearch` on 16920 |
| ElastiCache | Redis 7 | `cpx-redis` on 16379 |
| MediaConvert | ffmpeg / ffprobe | run as subprocesses by `corpus/ingest/media.py` |
| EKS + HPA + Karpenter | k3d cluster `cpx` with metrics-server, HPA and KEDA 2.16.1 | API server 16443, Traefik ingress 16880 (`deploy/k3d/k3d-up.sh`) |
| AWS FIS | Toxiproxy plus scripted container kills | `cpx-toxiproxy`, API on 16474, shard proxies 16640 to 16648 |
| API, workers, rebalancer | The same Python code | API pods in k3d, or host-run uvicorn on 16800 to 16819 |

Every container is named `cpx-*` and carries the label `com.corpusplat=1`, and cleanup only ever uses `docker compose -p corpusplat down -v` or a label filter, because other agents share the machine (`docs/contracts/coexistence.md`).

### 2.3 Architecture diagram

```mermaid
flowchart LR
  subgraph Clients
    LAB["Labeler PWA (web/labeler)"]
    ADM["Admin dashboard (web/admin)"]
  end
  subgraph Compute["k3d locally / EKS in prod"]
    API["FastAPI pods (corpus/api)<br/>HPA 1..8 on CPU"]
    SWP["Sweeper (corpus.cli sweeper)"]
    LAD["Ladder + sagas (corpus.cli ladder)"]
    REL["Outbox relay (corpus.cli relay)"]
    REB["Rebalancer (corpus.cli rebalancer)"]
    ING["Ingest worker (corpus.cli ingest)"]
    CON["Consumers: admin read model, audit, metrics (python -m corpus.events consume)"]
  end
  subgraph Data
    ID[("Identity Postgres<br/>workers, bucket_shard_map, sagas")]
    S0[("Shard 0 Postgres")]
    S1[("Shard 1..N Postgres")]
    RD[("Redis<br/>status cache, lease cap, shard load")]
    K[("Redpanda / Kafka<br/>corpus.events")]
    OS[("OpenSearch<br/>cpx-disputes, cpx-tasks")]
    S3[("LocalStack S3 / SQS / DynamoDB")]
  end
  LAB -->|"/api/* proxied"| API
  ADM -->|"/api/* proxied"| API
  API --> ID
  API --> S0
  API --> S1
  API --> RD
  SWP --> S0
  SWP --> S1
  REL -->|"read outbox"| S0
  REL -->|"read outbox"| S1
  REL -->|"publish"| K
  K --> LAD
  K --> CON
  LAD --> ID
  LAD -->|"queue rechecks"| S0
  LAD -->|"queue rechecks"| S1
  CON --> OS
  CON --> S3
  REB --> ID
  REB -->|"copy / fence / clean"| S0
  REB -->|"copy / fence / clean"| S1
  REB -->|"docker run new shard"| S1
  REB --> RD
  ING --> S3
  ING -->|"assets + label task"| S0
```

### 2.4 Processes

| Process | Entry point | What it does |
|---|---|---|
| API | `uvicorn corpus.api.app:create_app --factory` (`deploy/api.Dockerfile`), or `python -m corpus.api --port 16800` (`corpus/api/__main__.py`) | Serves the HTTP API |
| Sweeper | `python -m corpus.cli sweeper` (`corpus/cli.py`) | Returns expired leases to `queued` every second per shard |
| Ladder | `python -m corpus.cli ladder` | Runs the `identity-ladder` consumer and the recheck sagas; publishes `WorkerStatusChanged` |
| Relay | `python -m corpus.cli relay`, or `python -m corpus.events relay` | Publishes outbox rows to Kafka |
| Rebalancer | `python -m corpus.cli rebalancer`, or `python -m corpus.rebalancer run / move / status` | Watches shard pressure, splits, moves buckets |
| Ingest | `python -m corpus.cli ingest`, or `python -m corpus.ingest setup / synth / run` | Turns vendor files into assets and tasks |
| Consumers | `python -m corpus.events consume admin / audit / metrics`, `dlq-replay --group G` | Read model, audit log, metrics, DLQ replay |
| Bootstrap | `python -m corpus.cli bootstrap --shards N` | Applies schemas, initialises routing, creates the demo project |

All composition happens in `corpus/api/app.py` (`build_services`, `build_engine_stack`) and `corpus/cli.py`, following `docs/contracts/wiring.md`.

---

## 3. Data model and sharding

### 3.1 Two kinds of database

`docs/contracts/schema.sql` has two parts, applied by `corpus/common/migrate.py` (`apply_shard`, `apply_identity`; the migrator turns `CREATE TRIGGER` into `CREATE OR REPLACE TRIGGER` so it can re-run).

**Shard schema (every shard).** Everything about an asset lives on the shard that owns the asset's bucket.

| Table | Holds | Notable rules |
|---|---|---|
| `owned_buckets` | Which buckets this shard owns, with `state` (`active`, `fenced`, `incoming`) and `epoch` | The write-permission truth. Every write checks it. |
| `assets` | Hash, S3 key, renditions (`thumb`, and `work` = the 1280 px WebP for images, decision #55), project, bucket, size, dimensions, `gold_answer`, `gold_flagged` (an admin ruled the gold answer wrong; no longer handed out, decision #54) | `UNIQUE (project_id, sha256)` makes ingest idempotent |
| `tasks` | Kind, state, parent, `lease_version`, `leased_by`, `lease_expires_at`, `excluded_workers`, `priority`, `assigned_worker`, generated column `pool` | CHECKs tie `state='leased'` to lease columns, require a parent for non-label/gold kinds, and tie `kind='gold'` to `assigned_worker`. A trigger enforces the transition table. |
| `task_transitions` | Allowed `(from_state, to_state)` pairs | Read by the `tasks_transition` trigger |
| `leases` | Lease history `(task_id, lease_version)` | Append-only |
| `label_versions` | The label payload, schema id and version, the fencing token used, idempotency key | Append-only; `task_id UNIQUE` (one accepted label per task) |
| `reviews` | A reviewer's decision on a label (`approve`, `reject`, `fix`; `outcome` approve/reject for a minor/major fix) | Append-only; `CHECK (reviewer_id <> labeler_id)`; `review_task_id UNIQUE` |
| `label_corrections` | A reviewer's corrected payload for a label (review decision `fix`), with the comparer score against the original | Append-only; `review_id UNIQUE`; same bucket as the reviewed task (checker I2/I6, decision #49) |
| `task_skips` | A worker's skip of a task (reason, lease version); the worker is also in the task's `excluded_workers`; `assets.broken_flagged` after three `image_broken` skips (decision #74) | Append-only; `UNIQUE (task_id, worker_id)` |
| `consensus_pairs` | The two blind labels, score, `agreed`, comparer name and version | Append-only; `CHECK (first_worker_id <> second_worker_id)` |
| `disputes` | Items for the admin: kind, `ref_id`, `project_id`, open or resolved, resolution, note, and Rapid Resolve bookkeeping (`choice`, `card_ref`, `decision_ms`, `mode`, `suggestion_shown`, `suggestion_accepted`, `reasons`, `features`, `bulk_id`; decisions #57, #64) | Unique index `disputes_one_open_per_task`; queue index `(project_id, kind, created_at) WHERE state='open'`; `disputes_resolved_idx (resolved_at, dispute_id) WHERE state='resolved'` (keyset list), `disputes_ref_idx (ref_id)` (a card's key), `disputes_bulk_idx (bulk_id)`; `project_id` filled by trigger when a writer omits it (decision #44) |
| `work_ledger` | Approved work for future payment, plus reversals | Append-only; `UNIQUE (task_id, entry_type)` (never approved twice) |
| `export_exclusions` | Labels pulled from exports | Append-only |
| `idempotency_keys` | Stored responses keyed by `(worker_id, bucket, key)` | Append-only; bucketed so it moves with its data |
| `outbox` | Events waiting for the relay | Only `published_at` is ever updated |

Every bucketed table has a `bucket` column and a `mod_seq` set by trigger from the shard-local sequence `corpus_mod_seq` on every insert and update. Append-only tables reject UPDATE and DELETE with SQLSTATE `P0001` unless the transaction has run `SET LOCAL corpus.maintenance = 'on'`, which only the rebalancer does (`corpus/common/db.py` `maintenance()`).

**Identity schema (one global database).**

| Table | Holds |
|---|---|
| `shards` | Shard id, DSN, state (`provisioning`, `active`, `draining`, `retired`) |
| `bucket_shard_map` | 4,096 rows: bucket → shard, with `epoch` |
| `routing_version` | One row; bumped on every bucket move |
| `bucket_migrations` | Rebalancer saga state; one live migration per bucket (unique partial index) |
| `projects` | Schema id and version, `double_label_rate`, `spot_check_rate` (the review rate), `trial_size`, comparer and params, `lease_seconds`; since the UI stage also `classes` (id, EN/ES label, color), `instructions_md`, `multi_label`, `status` (draft/active/archived), `config_version`, `updated_at`, `class_examples`, `vendor` (decision #42) |
| `workers` | Status, `status_version`, `flagged`, `trial_passes`, `checks_passed`, `checks_failed`, country (`US`, `MX`, `CO`, `OTHER`), `timezone` (IANA, nullable) |
| `reviewer_stats` | Per reviewer: admin calls on their rejects and major fixes, upheld, overturned (decision #45); written by the ladder consumer from `DisputeResolved` (decision #63) |
| `worker_feedback` | What a labeler sees as feedback: one row per (worker, task), outcome, severity, rank; filled by the ladder consumer; never a reviewer id or a gold answer (decision #75) |
| `admin_audits` | The blind second-admin sample of Rapid Resolve decisions: both admins' choices, agreed, settled; the row is opened by the ladder consumer from `DisputeResolved` (decision #61) |
| `score_events` | Append-style log of every ladder fact (`gold_pass`, `gold_fail`, `gold_overturned` (decision #54), `check_pass`, `check_fail`, `recheck_pass`, `recheck_fail`, `status_change`, `reviewer_upheld` / `reviewer_overturned` (decision #63)); `UNIQUE (source_event_id, worker_id, kind)` makes consumption idempotent |
| `worker_task_index` | Read model of who labeled what (from `LabelSubmitted`) |
| `sagas` | Probation and cut-off recheck sagas with per-shard cursors |
| `consumed_events` | Dedupe table for identity-side consumers that do not write `score_events` |

### 3.2 Buckets

- An asset's bucket is the first 12 bits of its SHA-256: `bucket_of(sha256_hex) = int(sha256_hex[:3], 16)`, giving 0 to 4095. It is implemented once, in `corpus/common/ids.py`, and validates that the input is exactly 64 lowercase hex characters (FINDING-100, decision #22).
- Every row of an asset (the asset, its tasks, labels, reviews, pairs, disputes, ledger rows, idempotency keys and outbox events) carries that bucket. So a label, its double label, its review and its dispute are always on the same shard, and all follow-up work is a single-shard transaction.
- Public references encode the bucket, so the API can route without a lookup: `task_ref = "t" + f"{bucket:03x}" + task_id.hex` (36 characters) and `dispute_ref = "d" + ...`. `parse_task_ref` and `parse_dispute_ref` accept only the exact form (regex `[td][0-9a-f]{35}`).
- Starting layout: one shard with all 4,096 buckets (production and the self-scaling demo). Tests use 4 shards with `bucket % 4` (`corpus/common/migrate.py` `init_routing`, `corpus/common/testing.py` `temp_cluster`).

### 3.3 Two kinds of truth: `bucket_shard_map` and `owned_buckets`

| | Lives in | Answers | Used by |
|---|---|---|---|
| `bucket_shard_map` + `routing_version` | Identity | "Where should I send this bucket's request?" | The router's cache |
| `owned_buckets` | Each shard | "May I write this bucket here, right now?" | Every write transaction |

Every write transaction that touches a bucketed row first runs `SELECT state, epoch FROM owned_buckets WHERE bucket = $1 FOR SHARE` and raises `WrongShard` unless the state is `active` (`corpus/common/db.py` `assert_bucket_active`, `bucket_tx`). The rebalancer fences a bucket by updating the same row, which takes a lock that conflicts with `FOR SHARE`, so the fence waits for every in-flight writer and then blocks new ones. This is what makes a stale router safe: it may send a write to the wrong shard, but that write fails with `WrongShard` instead of landing.

Reads have a weaker check (FINDING-251, decision #31): `bucket_read()` opens a read-only REPEATABLE READ transaction and calls `assert_bucket_readable`, which accepts `active` or `fenced` and raises `WrongShard` for a missing or `incoming` bucket. The check and the read share one snapshot, so a cleanup cannot slip between them.

### 3.4 The router

`corpus/core/routing/router.py` (`ShardRouter`).

- **Cache.** It holds `bucket_shard_map`, the list of active shards and `routing_version`, read together in one REPEATABLE READ identity snapshot. A background loop polls `routing_version` every second (`ROUTING_POLL_S = 1.0`) and reloads the map when it changes. A forced refresh also reloads the shard DSN list (`Pools.reload_shards`). If identity is down, the router keeps serving from the cached map.
- **`with_bucket(bucket, fn)`** is the one way to run bucket-scoped work. It resolves the shard, gets that shard's pool, and calls `fn(pool, shard_id)` while tracking in-flight count and latency.
- **`with_shard(shard_id, fn)`** runs shard-scoped work (claims, sweeps) with load tracking and error mapping but no `WrongShard` retry.
- **Error mapping (`map_db_error`).** Connection-type errors (`OSError`, timeouts, `PostgresConnectionError`, `CannotConnectNowError`, `TooManyConnectionsError`, `AdminShutdownError`, `CrashShutdownError`) become `Unavailable`; SQLSTATE `P0002` (illegal transition) becomes `InvalidState`; `UniqueViolationError` passes through unchanged because the idempotency retry needs it. It does **not** yet use the broader `is_connection_death` classifier added for FINDING-305 (see section 15).
- **Claim order.** `claim_order()` sorts active shards by a per-process load score: `EWMA of in-flight requests + p95 latency (seconds) × 100 + shard pressure`, where shard pressure is the float the rebalancer publishes in Redis key `{prefix}shardload:{shard}`. Shards are shuffled first, so ties break randomly.
- **Stats publishing.** Every second, each process writes its per-shard stats to the Redis hash `{prefix}apistats:{shard}:{proc}` (TTL 10 s: `p95_ms`, `inflight`, `inflight_ewma`, `count_10s`, `errors_10s`, `ts`, `proc`). For one release it also writes the old shared hash `{prefix}apistats:{shard}`. The rebalancer aggregates these (FINDING-301).

### 3.5 How a `WrongShard` retry works

```mermaid
sequenceDiagram
  participant C as Caller (engine / review / ladder)
  participant R as ShardRouter.with_bucket
  participant ID as Identity DB
  participant S as Shard (old owner)
  participant T as Shard (new owner)
  C->>R: with_bucket(b, fn)
  R->>S: fn: BEGIN, SELECT owned_buckets FOR SHARE
  S-->>R: state is fenced or missing, so WrongShard
  R->>R: sleep 20-200 ms (jitter)
  R->>ID: refresh(force=True): routing_version + bucket_shard_map
  R->>T: fn again, same idempotency key
  T-->>R: state is active, so the write commits
  R-->>C: result
```

The exact loop (`with_bucket`):

1. Attempt 0 runs immediately against the cached shard.
2. On `WrongShard`, it sleeps a random 20 to 200 ms, forces a map refresh, and tries again with the same request (so the same idempotency key).
3. It keeps going until **both** at least `WRONG_SHARD_MAX_RETRIES = 5` retries have been made **and** a 7-second deadline (`WRONG_SHARD_RETRY_BUDGET_S = 7.0`) has passed. Decision #17 set the 7 s deadline because a fence may last up to 5 s.
4. When it gives up it raises `Unavailable` (HTTP 503 with `Retry-After: 1`). `WrongShard` is never shown to clients; if one escapes anyway, the API turns it into a 503 too (`corpus/api/app.py`).

Note: `behavior.md` §0 still says "up to 5 times", and the router's own module docstring says the same. The code uses the 7 s deadline with a minimum of 5 retries (`corpus/common/config.py`). The code is authoritative.

### 3.6 Connection pools

`corpus/common/db.py` `Pools` holds one identity pool and lazily creates one pool per shard from the DSNs in `identity.shards` (states `active` and `draining`). `CORPUS_DSN_HOST_MAP` rewrites hosts for processes that see the shards under another name (k3d pods use `host.k3d.internal`). Shard pool creation is serialised behind one `asyncio.Lock`; the FINDING-304 fix works around this in readiness probes, and a per-shard lock is a recommended follow-up (`handoff/fix-304-305.md`). Pool size defaults: `CORPUS_POOL_MIN=1`, `CORPUS_POOL_MAX=10`, command timeout 30 s.

---

## 4. Task engine

`corpus/core/tasks/engine.py` (`PgTaskEngine`), `corpus/core/tasks/gold.py` (`GoldAllocator`), `corpus/core/tasks/schemas.py`. Contract: `docs/contracts/behavior.md` §2 to §4.

### 4.1 Task kinds and pools

| Kind | Meaning | Claim pool (generated column `tasks.pool`) |
|---|---|---|
| `label` | First labeling of an asset | `label` |
| `double_label` | Blind second labeling of a sampled label | `label` |
| `gold` | Trial task scored against `assets.gold_answer`; created per trial worker | `gold` |
| `review` | Spot-check review of a label | `review` |
| `recheck` | Probation or cut-off re-review of an approved label | `review` |

### 4.2 The state machine

The database enforces it. The `tasks_transition` trigger (`corpus_check_task_transition` in `schema.sql`) raises SQLSTATE `P0002` for any state change not listed in `task_transitions`, for a re-lease that is not in the table, for a decreasing `lease_version`, or for a change to `bucket`, `asset_id` or `kind`. The trigger is bypassed only in maintenance mode. The diagram below is drawn from the `task_transitions` rows.

```mermaid
stateDiagram-v2
  [*] --> queued
  queued --> leased: claim
  queued --> cancelled
  leased --> queued: expiry sweep or release
  leased --> leased: re-lease (allowed, unused in v0)
  leased --> submitted: submit or decide
  leased --> cancelled
  submitted --> approved
  submitted --> in_review: sampled for spot check, or probation
  submitted --> in_consensus: sampled for double label
  submitted --> disputed: gold failed or double label disagreed
  submitted --> rejected
  in_review --> approved: review approve
  in_review --> disputed: review reject
  in_review --> cancelled
  in_consensus --> approved: pair agreed
  in_consensus --> disputed: pair disagreed
  in_consensus --> cancelled
  disputed --> approved: admin approve
  disputed --> rejected: admin reject
  approved --> recheck_pending: probation or cut-off saga
  recheck_pending --> approved: recheck approve
  recheck_pending --> disputed: recheck reject
  approved --> [*]
  rejected --> [*]
  cancelled --> [*]
```

Notes:
- The schema comment says "any non-terminal → cancelled (admin / ops only)", but the table only allows `cancelled` from `queued`, `leased`, `in_review` and `in_consensus`. No code path cancels a task today (`grep` finds `cancelled` only in a warning comment in `engine.py`).
- A review or recheck task's own state goes `leased → submitted → approved` in one transaction whatever the decision; the decision itself lives in `reviews` (`corpus/core/review/service.py`).

### 4.3 Who may claim what

`claim_pool()` in `engine.py` implements the permission matrix of `behavior.md` §2:

| Worker status | `role=labeler` | `role=reviewer` | May submit |
|---|---|---|---|
| `trial` | `gold` pool only | refused | yes |
| `trial_failed` | refused (403) | refused | no |
| `standard`, `flagged` | `label` pool | refused | yes |
| `probation` | `label` pool | refused | yes (every new label is reviewed) |
| `reviewer` | `label` pool | `review` pool | yes |
| `cut_off` | refused (403) | refused | no |

### 4.4 Claim

`PgTaskEngine.claim` → `_claim_any` → `_claim_on`:

1. Load the project (cached 30 s, `corpus/common/projects.py`) and the worker's status (Redis cache, section 6.2). Pick the pool. A `draft` project hands out no work and an `archived` one no labeling or gold work (review and recheck go on): the claim returns 204 after the permission check (decision #51).
2. Check the best-effort lease cap (4.8).
3. Walk shards in `claim_order()`. On each shard, in one transaction, run `_CLAIM_SQL`:
   ```sql
   SELECT t.* FROM tasks t
    WHERE t.project_id = $1 AND t.pool = $2 AND t.state = 'queued'
      AND NOT ($3 = ANY(t.excluded_workers))
      AND t.task_id <> ALL($4::uuid[])
      AND EXISTS (SELECT 1 FROM owned_buckets ob WHERE ob.bucket = t.bucket AND ob.state = 'active')
    ORDER BY t.priority DESC, t.created_at
    FOR UPDATE OF t SKIP LOCKED LIMIT 1
   ```
   `SKIP LOCKED` means concurrent claimers never wait on each other's candidate rows. `LIMIT 1` locks only the row actually leased (decision #20; the original `LIMIT 8` gave spurious 204s under contention, FINDING-001/101). The gold variant filters on `assigned_worker = worker`.
4. Re-check the candidate's bucket with `assert_bucket_active` (`FOR SHARE`). If the bucket was fenced in between, add the task to the skip list and try again (up to 4 candidates per shard).
5. Lease it: `state='leased'`, `lease_version = lease_version + 1`, `leased_by`, `lease_expires_at = now() + lease_seconds` (database clock); insert a `leases` row; emit `TaskLeased` to the outbox. All in the same transaction.
6. Every lease carries `project` (a `ProjectBrief`: name, classes with EN/ES labels and colors, instructions, `multi_label`, `config_version`, class examples, `fix_allowed`; decision #46). For `review`/`recheck` leases, attach `label_under_review` = the parent label's **payload only**, always as a JSON object. The labeler's identity is never sent. `double_label` leases never include the first label (blind).
7. If no shard has a task, return `None` (HTTP 204). An unavailable shard is skipped; only if every shard is unreachable does the claim raise `Unavailable`.
8. For a `trial` worker with nothing queued, `GoldAllocator.allocate` creates gold tasks and the claim retries once.

**Gold allocation** (`corpus/core/tasks/gold.py`, `behavior.md` §3a). It fans out to every shard to find gold tasks the worker already has and the project's gold assets, orders the remaining assets by `sha256(worker_id.bytes + asset_id.bytes)` (deterministic, different per worker), and inserts `trial_size - had` gold tasks with `ON CONFLICT DO NOTHING` on `tasks_gold_once (assigned_worker, asset_id)`. Gold assets with `gold_flagged` are skipped, a worker's still-queued task on one does not count (a replacement is allocated) and the gold claim never hands it out (decision #54). So concurrent calls converge and nobody sees the same gold asset twice. If the project has fewer gold assets than `trial_size`, it logs a warning and the claim returns 204. If any shard is unreachable it raises `Unavailable`, because it cannot count safely.

### 4.5 Leases and fencing tokens

- `tasks.lease_version` is a fencing token. It increases on every lease grant (and the trigger forbids it decreasing). The client gets it as `lease_token`.
- A submit must present the token of the current lease. A worker whose lease expired and was re-granted to someone else holds an old token and gets `LEASE_MISMATCH`.
- Expiry uses the database clock (`lease_expires_at < now()`), never a client or pod clock.
- The **sweeper** (`sweep_expired`, `sweep_forever`, run by `python -m corpus.cli sweeper`) returns expired leases to `queued` every second per shard, in batches of up to 1,000, with `FOR UPDATE SKIP LOCKED`, an `owned_buckets FOR SHARE` check for every bucket it touches, and a `LeaseExpired` event for each.
- **Release** (`release`) gives a lease back early. It is idempotent (operation `release`), requires a matching token, sets the task to `queued`, and emits `LeaseExpired` (there is no `LeaseReleased` event in `events.json`; decision #15). It returns whether the call was a replay so the API can set `Idempotent-Replay` (FINDING-203, decision #26).
- **Skip** (UI stage step 8, decisions #74). `release` with `skip: true` also appends the worker to `excluded_workers`, records a `task_skips` row (reason `cant_see`, `not_sure`, `image_broken`, `other`) and emits `TaskSkipped` next to `LeaseExpired`; a skipped task never comes back to that worker. Gold (trial) tasks cannot be skipped. Three `image_broken` skips by different workers flag the asset (`assets.broken_flagged`, event `AssetBrokenFlagged`; it is still handed out). The asset row is locked before counting.
- **Late submit** (decision #72). A submit with a lease that expired is still accepted when the task is `queued` (or still `leased` to this worker, expired), `lease_version` still equals the presented token, the last `leases` row is this worker's and ended at most 30 minutes ago, and the worker did not skip it. The engine re-leases (`lease_version + 1`, a `leases` row, `TaskLeased`) and submits in the same transaction; the label keeps the presented token, `SubmitResult.late` is true. Any claim by someone else bumped the version first, so the old token fails with `LEASE_MISMATCH`; older than 30 minutes is `LEASE_EXPIRED` / `INVALID_STATE`. Races against the sweeper and a re-claimer are tested (`corpus/core/tasks/tests/test_skip_late.py`).

### 4.6 Submit

`PgTaskEngine.submit` → `_submit_tx`, for kinds `label`, `double_label` and `gold`. One transaction on the owning shard, run through `router.with_bucket`, wrapped in `idem.run_idempotent` and `rerun_on_status_change`.

| Step | Code | Failure |
|---|---|---|
| Validate key and request encoding before any I/O | `_request_hash` | Empty, >255 chars or NUL in key, or unencodable request (e.g. 2^70) → 422 `INVALID_PAYLOAD` |
| Token range check | `-2**63 <= lease_token < 2**63` | `LEASE_MISMATCH` |
| Read worker status (every attempt) | `StatusGuard.read()` | — |
| Idempotency lookup on `(worker_id, bucket, key)` | `idem.lookup` | Same hash → replay; different hash → 409 `IDEMPOTENCY_CONFLICT` |
| Ownership check | `assert_bucket_active` | `WrongShard` → router retry |
| Lock the task row | `SELECT ... FOR UPDATE` | — |
| Idempotency lookup **again** | `idem.lookup` | A same-key request that committed while we waited for the lock is replayed, not reported as `INVALID_STATE` |
| Task exists and bucket matches | | 404 `NOT_FOUND` |
| Kind is submittable | | 409 `INVALID_STATE` (reviews go through `/decide`) |
| `state = 'leased'` | | 409 `INVALID_STATE` |
| `leased_by` and token match | | 409 `LEASE_MISMATCH` |
| Not expired (DB `now()`) | | 409 `LEASE_EXPIRED` |
| Worker not in `excluded_workers` | | 403 `WORKER_NOT_ALLOWED` |
| Status not `trial_failed` / `cut_off` | | 403 `WORKER_NOT_ALLOWED` |
| Schema id/version equal the project's, payload valid | `validate_payload` | 422 `INVALID_PAYLOAD` |
| Insert `label_versions`; task → `submitted` | | — |
| Decide the follow-up (4.7) | `_after_gold`, `_after_label`, `_after_double` | — |
| Emit `LabelSubmitted` | `outbox.emit` | — |
| Re-confirm status if the read is older than 5 s | `StatusGuard.confirm()` | Status changed → rollback and re-run (up to 3 times, then 503) |
| Store the idempotency row with the response | `idem.store` | A concurrent same-key insert hits the PK → rollback → `run_idempotent` retries once and replays |

**Payload schemas** (`corpus/core/tasks/schemas.py`, all version 1, JSON Schema draft 2020-12 plus storability checks):

| `schema_id` | Shape | Rules |
|---|---|---|
| `bbox` | `{"boxes":[{"x","y","w","h","cls"}]}` | Pixels, origin top-left; x, y ≥ 0; w, h > 0; coordinates ≤ 1,000,000; 0 to 1,000 boxes; no extra keys |
| `classify` | `{"cls": "..."}` | One non-empty class string |
| `segment` | `{"segments":[{"start_ms","end_ms","label"}]}` | Integer ms; end > start; 0 to 1,000 segments |
| `freeform` | `{"text": "..."}` | ≤ 10,000 characters |

Every payload is also rejected if it contains NUL, NaN or ±Infinity, an integer beyond ±2^53, or nesting deeper than 32 levels (`check_storable`), because those cannot be stored in jsonb or hashed.

### 4.7 Follow-ups after a submit

All decisions are deterministic functions of the new `label_id`, so a retry or replay reaches the same outcome (`corpus/common/ids.py` `unit_hash`).

| Submitted kind | Rule | Result |
|---|---|---|
| `gold` | Compare with `assets.gold_answer` using the project comparer | Pass → task `approved`, `GoldScored{passed:true}`. Fail → task `disputed`, `gold_failed` dispute, `GoldScored{passed:false}` and `DisputeOpened`. **Gold work never enters the ledger.** |
| `label` | `u = unit_hash(label_id)`; if `u < double_label_rate` (default 0.10) | Create a `double_label` child (labeler excluded, priority +10), task → `in_consensus`, `DoubleLabelRequested` |
| `label` | else if status is `probation`, or `u2 = unit_hash(label_id + b"spot") < spot_check_rate` (default 0.10) | Create a `review` child (labeler excluded, priority +5), task → `in_review` |
| `label` | otherwise | Task → `approved`, `work_ledger(approved)`, `WorkApproved` |
| `double_label` | Lock the parent, load the first label, refuse if the same worker, compare | Insert `consensus_pairs` and emit `ConsensusCompared` (5.3) |

Every child task emits `TaskCreated` (decision #15).

### 4.8 The lease cap (best effort)

A worker may hold at most `MAX_ACTIVE_LEASES = 3` leases (`corpus/common/config.py`). The engine keeps a Redis sorted set `{prefix}leases:{worker}` (member = `task_ref`, score = expiry). On each claim it prunes expired members; at the cap, it verifies each member against its shard with an ownership-checked read (`bucket_read`, the FINDING-002 fix) and drops stale ones before refusing with 429 `TOO_MANY_LEASES`. Submit, release and the sweeper remove members. If Redis is down the cap is skipped. Decision #7 makes this best effort, not a correctness property.

### 4.9 Idempotency keys

`corpus/common/idem.py`.
- `request_hash(op, target, body)` is a SHA-256 of canonical JSON (sorted keys) of `{op, target, body}`.
- Keys are scoped per `(worker_id, bucket, key)` (decision #16). An earlier PK without the bucket meant the same key on two shards could collide when a bucket moved, so a migration could never verify.
- The stored response is written in the **same transaction** as the effect, so a key is recorded if and only if the effect committed.
- Replays return the stored response body and the API adds `Idempotent-Replay: true`.
- `run_idempotent` handles two concurrent requests with the same key: both miss the lookup, the second one's `store()` hits the primary key, its transaction rolls back, and it retries once, finding the stored row.
- The status check runs **after** the idempotency lookup, so a replay still works after a worker is cut off.

### 4.10 Status re-checks during retries (`StatusGuard`)

`corpus/common/status_guard.py`, added for FINDING-201 (decision #25). The ladder assumes a label can commit at most about 2 × TTL (10 s) after a status change. But a submit can spend up to 7 s in `WrongShard` retries plus fence waits. So:
- `StatusGuard.read()` runs at the start of **every** attempt inside `with_bucket`.
- `StatusGuard.confirm()` runs just before the idempotency store: if the read is older than 5 s (`STATUS_CACHE_TTL_S`) it re-reads, and if the status changed it raises `StatusChanged`, the transaction rolls back, and `rerun_on_status_change` runs the attempt again (up to 3 times, then 503 `UNAVAILABLE`).

The task engine and the review service both use it.

### 4.11 The transactional outbox

`corpus/common/outbox.py` `emit()` is the only way to write an event. It inserts into the shard's `outbox` table inside the caller's transaction, so an event exists if and only if the state change committed. The relay (section 8) publishes it later. Each event gets a random `event_id`; consumers dedupe on it.

### 4.12 Asset URLs

The engine returns raw S3 keys in `Lease.asset` (`thumb_url = renditions["thumb"]`, `media_url = s3_key`, `work_url = renditions["work"]` or the original when an asset has no work rendition, decision #55; boxes stay in original pixels). The API replaces any value that does not start with `http(s)://` with a presigned GET on bucket `{resource_prefix}-media` that lasts at least as long as the lease (`corpus/api/app.py` `presign_lease`, decision #50). An optional `engine.url_signer` hook can replace this.

---

## 5. Review, consensus and double labeling

### 5.1 The 10% blind sample

- The sample is drawn at submit time from `unit_hash(label_id.bytes)` against `projects.double_label_rate` (default 0.10, configurable per project). Because `label_id` is a random UUID, the sample is uniform and the decision is reproducible.
- The `double_label` child task excludes the first labeler (`excluded_workers`) and gets priority +10 so it is claimed soon.
- It is blind: the `double_label` lease never contains the first label.
- Both labels are on the same shard (same asset, same bucket), so the comparison happens inside the second submit's transaction.
- Measured in experiment F: 9.955% (95% CI 9.75 to 10.17%) over 77,970 labels.

### 5.2 The comparers

`corpus/core/consensus/comparers.py`. The registry is `get_comparer(name)`; the project names its comparer and parameters, merged over `DEFAULT_COMPARER_PARAMS` in `corpus/common/config.py`.

| Comparer | Version | Payload | Score | `agreed` |
|---|---|---|---|---|
| `bbox_iou` | 2 | `boxes` | Sum of matched IoU ÷ max(box counts); unmatched boxes count 0 | Same count per class, every box matched within its class, every matched IoU ≥ `iou_min` (default 0.9) |
| `segment_overlap` | 2 | `segments` | Same structure with temporal IoU | Same rule with `overlap_min` (default 0.8), keyed on `label` |
| `classify_exact` | 1 | `cls` (classify@1) | 1 or 0 | Exact, case-sensitive equality |
| `tags_jaccard` | 1 | `tags` (classify@2) | \|A∩B\| ÷ \|A∪B\| over the tag sets | score ≥ `jaccard_min` (default 0.8, per project) (decision #48) |
| `freeform_exact` | 1 | `text` | 1 or 0 | Equality after NFKC, casefold and whitespace collapse |

Properties:
- **Symmetric** bit for bit: both payloads are canonicalised and the pair is ordered before comparing.
- Identical payloads short-circuit to `(1.0, True)`.
- Malformed payloads raise `InvalidPayload` (422), never a raw exception.
- **Class-aware matching** (FINDING-204, decision #29). Boxes and segments are matched within their own class first, so a heavily overlapping box of a different class cannot "steal" a match. Leftover items are paired across classes for the score only. This bumped `bbox_iou` and `segment_overlap` to version 2.
- The pair row stores the comparer as `name@version`, e.g. `bbox_iou@2`.

The same comparer scores gold tasks: `compare(gold_answer, payload)`.

### 5.3 The double-label decision

In `_after_double` (`corpus/core/tasks/engine.py`):

| Outcome | Effects (one transaction) |
|---|---|
| Agreed | Parent `in_consensus → approved` + ledger row for the first labeler; this task `submitted → approved` + ledger row for the second labeler; `ConsensusCompared{agreed:true}` and 2 × `WorkApproved`. Both workers later get a `check_pass`. |
| Disagreed | Parent `in_consensus → disputed`; this task `submitted → disputed`; **each task gets its own dispute** of kind `consensus_disagreement` with `ref_id = pair_id`; `ConsensusCompared{agreed:false}` and 2 × `DisputeOpened`. No ledger rows. |
| Parent no longer `in_consensus` | The pair is still recorded and only this task is decided; a warning is logged. |

Experiment F: 1,587 of 1,587 disagreements opened a dispute on both tasks.

### 5.4 Spot-check review and recheck

`corpus/core/review/service.py` `PgReviewService.decide` (`behavior.md` §5). One shard transaction via `router.with_bucket` + `bucket_tx`, with the same "lookup, lock, lookup again" idempotency pattern as submit.

Checks, in order: reviewer status must be `reviewer`; task kind is `review` or `recheck`; state is `leased`; `leased_by` and token match; not expired; reviewer not excluded; parent is `in_review` (for review) or `recheck_pending` (for recheck); the parent label's worker is not the reviewer (backed by the `reviews` CHECK, mapped to 403).

| Decision | Review | Recheck |
|---|---|---|
| Approve | Parent `in_review → approved`, `work_ledger(approved)` (if none), `WorkApproved` | Parent `recheck_pending → approved`; no new ledger row (it was already paid) |
| Reject | Parent → `disputed`, dispute `review_rejected` (`ref_id = review_id`) | Parent → `disputed`, dispute `recheck_failed`, **plus** `export_exclusions(label, 'recheck_failed')` and a ledger `reversal` + `WorkReversed` if the work was paid |

Always: insert `reviews`, review task `leased → submitted → approved`, emit `ReviewRecorded`; on reject also `DisputeOpened`. The labeler's id is never in the response or an error message. **Rejected work is never reassigned automatically**; it waits for an admin.

**Fix (UI stage, decision #52).** `decision: "fix"` with `corrected_payload` (validated like a submit). `corpus/core/review/fix.py score_fix` compares the label with the correction using the project comparer: agreed = **minor** (the Approve row above: labeler paid, `check_pass` / `recheck_pass`), not agreed = **major** (the Reject row above: a dispute carrying the correction). The review row has `decision='fix'` and `outcome` approve/reject; the correction goes to `label_corrections`; a `LabelCorrected` event follows `ReviewRecorded` (which now carries `outcome` and `correction_id`). The result returns `correction_id`, `severity`, `score`. `POST /v1/reviews/{ref}/preview-fix` runs the same checks and the same scoring read-only, for the reviewer's live minor/major badge. Single-choice classification (`classify@1`, `fix_allowed` false) has no fix: a reject there names the correct class in `corrected_payload` (required when the project defines classes; decision #47), stored as the correction.

Inputs that cannot be stored are refused up front (FINDING-205, decision #28): a token outside 64-bit range, a NUL in `reason` (422), and the same Idempotency-Key checks as submit.

### 5.5 Disputes

| Dispute kind | Created by | `ref_id` |
|---|---|---|
| `consensus_disagreement` | Double-label submit that disagrees (one per task) | `pair_id` |
| `review_rejected` | Review reject | `review_id` |
| `recheck_failed` | Recheck reject | `review_id` |
| `gold_failed` | Gold submit that fails | none |

A unique partial index allows at most one open dispute per task.

### 5.6 Admin resolution

`PgAdminService.resolve` (`behavior.md` §6). Lock the dispute (must be `open`, else 409 `INVALID_STATE`) and its task (must be `disputed`).

| Resolution | Effects |
|---|---|
| Approve | Task → `approved`; `work_ledger(approved)` if none exists, **except gold** (decision #3, invariant I11); dispute resolved; `DisputeResolved` |
| Reject | Task → `rejected`; `export_exclusions(label, 'admin_rejected')`; ledger `reversal` if the work was paid; `DisputeResolved` (carries `labeler_id`, so the ladder can count a confirmed failure) |
| Accept correction (decision #53) | Only on a dispute whose review carries a correction (else 422). Task → `approved` with the reviewer's correction (the export uses it), `export_exclusions(label, 'correction_accepted')`, **no** ledger row (a paid task is reversed); the ladder counts a `check_fail` / `recheck_fail` |
| Approve + `gold_wrong` (decision #54) | Only on `gold_failed`. As Approve, plus `assets.gold_flagged`, `disputes.choice='gold_wrong'`; the ladder records `gold_overturned`: the fail counts as a pass and a worker whose only fail it was returns to `trial` (or `standard` if the passes now reach `trial_size`). Flagged gold is no longer allocated or claimed |

`DisputeResolved` also carries `reviewer_id`, `correction_id`, `gold_wrong` and `project_id` (for reviewer grading in step 7). Which payload an approved task exports is decided by `corpus/core/review/export_rule.py` (decision #56): the latest applied correction (minor fix or accepted), else the original unless excluded.

Details:
- After a recheck reject the exclusion row already exists (keyed on `label_id`), so an admin reject adds nothing new and an admin approve keeps the reversal (v0 behaviour, a question for the stakeholder).
- A plain admin approve of a `gold_failed` dispute leaves the worker `trial_failed`; `gold_wrong` is the path back (decision #54).
- An admin who is the labeler or the reviewer of the disputed work gets 403 `WORKER_NOT_ALLOWED` (decision #57; v0 auth is still a header, so "the admin" is the `X-Worker-Id`).

**Listing disputes.** `list_open_disputes` always scans every shard for open disputes in buckets the shard actively owns, merges by `(created_at, dispute_id)` and cuts to `limit` (max 1,000 at the API). The `opensearch` argument is accepted and ignored (decision #6). So `openapi.yaml`'s "from the OpenSearch read model" is not what the code does; the read model exists (section 8) but the API does not read it.

### 5.6a Decision cards and Rapid Resolve (UI stage step 6, decisions #57 to #66)

Code: `corpus/core/review/decisions.py` (`PgDecisionService`), `corpus/core/review/service.py` (`apply_resolution`), contract `behavior.md` §6a, `openapi.yaml`, examples `docs/contracts/decisions-examples.json`.

A **card** is one decision over the one or two disputes that belong together, all in one bucket, so a card is read and resolved in **one shard transaction**. `card_ref = c + bucket + COALESCE(ref_id, dispute_id)`: both disputes of a disagreement share the pair id, a review reject or recheck fail the review id, a gold fail its own id. Five types: disagreement, review_reject, major_fix (a review reject whose review has a correction), recheck_fail, gold_fail. Each offers at most four choices with a fixed key:

| Card | Choices (key) → resolution applied to each dispute |
|---|---|
| disagreement | A is right (1): A approve, B reject; B is right (2): the reverse; Both fine (3): both approve; Both wrong (4, note): both reject |
| review_reject | Uphold (R): reject; Overturn (A): approve |
| major_fix | Use correction (C): `accept_correction`; Keep original (A): approve; Both wrong (R, note): reject |
| recheck_fail | Uphold (R): reject; Overturn (A): approve |
| gold_fail | Fail stands (R): reject; Pass them (A): approve; Gold answer is wrong (G, note): approve + `gold_wrong` |

`GET /v1/admin/decisions` returns up to 20 ready cards (presigned work image for 15 minutes, every label, the comparer's `explain()` per-box picture, score, labeler card with status, agreement rate, open disputes and fails this week, reviewer upheld rate, a suggestion, the choices). It merges shard scans oldest first and skips cards held by another admin (Redis `dhold:{card_ref}`, 60 s, best effort) and cards about the caller's own work or review. `POST .../resolve` locks every dispute of the card in `dispute_id` order and resolves each through the same `apply_resolution` as the dispute route (all or none); a second resolve is 409, the same key replays, the admin being the labeler or reviewer is 403 (on the old route too; checker clause I4). `POST .../bulk` re-runs the queue's filter, refuses with 409 unless the count equals `expected_count` (at most 200), then resolves card by card with a key derived from the card. `GET /v1/admin/stats/resolve` has the median decision time, the open queue per type, suggestion acceptance, the admin agreement rate and the reviewers' upheld rates (flagged below 85 % over the last 100 calls). `GET /v1/admin/disputes/{ref}` returns the dispute with the same card, also when resolved; `?state=resolved` pages through resolved disputes by keyset.

Suggestions (`suggest(card)`, pure): a gold fail within 0.05 below the comparer threshold → "Pass them"; a review reject from a reviewer with at least 50 graded calls and 95 % upheld → "Uphold". They are hidden on every card whose `unit_hash(card_ref + "audit") < 5 %`. Rapid-mode decisions on such cards open an `admin_audits` row (ladder consumer); another admin sees the card blind with `audit: true` and answers with `audit: true`; the answer is only recorded. The ladder also turns each admin decision on a reviewer's reject into `reviewer_upheld` / `reviewer_overturned` (`reviewer_stats`). Measured: `GET /v1/admin/decisions` with 10,000 open disputes p95 45 ms (decision #62).

### 5.6b Progress, export and bulk dry run (UI stage steps 9 and 10, decisions #81 to #87)

**Progress** (`corpus/core/progress.py`, `GET /v1/admin/progress?project_id=&days=`): totals of work tasks (kind `label` or `double_label`) per state, non-gold assets, approval rate (approved ÷ approved + rejected), agreement rate (agreed pairs ÷ compared pairs), labels per UTC day (zero-filled) and the classes people disagree on most (from the newest 200 disagreeing pairs per project, through the comparers' `explain()`), grouped by vendor and then project. Each shard answers one snapshot grouped by bucket; a bucket is taken from the shard the router's map names, and a bucket mid-move is read alone through `router.with_bucket`; an unreadable shard is a 503. Cached 30 s. **The 53M-task timing was not done** (decision #82): the aggregate is a full scan, so the rollup or OpenSearch path is likely needed there and is deferred; `scripts/time_progress.py` gives the number in one command.

**Export** (`corpus/core/export.py`, `docs/contracts/export.md`): `POST /v1/admin/exports` starts a job for one project, `GET /v1/admin/exports/{id}` shows status, progress and, when done, a presigned download link (15 minutes). The job runs in the API process, beats a heartbeat (a job silent for 60 s shows as failed), reads each bucket in keyset pages through `router.with_bucket` + `bucket_read`, and streams a multipart upload to S3 (`exports/{project}/{job}.jsonl`). One line per approved work task, `export_version: 1`, the latest applied correction else the original (rule `pick_export`), no worker, reviewer or admin id. Checker clause I13 (`check_export`) verifies a file against the databases.

**Bulk and suggestions** (`corpus/core/review/decisions.py`): `POST /v1/admin/decisions/bulk` accepts `dry_run: true` (count, `capped`, first 6 cards; writes nothing; no key, note or count needed). The retried-bulk count only counts disputes in owned buckets, once. On every resolve the server stores what it would have suggested in `disputes.features.suggestion`, and `GET /v1/admin/stats/resolve` reports `suggestions_made`, `suggestions_matched` and accuracy (also on audited cards, where nobody saw the suggestion).

### 5.7 Admin flow end to end

```mermaid
sequenceDiagram
  participant L1 as Labeler 1
  participant L2 as Labeler 2
  participant API
  participant Sh as Owning shard
  participant K as Kafka
  participant Lad as Ladder
  participant A as Admin
  L1->>API: submit label (u < 0.10)
  API->>Sh: label to in_consensus, create double_label
  L2->>API: claim (blind) + submit
  API->>Sh: compare, they disagree: both tasks disputed, 2 disputes
  Sh-->>K: ConsensusCompared, 2x DisputeOpened (via relay)
  A->>API: GET /v1/admin/disputes (shard scan)
  A->>API: POST /v1/admin/disputes/{ref}/resolve (reject)
  API->>Sh: task rejected, export exclusion, reversal if paid
  Sh-->>K: DisputeResolved{reject, labeler_id}
  K-->>Lad: check_fail for that labeler, who goes to probation
```

---

## 6. Identity and the labeler ladder

Code: `corpus/identity/ladder.py` (`PgLadder`), `corpus/identity/sagas.py` (`SagaRunner`), `corpus/identity/cache.py` (`RedisStatusCache`). Contract: `behavior.md` §2 and §7, rulings in `docs/decisions.md` #9 to #13, #30, #33.

### 6.1 Statuses

| Status | Meaning | Can claim | Can submit |
|---|---|---|---|
| `trial` | New labeler; scored against gold answers | Own gold tasks only | yes |
| `trial_failed` | Failed a gold item | nothing | no |
| `standard` | Normal labeling with random spot checks | label, double_label | yes |
| `probation` | Failed a confirmed spot check; past work is being rechecked; every new label is reviewed | label, double_label | yes |
| `flagged` | Probation ended with no further bad labels; back to work, flag kept | label, double_label | yes |
| `reviewer` | Promoted; may also review and recheck | label, double_label, review, recheck | yes |
| `cut_off` | Multiple bad labels; all past work rechecked | nothing | no |

### 6.2 The status cache

`RedisStatusCache` (`corpus/identity/cache.py`) stores `{status, status_version, flagged}` under `{prefix}wstatus:{worker_id}` with a **5-second TTL**. A miss reads the identity database and sets the key. Any Redis error falls back to the database. The ladder deletes the key after every status change. Identity database errors are mapped through `map_db_error`, so an identity outage gives 503 rather than 500 (FINDING-202).

Because the cache can be up to 5 s stale, a worker who was just cut off can still get one label in. Two things cover this: `StatusGuard` (section 4.10) bounds the read-to-commit gap, and every saga starts scanning only after `not_before = status change + 2 × TTL` (10 s) and ends with a full verification pass.

### 6.3 The ladder

```mermaid
stateDiagram-v2
  [*] --> trial
  trial --> standard: trial_size gold passes (default 100), no fails
  trial --> trial_failed: any gold fail
  trial_failed --> trial: admin rules the only failed gold answer wrong (gold_wrong)
  standard --> reviewer: at least 200 checks and at most 1% failed, not flagged
  standard --> probation: confirmed spot-check failure
  reviewer --> probation: confirmed spot-check failure
  flagged --> probation: confirmed spot-check failure
  probation --> flagged: all rechecks done, 0 additional bad
  probation --> cut_off: at least 1 additional bad (2+ bad in total)
  cut_off --> [*]
  trial_failed --> [*]
```

How each fact is counted (`PgLadder.handle_event`):

| Event | Fact for the worker | Effect |
|---|---|---|
| `LabelSubmitted` | none | Upserts `worker_task_index` |
| `GoldScored{passed:true}` | `gold_pass` | `trial_passes + 1`; at `trial_size` (read from the project) → `standard` |
| `GoldScored{passed:false}` | `gold_fail` | → `trial_failed` |
| `ConsensusCompared{agreed:true}` | `check_pass` for **both** workers (one transaction each) | `checks_passed + 1`; promotion check |
| `ConsensusCompared{agreed:false}` | nothing yet | The admin decides |
| `ReviewRecorded{approve}` or a minor fix (`outcome: approve`) | `check_pass`, or `recheck_pass` if a recheck | The ladder switches on `outcome`, falling back to `decision` (decision #52) |
| `ReviewRecorded{reject}` or a major fix (`outcome: reject`) | nothing yet | Only an admin confirms a failure |
| `DisputeResolved{reject \| accept_correction}` on `review_rejected` or `consensus_disagreement` | `check_fail` | `checks_failed + 1`; from `standard`, `flagged` or `reviewer` → `probation` and start a `probation_recheck` saga |
| `DisputeResolved` on `recheck_failed` | `recheck_fail` (reject, accept_correction) or `recheck_pass` (approve) | Counted on the matching saga |
| `DisputeResolved{approve, gold_wrong}` on `gold_failed` | `gold_overturned` | The fail counts as a pass; with no other open fail `trial_passes` := effective passes and `trial_failed` → `trial` (or `standard` at `trial_size`). A fail that arrives after its overturn counts as a pass (decision #54) |
| `DisputeResolved` on `review_rejected` / `recheck_failed` with a `reviewer_id` (decision #63) | `reviewer_upheld` or `reviewer_overturned` (not a worker-status fact) | `reviewer_stats` calls / upheld / overturned bump in the same transaction; `uphold` / `use_correction` = upheld, `overturn` / `keep_original` / `both_wrong` = overturned |
| `DisputeResolved` with `mode = rapid` on an audit-sampled `card_ref` (decision #61) | — | `admin_audits` row opened (`ON CONFLICT (card_ref) DO NOTHING`) |
| `DisputeResolved{approve}` on a check dispute | nothing | §7 read literally: an admin approval is not a check pass |
| `WorkApproved` or `DisputeResolved{approve}` | maybe a late recheck | Ruling #13, below |

**Idempotent consumption.** Every fact runs in one identity transaction: lock the worker row, insert into `score_events` first with `ON CONFLICT (source_event_id, worker_id, kind) DO NOTHING`, and skip the fact if nothing was inserted. Replaying any event is a no-op. An event for an unknown worker is logged and skipped so it cannot poison the consumer.

**Status changes** (`_set_status`, `_after_status_change`): bump `status_version`, append a `status_change` score event, and after commit delete the Redis key and publish `WorkerStatusChanged` with a deterministic `event_id = uuid5(namespace, worker:status_version)`. Saga-driven changes use `source_event_id = uuid5(saga_id, "outcome")`. A publish failure is logged, not raised; `behavior.md` §7 accepts that a crash between commit and publish loses that event, because the database row is the truth and caches expire in 5 s.

**Publisher wiring.** `PgLadder` defaults to a no-op publisher. The ladder process (`corpus/cli.py` `cmd_ladder`) injects `KafkaPublisher.publish` (FINDING-102, decision #21). The ladder built inside the API (`corpus/api/app.py` `build_services`) still has no publisher; decision #21 says that is fine because the API's ladder only reads and creates workers. The integration suite runs the ladder consumer on the API's instance, which is why its `WorkerStatusChanged` test is still a strict xfail (section 13).

**Promotion** (`_promotable`): status `standard` or `flagged`, `flagged` false, at least `PROMOTION_MIN_CHECKS = 200` checks, and a fail rate at most `PROMOTION_MAX_FAIL_RATE = 0.01`. A worker who went through probation keeps `flagged = true`, so in practice only `standard` workers are promoted. Reviewers can fall back to `probation` on a confirmed failure. The numbers are config and a question for the stakeholder.

### 6.4 Probation and cut-off sagas

Both are resumable multi-step jobs stored in identity `sagas` (`corpus/identity/sagas.py`). The ladder process runs `run_sagas_once` every second.

```mermaid
stateDiagram-v2
  [*] --> scan: saga created, wait until not_before (status change + 10 s)
  scan --> scan: one page (200 labels) per unfinished shard per step
  scan --> verify: every shard cursor done
  verify --> verify: queued something new or routing_version changed
  verify --> waiting_results: clean pass under unchanged routing_version
  waiting_results --> outcome: passed + failed at least queued
  outcome --> waiting_results: probation-time labels still open, or rejection facts not yet applied
  outcome --> done
  done --> [*]
```

**Scan.** For each active shard, page through the worker's labels ordered by `(created_at, label_id)` with a per-shard cursor saved in `sagas.cursor`. For every label whose task is `approved` and not gold, in one single-shard transaction via `router.with_bucket` + `bucket_tx`:
- parent `approved → recheck_pending`;
- insert a `recheck` task with `excluded_workers = {worker}`, priority parent + 20, same bucket, asset and project;
- emit `TaskCreated` and `RecheckQueued`.

The recheck task id is deterministic: `uuid5(saga_id, parent_task_id)`. Together with the guard "parent is `approved` and that id does not exist yet" under the parent's row lock, this gives exactly-once queuing per (saga, task), even with two saga runners or a crash between the shard write and the cursor save.

Tasks still in review, consensus or dispute are left alone; their normal path already checks them.

**Verify.** A cursorless pass over every active shard, between two reads of `routing_version`. It queues anything missed and recomputes the exact `queued` count. It repeats until a pass finds nothing new under an unchanged `routing_version`. This catches labels in a bucket that moved into a shard whose cursor had already finished.

**Scope rules (rulings).**
- Probation scans only labels created up to `not_before` (#9). Later labels of a probation worker are all reviewed at submit.
- Gold labels are never rechecked (#11).
- Cut-off rechecks every non-gold label ever submitted, including ones probation just rechecked, under a new saga id (#12).

**Probation outcome** (`_probation_outcome`, FINDING-200 fix, decision #30). After all queued rechecks are decided, it also waits until:
- no probation-time label (non-gold, created at or after the saga's start) is still `submitted`, `in_review`, `in_consensus` or `disputed` on any shard (`probation_open_labels`, bracketed by `routing_version`); and
- every such label that ended `rejected` has its `check_fail` or `recheck_fail` fact in `score_events` (closes the outbox-to-consumer lag).

Then: `additional_bad = saga.failed + count(check_fail facts tagged probation_saga = this saga)` (ruling #10). If `additional_bad >= CUTOFF_MIN_ADDITIONAL_BAD = 1` (2 bad in total) → `cut_off` and a new `cutoff_recheck` saga; otherwise → `flagged` with `flagged = true`.

A `check_fail` arriving while the worker is on probation is tagged with the running probation saga only if the label's `created_at` (read through `bucket_read`, FINDING-251) is at or after the saga's start.

**Cut-off end** (`_cutoff_final`). After all results are in, one more cursorless pass; `done` only when it finds nothing new under an unchanged `routing_version`. Bad rechecks get an export exclusion and a ledger reversal at review time (section 5.4).

**Late approvals** (ruling #13, `_late_approval`). If a `WorkApproved` or `DisputeResolved{approve}` arrives for a `cut_off` worker whose latest cut-off saga is `done`, the ladder queues a recheck for that task under the saga's derived id (idempotent) and bumps `queued`, holding the saga row lock so it cannot race the final pass.

**Probation and double labeling** (decision #33). The submit logic checks the double-label sample before the probation review. So a probation worker's label sampled for double labeling goes to consensus, and if the blind second label agrees it is approved without a separate review. Decision #33 accepts this: blind agreement with an independent labeler counts as a check.

### 6.5 `worker_task_index`

An identity table `(worker_id, task_id, bucket, label_id, created_at, status)` built from `LabelSubmitted` events (`status`: the last known outcome, decision #76, used for the daily summary and the recent labels). The SPEC intended it as the source for a worker's history. In the code it is written by the ladder's own consumer (`PgLadder._index_label`), not by a separate `worker-task-index` consumer group as `behavior.md` §9 lists. The schema comment states it is **not authoritative** for rechecks; the sagas fan out to every shard by `worker_id` instead (index `label_versions_worker_idx`). It is a dashboard read model.

### 6.6 Throughput note

**Builder measurement** (`handoff/ladder-identity.md`): a saga advances one page of 200 labels per shard per second, so a worker with 1M labels needs about 20 minutes per shard scan.

### 6.7 Admin worker actions, reviewer flag and labeler feedback (UI stage steps 7 and 8, decisions #68 to #80)

Code: `corpus/identity/ladder.py` (`admin_set_status`, the feedback consumer), `corpus/identity/workers.py` (`PgWorkerService`), `corpus/core/tasks/gold.py` (`trial_capacity`), contract `openapi.yaml`, examples `docs/contracts/workers-feedback-examples.json`.

**Admin status actions.** `POST /v1/admin/workers/{id}/status {action, expected_status_version, note, clear_flag?, project_id?}` with an `Idempotency-Key`. One identity transaction (worker row, then sagas): an **`admin_override` fact** in `score_events` (admin id, note, action, from, to; keyed `uuid5(LADDER_NS, "admin:{admin}:{key}")`, so a retry replays), the usual `status_change` (reason `admin_override`), the worker update and the saga start; after commit the status cache is dropped and `WorkerStatusChanged` is published.

| Action | From → to | Also |
|---|---|---|
| `probation` | standard, flagged, reviewer → probation | starts `probation_recheck` (409 if one is already active) |
| `cut_off` | any but cut_off → cut_off | starts `cutoff_recheck` (409 if active) |
| `reinstate` | trial_failed → trial | `trial_passes` 0; needs `trial_size` unseen gold assets for the worker, else 409 `NOT_ENOUGH_GOLD`; the old trial no longer counts (`workers.trial_reset_seq`, `trial_reset_at`) |
| `reinstate` | cut_off → standard, flagged | exclusions, reversals and rejections stay; running sagas are not cancelled |
| `reinstate` | flagged → standard | flag cleared only with `clear_flag` |
| `promote` | standard, flagged → reviewer | bypasses the promotion thresholds |
| `demote` | reviewer → standard, flagged | the flag stops automatic re-promotion |

An admin cannot act on their own worker (403); a stale `expected_status_version` is 409; a same-key retry replays even after the status moved on. Invariant **I8** replays the `admin_override` fact (`_admin_override_ok`), counts gold facts only since the last trial reset (`score_events.seq`), and skips the "meets promotion" clause when the last change was an override.

**Worker reads.** `GET /v1/admin/workers` (keyset, filters status / country / flagged / q), `/{id}` (status, flag, trial passes and size, checks and fail %, reviewer upheld rate with the flag below 85 % over the last 100 calls, saga progress, recent labels, open disputes, `allowed_actions`), `/{id}/history` (facts, admin overrides with admin and note, saga milestones).

**Reviewer grading** is the step 6 mechanism (#63): `reviewer_stats` and one `reviewer_upheld` / `reviewer_overturned` fact per `DisputeResolved`; the `detail` of an overturned fact also keeps the task ref, the call (reject or fix) and the admin's note, which feed `GET /v1/workers/me/reviewer-calls` ("Calls changed by an admin").

**Labeler feedback.** The ladder consumer fills `worker_feedback` (one row per worker and task, an order-independent upsert with a `rank`, deduped in `consumed_events`) from `ReviewRecorded`, `LabelCorrected`, `DisputeResolved` and `GoldScored`. `GET /v1/workers/me/feedback` pages it, `POST .../feedback/seen` marks it read (`workers.feedback_seen_at`), `GET .../feedback/{task_ref}` is one single-shard read (original, correction, reason chips and note, admin note, project brief; 404 unless the caller is the labeler; never a reviewer id, never a gold answer). `GET /v1/workers/me` adds `trial_size`, `labels_today`, `approved_today`, `corrected_today` in the worker's own time zone (`workers.timezone`, set once with `POST /v1/workers/me/timezone`, IANA-validated) from `worker_task_index.status`.

**Local demo.** `corpus/localseed` adds a trial-failed worker (Fay) and a cut-off worker (Cal) next to Ana (probation) and Tom (trial), and gives `test` three reviewed labels (approved, minor-fixed, rejected then overturned by `admin`), so the labeler has feedback and the reviewer has a changed call.

---

## 7. The rebalancer

Code: `corpus/rebalancer/rebalancer.py` (`PgRebalancer`), `saga.py` (`Mover`), `copy.py`, `policy.py`, `provision.py`, `config.py`, `__main__.py`. Contract: `behavior.md` §8. Builder notes: `handoff/rebalancer.md`.

### 7.1 What it does

Every 5 seconds (`interval_s`) it:
1. Resumes live migrations (in-flight ones first, then `planned` ones busiest-first), at most `move_batch` per tick, `move_concurrency` in parallel, subject to the throttle.
2. Samples every shard, computes its pressure, and publishes it.
3. If no migration is live and the cooldown has passed, decides whether to split.

### 7.2 Pressure and the split policy

Pressure is the largest of five ratios (`policy.pressure`), each value ÷ capacity:

| Component | Source | Default capacity (`config.py`) |
|---|---|---|
| Transaction rate | Delta of `pg_stat_database` commits + rollbacks | `xact_capacity_tps = 2000` |
| Active backends | `pg_stat_activity` | `backend_capacity = 24` |
| API p95 | Aggregated `apistats` from Redis | `p95_target_ms = 250` |
| API in-flight | Sum over processes | `inflight_capacity = 48` |
| Database size | `pg_database_size` | `size_capacity_bytes = 200e9` |

API stats aggregation (FINDING-301): one `SCAN {prefix}apistats:*` per tick over the per-process hashes. For p95, only processes with `count_10s >= apistats_min_count` (20) count, which ignores the host sweeper; the merge is a count-weighted mean (`apistats_merge = weighted`) or the maximum. In-flight is the sum.

The rebalancer publishes `SET {prefix}shardload:{shard} <pressure> EX 30` (read by the router's claim order) and the hash `{prefix}shardstats:{shard}` with every component.

**Split rule** (`_maybe_split`):
- A shard is hot when its pressure exceeds `split_high = 0.8` continuously for `split_sustain_s = 30` s (`SustainTracker`).
- **Which shard** (`policy.choose_hot`, FINDING-303): among sustained shards whose pressure is within 10% of the hottest, prefer the one that owns the most buckets, then the largest database, then higher pressure, then lowest id. This exists because the router equalises load across shards, so raw pressure picks a near-random shard. Note: `_maybe_split` passes `bucket_counts` but not `db_bytes`, so the size tie-break is not active.
- **Target**: an active shard that owns zero buckets (left by a crash) if one exists; otherwise provision `shard-N` with the next free index, up to `max_shards = 8`.
- **Which buckets** (`policy.choose_buckets`): half the hot shard's buckets. `split_strategy = busiest_half` (default, the contract wording) takes the half with the most recent writes; `balanced` takes a snake partition so about half the load moves. Write heat comes from outbox `seq` deltas per bucket, decayed by 0.8 per tick.
- The chosen buckets are written as `planned` rows in `bucket_migrations`, ordered busiest first, so a restart resumes the split instead of deciding it again. One split runs at a time; `split_cooldown_s = 30` follows.

Merging shards on low pressure is out of scope for v0. Scale-down is shown for API pods only.

### 7.3 The move saga

One bucket at a time, resumable from `bucket_migrations.phase`. Each step does its effect idempotently and then records the next phase, so a crash between the two just repeats the effect.

```mermaid
stateDiagram-v2
  [*] --> planned
  planned --> copying: target gets owned_buckets(b, incoming), stale target rows wiped
  copying --> catching_up: full copy in one REPEATABLE READ snapshot, watermark = max(mod_seq)
  catching_up --> catching_up: copy rows newer than the watermark (until a pass copies under 500 rows, max 8 passes)
  catching_up --> fenced: source owned_buckets to fenced (waits for in-flight writers)
  fenced --> switched: full re-copy + verify counts and checksums, within 5 s
  fenced --> aborted: mismatch, timeout or error, so unfence source, wipe target
  switched --> cleaned: target active, source outbox drained, source rows deleted
  cleaned --> [*]
  aborted --> [*]
```

Step by step (`saga.py` `_drive`):

| Phase | What happens | Guarantee |
|---|---|---|
| `planned` | Require the target not to own the bucket. Wipe any stale target rows from an earlier attempt. Insert `owned_buckets(b, 'incoming', epoch)` on the target. | Target is clean and not routable |
| `copying` | Copy all rows of the bucket, table by table in FK order, from one REPEATABLE READ read-only snapshot into one maintenance transaction on the target, with upserts. Record `watermark = max(mod_seq)`. | Everything committed before the snapshot is on the target |
| `catching_up` | Copy rows with `mod_seq > watermark` until a pass copies fewer than 500 rows (max 8 passes). Any integrity error (FK or `disputes_one_open_per_task`) falls back to a full pass (FINDING-253). Then **fence**: `UPDATE owned_buckets SET state='fenced'` on the source with a 2 s `lock_timeout`. This waits for every in-flight writer holding `FOR SHARE`. | Catch-up is only an optimisation; after the fence no writer can touch the bucket on the source |
| `fenced` | Within a 5 s budget measured from the fence commit (`fence_budget_s`): a **full re-copy** of the bucket (or `diff` mode, opt-in, decision #18), then verify per table: row count, `sum(hashtext(ROW(pk)::text))`, and a checksum of row content excluding `mod_seq`, `seq` and `published_at`. **Any** failure aborts. | Target equals source exactly, or the bucket goes back to normal on the source |
| switch | One identity transaction: check the phase is `fenced` (FOR UPDATE), move `bucket_shard_map` to the target only if it still points to the source, `epoch + 1`, `routing_version + 1`, phase `switched` | `fenced` means not switched (abort is legal); `switched` means roll forward only |
| `switched` | Activate the target with the new epoch. Emit `BucketMoved`. Wait for the source relay to publish every outbox row of the bucket. Re-check map → target, target active, source not active. Delete the bucket's rows on the source in reverse FK order, plus its `owned_buckets` row, in one maintenance transaction. | Nothing of the bucket remains on the source |
| `cleaned` | Done; `move_bucket` again is a no-op | |

**Copy mechanics** (`copy.py`): column lists come from `pg_attribute`, excluding generated columns (`tasks.pool`), `mod_seq` and `outbox.seq`. Rows travel as JSON and land through `jsonb_populate_recordset`, 2,000 rows per statement. `tasks` is streamed parents first (non-deferrable self-FK). Resolved disputes are copied before open ones (the one-open-dispute index). The outbox is upserted on `event_id` and the target assigns its own `seq`; `published_at = COALESCE(target, source)`, so a copy never un-publishes. Every upsert has `WHERE (cols) IS DISTINCT FROM (EXCLUDED.cols)`, so re-copying unchanged rows writes nothing.

**Abort** (`_abort`, FINDING-252 fix, decision #32): under one identity transaction holding the migration row (and the map row), re-check that the migration is still before `switched` and the map still points to the source; only then unfence the source, wipe the target and mark `aborted`. If another driver switched it meanwhile, the abort rolls forward instead. This prevents a bucket ever being active on two shards.

**One driver per bucket**: `pg_try_advisory_lock(0x52424C, bucket)` held on a dedicated identity connection for the whole drive.

**Retries**: an aborted migration is retried up to `max_attempts = 3` times with new rows, then `MigrationError`. In `tick()`, after `max_drive_failures = 3` failed drives a pre-switch migration is aborted so one bad bucket cannot block the split. If the source outbox has not drained within `drain_timeout_s` the move returns `switched` and a later tick cleans up.

### 7.4 The throttle and the minimum-progress guarantee

`policy.MoveThrottle` (FINDING-301, decision #37). While migrations are live it watches the source and target shards.

- **Baseline**: the 20th percentile (`baseline_percentile = 0.2`) of aggregate p95 samples from the last 300 s (`baseline_window_s`). Samples are recorded every tick **only while not throttled**, so a slowdown caused by moving never becomes its own baseline. Samples still age out, so a sustained new level becomes the baseline within 300 s.
- **Throttled** when a shard's aggregate p95 is above `throttle_factor = 2.0` × baseline **and** above `throttle_min_p95_ms = 250`. With no baseline or no p95 data it is never throttled.
- **Minimum progress**: while throttled, in-flight moves continue, and `min_progress_batch = 8` new planned moves start whenever `min_progress_interval_s = 10` s have passed since planned moves last started. So a split always completes. **Builder estimate**: fully throttled, 2,048 buckets take about ⌈2048 ÷ 8⌉ × 10 s ≈ 43 minutes.

Decision #37 records the trade-off: this deliberately relaxes `behavior.md` §8 "throttled so moving never doubles latency", because a shard that never splits is worse than a temporary latency rise.

### 7.5 Provisioning

| Provisioner | Status | What it does |
|---|---|---|
| `LocalDockerProvisioner` (`provision.py`) | Working | Validates `shard-N` and port 16540 + N (16540 to 16547). Reuses an existing `cpx-shard-N` only if it carries the `com.corpusplat=1` label and owns no buckets; otherwise requires the port to be free. Creates a labelled volume, `docker run postgres:16` with the repo's `deploy/postgres/postgresql.conf`, joins the compose network, waits for healthy and a real `SELECT 1`, applies the shard schema, and registers the shard in identity. |
| `AuroraProvisioner` | **Stub** | Its docstring lists the AWS calls (CreateDBCluster Serverless v2, waiter, CreateDBInstance `db.serverless`, replica autoscaling, Secrets Manager, schema, registration). `provision()` raises `NotImplementedError`. `corpus/cli.py` always wires `LocalDockerProvisioner`. |

### 7.6 Events and status

`BucketMoved {bucket, from_shard, to_shard, epoch, fence_ms, rows}` and `ShardProvisioned {shard_id, reason}` go to an injected publisher (as identity events: `shard_id = "identity"`, bucket −1 for `ShardProvisioned`), with deterministic `event_id = uuid5(type:aggregate)`, and to an optional JSONL log (`events_log_path`) for the stress recorder. `status()` reports live migrations, pressures and throttle state. CLI: `python -m corpus.rebalancer run | move <bucket> <shard> | status`.

### 7.7 Builder measurements (from `handoff/rebalancer.md`, machine load average 31 to 81)

| Case | Result |
|---|---|
| 16 writers, 64 buckets moved, `full` mode | 7.2 s total; fence p50 139 ms, p99 186 ms; writers blocked at most 234 ms |
| Same, `diff` mode | 6.9 s; fence p50 124 ms, p99 174 ms |
| One 48,000-row bucket | Fence 1.4 to 7.4 s (`full`), 0.8 to 3.5 s (`diff`); over 5 s under heavy load means abort and retry (safe, not live) |
| Move throughput | About 9 buckets/s at about 500 rows per bucket with 4 in parallel |

Experiment B measured fence p50 184 ms, p99 466 ms, max 1,739 ms over 3,584 moves (section 14).

Open risk (from `handoff/breaker.md`): whether a petabyte-sized shard, about 60,000 rows per bucket, can move inside the 5 s fence budget is **unmeasured**.

---

## 8. Events and consumers

Code: `corpus/events/` (`relay.py`, `publisher.py`, `consumer.py`, `readmodel.py`, `opensearch.py`, `audit.py`, `metrics.py`, `__main__.py`). Contract: `behavior.md` §9, `docs/contracts/events.json`.

### 8.1 The envelope and event types

Topic `corpus.events` (`Settings.events_topic`). Envelope (`interfaces.EventEnvelope`): `event_id` (UUID, consumers dedupe on it), `event_type`, `occurred_at` (database time), `shard_id` (or `"identity"`), `bucket` (or −1), `aggregate_id` (the Kafka message key), `schema_version = 1`, `payload`.

| Event | Emitted by | Main consumers |
|---|---|---|
| `TaskCreated` | Ingest, follow-up children, gold allocation, saga rechecks | Read model |
| `TaskLeased` | Claim | Read model |
| `LeaseExpired` | Sweeper and release | Read model |
| `TaskSkipped` | Release with `skip` (reason; decision #74) | — |
| `AssetBrokenFlagged` | The third `image_broken` skip of an asset (decision #74) | — (not shown on the progress page yet) |
| `LabelSubmitted` | Submit (`late: true` for a late submit) | Ladder (`worker_task_index`), read model |
| `GoldScored` | Gold submit | Ladder (trial facts, `worker_feedback` for gold items) |
| `DoubleLabelRequested` | Label submit (sampled) | — |
| `ConsensusCompared` | Double-label submit | Ladder |
| `ReviewRecorded` | Review / recheck decide (`decision` approve/reject/fix, `outcome`, `correction_id`) | Ladder |
| `LabelCorrected` | Review fix, or a classify@1 reject naming the class (decision #52) | Ladder (`worker_feedback`, `worker_task_index.status`; decision #75) |
| `DisputeOpened` | Gold fail, disagreement, review or recheck reject | Read model |
| `DisputeResolved` | Admin resolve (`resolution` approve/reject/accept_correction, `reviewer_id`, `correction_id`, `gold_wrong`, `project_id`, `choice`, `card_ref`, `mode`, `resolution_note`) | Ladder (check facts, `reviewer_upheld/overturned`, admin audit rows, `worker_feedback`), read model |
| `WorkApproved` | Ledger approval | Ladder (late approvals) |
| `WorkReversed` | Ledger reversal | — |
| `RecheckQueued` | Sagas | — |
| `WorkerStatusChanged` | Ladder and the API's admin actions (identity; published directly, no identity outbox; `reason: admin_override` adds `admin_id`, `action`) | — |
| `BucketMoved`, `ShardProvisioned` | Rebalancer (identity) | — |
| `AssetIngested` | Ingest | — |
| `ExportFinished` | The export job ends (identity; `job_id`, `project_id`, `status`, `rows`, `bytes`, `error`; no people ids; decision #83) | — |

Every consumer also includes the audit sink and the metrics counter, which take every event.

### 8.2 The outbox relay

`OutboxRelay` (`relay.py`): one loop per active shard. Each loop runs `SELECT ... FROM outbox WHERE published_at IS NULL ORDER BY seq LIMIT 500 FOR UPDATE SKIP LOCKED`, publishes the batch with the idempotent aiokafka producer (`acks=all`, key = `aggregate_id`, `publish_many`), and on ack sets `published_at = now()` in the same transaction. Delivery is at least once: a crash between publish and mark re-sends the batch, and consumers dedupe. Every 2 s it re-reads the shard list and starts or stops loops. Errors back off exponentially from 0.2 to 5 s. `lag()` reports unpublished rows per shard. Two relays on one shard are safe (`SKIP LOCKED`), though per-aggregate ordering is then not guaranteed.

**Builder measurement** (`handoff/events.md`): 10,000 events over 4 shards drained in 0.33 s (about 30,000 events/s) on local Redpanda.

### 8.3 Idempotent consumers

`ConsumerRunner` (`consumer.py`): one consumer group per consumer, manual offset commit after the whole polled batch is handled.

- **Transient failures** (FINDING-250, decision #35): `Unavailable`, `WrongShard`, connection and timeout errors, Kafka errors, asyncpg connection, cancel, serialization and deadlock errors are retried forever with backoff (0.05 s up to 5 s), never dead-lettered and never committed past. Before the fix, 5 failures (about 3 s) sent the message to the DLQ and committed it, which could silently lose ladder facts.
- **Poison messages**: other handler errors are retried `max_failures = 5` times, then sent to `{resource_prefix}-dlq` with headers (group, error, source offset). Undecodable messages go to the DLQ at once.
- **DLQ replay**: `python -m corpus.events dlq-replay --group G [--since T]` re-publishes a group's DLQ messages to the main topic.
- **Dedupe helpers**: `dedupe_pg(conn, consumer, event_id)` inserts into identity `consumed_events` inside the effect's transaction. The ladder dedupes through `score_events` instead.

### 8.4 The consumers

| Group | Code | What it builds | How duplicates are handled |
|---|---|---|---|
| `identity-ladder` | `corpus/identity/ladder.py` via `corpus.cli ladder` | Worker status, `score_events`, sagas, `worker_task_index` | `score_events` unique key; `ON CONFLICT DO NOTHING` on the index |
| `admin-readmodel` | `readmodel.py` (`AdminReadModel`) | OpenSearch `{prefix}-disputes` (id = dispute_id) and `{prefix}-tasks` (id = task_id) | A commutative, idempotent merge: descriptive fields fill if absent; task state is last-writer-wins on `(occurred_at, event_id)`; dispute state only moves open → resolved; flags only turn on. A duplicate costs one GET and no write. Writes use optimistic concurrency (`if_seq_no` / `if_primary_term`). |
| `audit` | `audit.py` (`AuditSink`) | One JSONL object per polled batch in S3 `{prefix}-audit/events/dt=YYYY-MM-DD/{first_event_id}.jsonl`; each line is the full envelope | In-process event_id set; offsets committed after the S3 put, so a crash can duplicate one batch in a later object. The checker counts audit lines distinct by `event_id` (decision #8). Not Object-Locked locally. |
| `metrics` | `metrics.py` (`MetricsCounter`) | `metrics.json`: per-type distinct counts, deliveries, duplicates, and the set of event ids (used by invariant I7) | Distinct by event_id. FINDING-306 fix: ids are appended to `<path>.journal` each batch; only a small `<path>.state` sidecar is rewritten every 2 s; the full file is rewritten every 600 s and at clean stop. |

Note on the read model: it is built and tested, but the API does not read it; disputes are listed by a shard scan (section 5.6). `CORPUS_API_OPENSEARCH=1` passes an OpenSearch client to the admin service, which ignores it.

Note on gaps: the breaker did not run the admin and audit consumers during the stress runs, so invariant I2's OpenSearch and audit clauses were never exercised there (`handoff/breaker.md`).

### 8.5 Metrics

| Source | What | Where |
|---|---|---|
| API `/metrics` (Prometheus text, per process) | `corpus_api_requests_total{route,method,status,shard}`, `corpus_api_request_seconds{route,method,shard}`, `corpus_api_in_flight`, `corpus_api_errors_total{code}` | `corpus/api/app.py` |
| Router stats in Redis | Per-process, per-shard p95, in-flight, counts, errors | `{prefix}apistats:{shard}:{proc}` |
| Rebalancer stats in Redis | Pressure and each component | `{prefix}shardload:{shard}`, `{prefix}shardstats:{shard}` |
| Metrics consumer | Distinct event counts and ids | `metrics.json` + journal + state |
| Stress recorder | Per-second time series (users, req/s, acks/s, p50/p95/p99, errors by code, pods, shards, buckets per shard, migrations, outbox lag, load average, SSD bytes) | `stress/recorder.py` → `timeseries.csv` |

There is no OpenTelemetry tracing yet.

---

## 9. Ingest pipeline

Code: `corpus/ingest/worker.py` (`IngestWorker`), `aws.py`, `media.py`, `synth.py`, `__main__.py`. Contract: `behavior.md` §10. Builder notes: `handoff/ingest.md`.

### 9.1 Resources

`setup_resources()` (`aws.py`) creates, idempotently: S3 buckets `{p}-vendor-drop` and `{p}-media`; SQS queue `{p}-ingest` (visibility 30 s, redrive to `{p}-ingest-dlq` after 5 receives); DynamoDB table `{p}-assets` (partition key `sha256`, sort key `project_id`); and the S3 → SQS notification. `p` is `Settings.resource_prefix` (default `cpx`).

### 9.2 Flow per object

```mermaid
flowchart TD
  A["Vendor file lands in {p}-vendor-drop"] --> B["S3 event -> SQS {p}-ingest"]
  B --> C["IngestWorker.run_forever: long-poll, up to 8 in flight"]
  C --> D["Download, stream SHA-256"]
  D --> E{"Matches x-amz-meta-sha256?"}
  E -- no --> X["Send to {p}-ingest-dlq, outcome rejected"]
  E -- yes --> F{"Project exists in identity?"}
  F -- no --> X
  F -- yes --> G["Gold answer from metadata or {key}.gold.json sidecar"]
  G --> H["ffprobe -> media type and size"]
  H --> I["ffmpeg first-frame thumbnail, longest side <= 320 px; images also a 1280 px work/{sha}.webp"]
  I --> J["Copy original to media/orig/{sha} (skip if present), put thumbs/{sha}.jpg and work/{sha}.webp"]
  J --> K["DynamoDB conditional put on sha256 + project"]
  K --> L["On the owning shard (with_bucket + bucket_tx): INSERT assets ON CONFLICT (project_id, sha256) DO NOTHING"]
  L --> M{"Newly inserted?"}
  M -- no --> N["Outcome duplicate"]
  M -- yes --> O["Outbox AssetIngested, and if not gold one label task + TaskCreated"]
```

Details:
- `asset_id = uuid5(namespace, f"{project_id}:{sha256}")`, so DynamoDB, Postgres and replays always agree.
- `assets.s3_key = orig/{sha}` and `renditions = {"thumb": "thumbs/{sha}.jpg", "work": "work/{sha}.webp"}`. Same bytes in two projects make two assets sharing one original.
- The work rendition (decision #55) is images only: WebP, long side at most 1280 px (never upscaled), quality 80, made with Pillow or else ffmpeg's libwebp, same orientation as the stored width/height. If neither can make it the asset simply has no `work` key and leases fall back to the original.
- Admin gold uploads (`POST /v1/admin/projects/{id}/gold-uploads`, decision #51) validate the gold answer and write `{key}.gold.json` into the drop bucket before handing out the presigned PUT, so ingest always finds the sidecar.
- Gold assets get the asset row and `AssetIngested` but **no task**; gold tasks are created per trial worker at claim time. Ingest must supply at least `trial_size` gold assets per project; it does not check this.
- Permanent failures (checksum mismatch, missing metadata, unknown project, undecodable media, bad gold JSON) are sent to the DLQ explicitly and the message is deleted. Transient failures raise; the message stays and SQS redrives it after 5 receives.
- The thumbnail and original copies happen before the Postgres transaction, so a crash leaves only harmless idempotent writes; a replay completes the job. Replaying an SQS message is always harmless.
- `copy_object` is single-call (up to 5 GB); multi-GB video would need multipart copy.
- **Not built**: HLS renditions (360p/720p) via MediaConvert, which the SPEC calls for. Only a thumbnail is made.

`python -m corpus.ingest synth --n N --project <uuid> [--gold K] [--video-every M]` uploads small synthetic images and short clips for tests and experiment G (`synth.py`).

### 9.3 Throughput

Experiment G (measured, section 14): 40.8 files/s with one worker (8 in flight), about 52 files/s with 2 or 4 workers, limited by LocalStack and the host. **Builder measurement** (`handoff/ingest.md`, load average about 9): 11.0 files/s at 1 in flight, 48.8 at 8, 55.7 at 16. The bottlenecks are two process spawns per file (ffprobe and ffmpeg, about 40 ms each) and LocalStack round trips. Real data would be byte-bound (download, SHA-256, copy), which was not measured.

---

## 10. The API

Code: `corpus/api/app.py` (`create_app`), `corpus/api/__main__.py`, `corpus/api/fakes.py`. Contract: `docs/contracts/openapi.yaml`, `behavior.md` §11.

The API is a stateless FastAPI app. It keeps no state of its own, so pods can be added or removed at any time. `create_app(settings, services=None)` builds the real services in its lifespan (`build_services`), or takes pre-built fakes for tests. `python -m corpus.api --port 16800 [--workers N]` refuses ports outside 16800 to 16819.

### 10.1 Endpoints

| Method and path | Headers required | Body → response | Statuses |
|---|---|---|---|
| `GET /healthz` | — | `{"status":"ok"}` (liveness; local only) | 200 |
| `GET /readyz` | — | `{"status":"ready"}` | 200; 503 when no shard answers within 0.3 s, during SIGTERM shutdown, or before services start |
| `GET /metrics` | — | Prometheus text | 200 |
| `POST /v1/tasks/claim` | `X-Worker-Id` | `ClaimRequest {project_id, role}` → `Lease` | 200; 204 no task; 403 `WORKER_NOT_ALLOWED`; 429 `TOO_MANY_LEASES`; 503 |
| `POST /v1/tasks/{task_ref}/submit` | `X-Worker-Id`, `Idempotency-Key` | `SubmitRequest {lease_token, schema_id, schema_version, payload}` → `SubmitResult {label_id, task_ref, next_state}` | 200 (incl. replay); 403; 404; 409 `LEASE_EXPIRED` / `LEASE_MISMATCH` / `INVALID_STATE` / `IDEMPOTENCY_CONFLICT`; 422; 503 |
| `POST /v1/reviews/{task_ref}/decide` | `X-Worker-Id`, `Idempotency-Key` | `ReviewRequest {lease_token, decision (approve/reject/fix), reason, corrected_payload}` → `ReviewResult {review_id, task_ref, reviewed_task_ref, reviewed_task_state, dispute_ref, correction_id, severity, score}` | 200; 403; 404; 409; 422; 503 |
| `POST /v1/reviews/{task_ref}/preview-fix` | `X-Worker-Id` | `{lease_token, corrected_payload}` → `{severity: minor/major, score}` (read-only, decision #52) | 200; 403; 404; 409; 422; 503 |
| `POST /v1/tasks/{task_ref}/release` | `X-Worker-Id`, `Idempotency-Key` | `{lease_token, skip?, reason?}` → `{task_ref, released: true}` (`skipped: true` with skip; decision #74) | 200; 404; 409; 422; 503 |
| `GET /v1/workers/me?project_id=` | `X-Worker-Id` | → `WorkerMe` (`WorkerStatusView` + `timezone`, `trial_size`, `today`, `labels_today`, `approved_today`, `corrected_today`, `feedback_unseen`, `corrections_unseen`; decision #76) | 200; 404 for an unknown worker or project |
| `POST /v1/workers/me/timezone` | `X-Worker-Id` | `{tz}` → `{timezone}` (IANA, set once) | 200; 409; 422 |
| `GET /v1/workers/me/feedback?limit=&cursor=` | `X-Worker-Id` | → `FeedbackPage {items, next_cursor, unseen, corrections_unseen}` (decision #75) | 200; 422 |
| `POST /v1/workers/me/feedback/seen` | `X-Worker-Id` | `{up_to?}` → `{seen_at, unseen}` | 200 |
| `GET /v1/workers/me/feedback/{task_ref}` | `X-Worker-Id` | → `FeedbackDetail {feedback, asset, project, original, corrected, reason, admin_note}` (decision #77) | 200; 404 |
| `GET /v1/workers/me/reviewer-calls?limit=&cursor=` | `X-Worker-Id` | → `ReviewerCalls {summary, items, next_cursor}` (decision #78) | 200; 403 |
| `GET /v1/admin/workers?status=&country=&flagged=&q=&limit=&cursor=` | `X-Admin: 1` | → `WorkerPage {items, next_cursor}` (decision #73) | 200; 403; 422 |
| `GET /v1/admin/workers/{id}` | `X-Admin: 1` | → `WorkerDetail` | 200; 403; 404 |
| `GET /v1/admin/workers/{id}/history?limit=&cursor=` | `X-Admin: 1` | → `HistoryPage {items, next_cursor}` | 200; 403; 404; 422 |
| `POST /v1/admin/workers/{id}/status` | `X-Worker-Id`, `X-Admin: 1`, `Idempotency-Key` | `{action, expected_status_version, note, clear_flag, project_id}` → `WorkerActionResult {action, from_status, to_status, saga, message, worker}` (decisions #68 to #71) | 200; 403; 404; 409 `INVALID_STATE` / `NOT_ENOUGH_GOLD` / `IDEMPOTENCY_CONFLICT`; 422 |
| `GET /v1/admin/disputes?state=&limit=&kind=&cursor=` | `X-Admin: 1` | open (default) → `DisputeView[]` (limit 1 to 1,000, default 50; now with `card_ref`, `project_id`); `state=resolved` → `{items, next_cursor}` newest first, keyset | 200; 403; 422 |
| `GET /v1/admin/disputes/{dispute_ref}` | `X-Admin: 1` | → `{dispute, card}` (decision #59) | 200; 403; 404 |
| `GET /v1/admin/decisions?order=&project_id=&labeler_id=&kind=&class_pair=&limit=&exclude=` | `X-Worker-Id`, `X-Admin: 1` | → `{cards: DecisionCard[], queue_size}` (up to 20, max 50) | 200; 403; 422; 503 |
| `POST /v1/admin/decisions/{card_ref}/hold` | `X-Worker-Id`, `X-Admin: 1` | → `{held, held_by, ttl_s, skipped}` | 200; 403; 404 |
| `POST /v1/admin/decisions/{card_ref}/resolve` | `X-Worker-Id`, `X-Admin: 1`, `Idempotency-Key` | `{choice, reasons[], note, decision_ms, mode, suggestion_shown, suggestion_accepted, audit}` → `{card_ref, choice, results[], audit_recorded}` | 200 (incl. replay); 403; 404; 409; 422 |
| `POST /v1/admin/decisions/bulk` | `X-Worker-Id`, `X-Admin: 1`, `Idempotency-Key` (not for a dry run) | `{filter{kind, project_id, labeler_id, class_pair}, choice, note, expected_count ≤ 200}` or `{…, dry_run: true}` → `{count, resolved, replayed, failed, items[], dry_run, capped, preview[]}` | 200; 400 no key; 403; 409 count mismatch; 422 |
| `GET /v1/admin/progress?project_id=&days=` | `X-Admin: 1` | → `ProgressReport` (vendors → projects; cached 30 s; decisions #81) | 200; 403; 422; 503 |
| `POST /v1/admin/exports` | `X-Worker-Id`, `X-Admin: 1`, `Idempotency-Key` | `{project_id}` → `ExportJob` (queued) | 200 (incl. replay); 403; 404; 409 job already active / `IDEMPOTENCY_CONFLICT` |
| `GET /v1/admin/exports/{job_id}` / `GET /v1/admin/exports?project_id=&limit=` | `X-Admin: 1` | → `ExportJob` (presigned `download_url` when done) / `{jobs[]}` | 200; 403; 404 |
| `GET /v1/admin/stats/resolve` | `X-Admin: 1` | → `ResolveStats` (+ `suggestions_made`, `suggestions_matched`, `suggestion_accuracy`, `suggestion_accuracy_hidden`) | 200; 403 |
| `POST /v1/admin/disputes/{dispute_ref}/resolve` | `X-Worker-Id` (the admin), `X-Admin: 1`, `Idempotency-Key` | `ResolveRequest {resolution (approve/reject/accept_correction), note, gold_wrong}` → `ResolveResult {dispute_ref, task_ref, task_state}` | 200; 403; 404; 409 `INVALID_STATE` / `IDEMPOTENCY_CONFLICT`; 422; 503 |
| `POST /v1/admin/projects` | `X-Worker-Id`, `X-Admin: 1`, `Idempotency-Key` | `ProjectCreate` → `ProjectConfig` (draft by default; idempotent, decision #51) | 200 (incl. replay); 403; 409; 422 |
| `GET /v1/admin/projects?status=` / `GET /v1/admin/projects/{id}` | `X-Admin: 1` | → `ProjectConfig[]` / `ProjectConfig` | 200; 403; 404; 422 |
| `PATCH /v1/admin/projects/{id}` | `X-Worker-Id`, `X-Admin: 1` | `ProjectPatch` (only the fields sent, optional `expected_config_version`) → `ProjectConfig` | 200; 403; 404; 409 `CLASS_IN_USE` / `INVALID_STATE`; 422; 503 |
| `POST /v1/admin/projects/{id}/gold-uploads` | `X-Admin: 1` | `{filename, content_type, sha256, gold_answer}` → `UploadTicket {key, upload_url, method, headers, expires_at}` | 200; 403; 404; 422 |
| `POST /v1/admin/projects/{id}/class-examples` | `X-Admin: 1` | `{class_id, kind, content_type}` → `ClassExampleTicket` (key recorded, `config_version`) | 200; 403; 404; 409; 422 |
| `POST /v1/admin/workers` | `X-Admin: 1` | `CreateWorker {worker_id, display_name, country, status}` → `WorkerStatusView` (idempotent on `worker_id`) | 200; 403 |
| `GET /v1/admin/routing` | `X-Admin: 1` | → `{routing_version, shards:[{shard_id, state, buckets}], migrations_in_flight:[...]}` read from identity | 200; 403; 503 |

Model definitions: `corpus/contracts/interfaces.py`. `reason` is capped at 2,000 characters and `note` at 4,000.

### 10.2 Headers

| Header | Direction | Rule (code) |
|---|---|---|
| `X-Worker-Id` | request | Must be a UUID. Missing or malformed → **400 `BAD_REQUEST`** (decision #1; not an `ErrorCode`). This is the whole of v0 authentication. |
| `X-Admin: 1` | request | Required on admin routes; otherwise 403 `WORKER_NOT_ALLOWED`. Not verified against any identity. |
| `Idempotency-Key` | request | Required on submit, decide, release and resolve; 1 to **128** characters at the API (`idem_dep`). The engine itself would accept up to 255. Not required on claim or create-worker (decision #2). |
| `Idempotent-Replay: true` | response | Set when the response is a replay of a stored one (submit, decide, release, resolve) |
| `Retry-After: 1` | response | On every 503 |

Header checks run before body validation, so a missing header gives 400 even when the body is also bad.

### 10.3 Error envelope

Every error has the same body: `{"error": {"code": "<CODE>", "message": "<text>"}}`.

| Code | HTTP | Meaning |
|---|---|---|
| `NOT_FOUND` | 404 | Unknown or malformed task/dispute ref, unknown worker |
| `INVALID_STATE` | 409 | Task or dispute not in the required state; illegal transition (trigger P0002) |
| `LEASE_EXPIRED` | 409 | Lease ran out (DB clock) |
| `LEASE_MISMATCH` | 409 | Not your lease, or an old token |
| `IDEMPOTENCY_CONFLICT` | 409 | Key reused with a different request |
| `WORKER_NOT_ALLOWED` | 403 | Status, exclusion, own work, or not admin |
| `TOO_MANY_LEASES` | 429 | Lease cap (3) reached |
| `INVALID_PAYLOAD` | 422 | Schema, storability, or request validation failure |
| `UNAVAILABLE` | 503 | Shard or identity unreachable, routing did not settle, status kept changing. Safe to retry with the same key. |
| `CLASS_IN_USE` | 409 | A project class that labels, gold answers or corrections still name cannot be removed (decision #51) |
| `BAD_REQUEST` | 400 | Header errors (API-only code) |
| `INTERNAL` | 500 | Anything unexpected; logged with a traceback, generic message |
| `WRONG_SHARD` | (never sent) | Internal; if it ever escapes it is sent as 503 `UNAVAILABLE` |

Codes: `corpus/common/errors.py` (`ErrorCode`, `HTTP_STATUS`).

The `observe` middleware turns any escaped exception into 503 `UNAVAILABLE` (with `Retry-After: 1`) when `map_db_error` says `Unavailable` **or** `corpus.common.db.is_connection_death` says the database connection died (FINDING-202, FINDING-305, decision #27). Everything else becomes 500 `INTERNAL`.

### 10.4 Readiness

`pools_ready()` (FINDING-304 fix): the identity database is no longer a readiness dependency. Every shard is probed concurrently with its own 0.3 s timeout; the pod is ready as soon as **one** shard answers. Probes prefer existing pools and rotate their start order, so one hung shard on a cold pod cannot block the others behind the pool-creation lock. On SIGTERM, `/readyz` returns 503 immediately so Kubernetes removes the pod from endpoints (FINDING-300). The k3d manifest sets the probe `timeoutSeconds: 2`.

### 10.5 Presigning

`presign_lease()` replaces every asset key and class-example key in a lease with a presigned S3 GET on `{resource_prefix}-media`, path-style, against LocalStack. Its lifetime is `lease_presign_ttl()`: the time left on the lease plus 60 s, never below 300 s (`PRESIGN_EXPIRY_S`), so a link never expires before its lease (decision #50; this closed labeler API gap 8).

### 10.6 Fakes

`corpus/api/fakes.py` has in-memory `TaskEngine`, `ReviewService` (incl. fix and preview-fix, scored with the real comparers), `AdminService` (accept_correction, gold_wrong), `DecisionService` (cards, hold, resolve, bulk, audits, stats; `add_card` clones `docs/contracts/decisions-examples.json`), `ProjectService` (the same project rules as `PgProjectService`), `Ladder` and `Router` implementations (`make_fake_services()`), used by the API unit tests and by both frontends' Python fake APIs (`web/labeler/dev/fake_api.py`, `web/admin/dev/fake_api.py`).

---

## 11. The frontends

Both are Next.js 15 (App Router) apps with TypeScript, React 19 (labeler) and no UI framework. Both send every API call to their own `/api/*` path, so the browser never makes a cross-origin call.

### 11.1 Demo mode vs proxy mode

The mode is fixed **at build time** by `CORPUS_API_URL` (`web/labeler/next.config.ts`, `web/admin/next.config.mjs`).

| | `CORPUS_API_URL` set at build | `CORPUS_API_URL` unset (demo mode) |
|---|---|---|
| `/api/*` | Rewritten to `${CORPUS_API_URL}/:path*` (an `afterFiles` rewrite, which wins over the route handler) | Served by a catch-all route handler with an in-memory TypeScript port of the Python fake API: labeler `app/api/[...path]/route.ts` + `lib/demo/fakeApi.ts`; admin `src/app/api/[...path]/route.ts` + `src/lib/demo/fakeApi.ts` |
| Banner | none | "Demo data — not connected to a real backend" (`NEXT_PUBLIC_DEMO_MODE=1` is inlined at build) |
| Demo route handler | Returns 404 as a guard | Active |
| Demo sign-in gate | `middleware.ts` does nothing | Every page and `/api` call needs a signed demo session cookie |
| Changing the URL | Needs a rebuild and redeploy | — |

**Demo sign-in** (commit `ce62ef9`, `lib/demo/session.ts` and `middleware.ts` in each app, `api/demo/login` and `api/demo/logout` routes):
- Labeler account **`test` / `test`**, which signs in as the seeded standard labeler `22222222-2222-4222-8222-222222222222`.
- Admin account **`admin` / `admin`**.
- The cookie `corpus_demo_session` (labeler; the admin site uses `corpus_admin_session`) is `username.SHA-256(secret:username)`, signed with `DEMO_SESSION_SECRET`, falling back to a public constant. The accounts and passwords are published in the repo. **This is not real authentication**; the code says so.
- Unsigned page requests redirect to `/signin?next=...`; unsigned `/api` calls get 401 `SIGN_IN_REQUIRED`.

Demo state lives in each serverless instance's memory, so it can reset on a cold start or differ between instances (`DEPLOY_VERCEL.md` in both apps).

**Live URLs** (given in the brief for this document; they do not appear in any repo file):
- Labeler: https://corpus-labeler.vercel.app
- Admin: https://corpus-admin-flame.vercel.app

### 11.2 Labeler PWA (`web/labeler/`)

Builder notes: `handoff/web-labeler.md` (written before demo mode, the demo sign-in and the landing page; see 11.4). The labeler was being edited by other agents while this was written (uncommitted sign-in, onboarding, i18n and service-worker changes), so pages and test counts here reflect the tree at read time.

**Pages** (`app/`): `/` serves the public landing page (`public/landing.html`, commit `a66d854`, rewritten in `next.config.ts`); `/signin`; `/home` (status, in EN and ES, with trial progress or check counts); `/label` (claim and label); `/review` (approve or reject with a required reason). Components: `components/TaskRunner.tsx`, `MediaView.tsx`, `Chrome.tsx`, `AppProvider.tsx`.

**Offline outbox** (`lib/outbox.ts`, pure logic; storage in `lib/idbStore.ts` on IndexedDB with an in-memory fallback):
- **One Idempotency-Key per user action.** The entry (key plus the exact body string) is saved before the first attempt; every retry resends the same key and a byte-identical body.
- **Retryable**: network errors, any 5xx, 408 and 429. A 503 is retried inline up to 3 times within 12 s, honouring `Retry-After` as a floor under exponential backoff with jitter.
- **Offline**: the entry is queued immediately, a toast says it is saved on the device, and the app moves on. A "N waiting to sync" badge shows in the top bar.
- **Background flush** on the `online` event, `visibilitychange` and a timer, not gated on `navigator.onLine`. A per-tab in-flight set prevents double sends. (There is no service-worker Background Sync; the queue only flushes while a tab is open.)
- **Outcomes**: 2xx (including `Idempotent-Replay`) is done. 409 (`LEASE_EXPIRED`, `LEASE_MISMATCH`, `INVALID_STATE`) or 404 shows "This task is no longer yours" and claims the next task.
- **Lease countdown**, corrected for clock skew using the HTTP `Date` header; amber under 60 s; disabled at 0.
- The held lease and draft are saved per worker, role and project, so a reload resumes the task.

**Task registry** (`tasks/registry.ts`, `tasks/types.ts`): a task UI is `{schemaId, versions, mediaTypes, emptyDraft, toPayload, confirmKey, Editor, Viewer}`. v1 ships only `bbox@1` (`tasks/bbox/`). An unknown schema shows "not supported, please skip". Video under bbox shows the player and a note that frame-level labeling is a later task UI.

**Bbox tool**: payload `{"boxes":[{x,y,w,h,cls}]}` in source-image pixels (origin top-left, rounded to 0.1 px, clamped), matching `bbox@1`. Pointer Events for mouse, touch and pen; drag to draw, tap to select, drag to move, corner handles to resize; box list for keyboard and screen readers; 50-step undo; desktop shortcuts (1 to 9 class, Delete, arrows, Esc, Ctrl/Cmd+Z, Ctrl/Cmd+Enter).

**Media protection**: no context menu or drag-to-save, `controlsList="nodownload"`, no picture-in-picture, `referrerPolicy=no-referrer`, a tiled watermark with the worker id and date, and a service worker that never caches media or `/api`. A missing media URL gets a placeholder; a URL that fails to load blocks labeling until a retry succeeds, so nobody labels a blank image.

**PWA**: `public/manifest.webmanifest` and a hand-written `public/sw.js` (production only): `/_next/static` cache-first, navigations network-first with an offline shell.

**Languages**: English and Spanish (`lib/i18n.ts`), defaulting from `navigator.languages` and remembered. Class names are translated for display only; the payload keeps English ids.

**Security headers**: `X-Frame-Options DENY`, `nosniff`, `Referrer-Policy no-referrer`, and a `Permissions-Policy` turning off camera, microphone and geolocation. No Content-Security-Policy yet.

**Local run** (proxy mode): `npm run fake-api` (Python fake on 127.0.0.1:16810) and `npm run dev` on 16811 with `CORPUS_API_URL=http://127.0.0.1:16810`. `npm run e2e:demo` builds demo mode and serves it on 16821.

### 11.3 Admin dashboard (`web/admin/`)

Builder notes: `handoff/web-admin.md`.

**Pages** (`src/app/`): overview (`page.tsx`), `disputes` and `disputes/[ref]`, `workers` and `workers/[id]`, `routing`, `signin`. Desktop first, usable at 1,024 px. EN/ES toggle stored in localStorage (`src/lib/i18n.tsx`).

**Resolving a dispute** (`src/lib/resolve.ts`): one `crypto.randomUUID()` key is created when the admin confirms, kept for every automatic retry (up to 4 attempts on 503 and network errors, honouring `Retry-After`) and for the manual "Try again (same request)". 409 `INVALID_STATE` shows "already resolved" and reloads the queue; 409 `IDEMPOTENCY_CONFLICT` is shown and not retried.

**Dispute list**: fetched once with `limit=1000` (the API maximum) and filtered client-side, oldest first. The UI states that the list is eventually consistent (in practice the API scans the shards directly; section 5.6).

**What the API cannot give it yet** (shown in the UI as "Not available in API v0"):
1. A list of workers. The Workers page shows workers seen as `labeler_id` on open disputes plus ids an admin adds by hand, each read with `GET /v1/workers/me` using that worker's id as `X-Worker-Id` (which works only because v0 trusts the header).
2. Worker details: name, country, status history, labels, saga progress.
3. Dispute content: `DisputeView` has only ids, so there is no asset preview and no side-by-side label comparison.
4. Dispute counts per kind and resolved history.
5. A single-dispute GET.
6. A typed `/v1/admin/routing` response.

### 11.4 Backend endpoints the frontends need

From `handoff/web-labeler.md` and `handoff/web-admin.md`:

| Need | For | Suggested shape |
|---|---|---|
| List a worker's projects | Labeler (claim needs `project_id`) | `GET /v1/workers/me/projects` or similar |
| Per-project task configuration (e.g. bbox class list) | Labeler | `task_config` on `Lease`, or `GET /v1/projects/{id}` |
| `trial_size` | Labeler trial progress | **Done** (UI stage step 8): `GET /v1/workers/me` returns `trial_size` per project |
| Skip that does not return the same task | Labeler | **Done** (decision #74): `release` with `{"skip": true, "reason": ...}` |
| Self-enrolment / onboarding | Labeler (`/v1/workers/me` is 404 for new workers) | A non-admin enrolment route |
| Re-sign media for a held lease | Labeler (5-min URL vs 10-min lease) | Presign TTL ≥ lease TTL, or a re-sign endpoint |
| Grace period for offline submits | Labeler (queued submits can return `LEASE_EXPIRED`) | **Done** (decision #72): late submit within 30 minutes if the task is still untouched |
| `lease_seconds_remaining` | Labeler clock skew | Add to `Lease` |
| `GET /v1/admin/workers?status=&limit=&cursor=` | Admin | **Done** (decision #73): worker list, detail, history and status actions |
| `GET /v1/admin/disputes/{ref}` with presigned asset and competing labels | Admin | Dispute detail |
| Counts per kind; `state=resolved` filter | Admin | Audit views |
| Real authentication | Both | Replace `X-Worker-Id` / `X-Admin` headers |

### 11.5 Where the frontend docs are out of date

- `handoff/web-labeler.md` says the default API target is the fake API on 16810. After commit `901f7e0`, leaving `CORPUS_API_URL` unset means **demo mode**, not the fake API.
- `web/labeler/DEPLOY_VERCEL.md` says the dev sign-in screen is "unchanged"; commit `ce62ef9` then added the `test`/`test` demo sign-in in front of it.
- Test counts in the handoffs (labeler 15 e2e, admin 4 e2e) predate the demo-login and landing tests; see section 13.

---

## 12. Deployment

### 12.1 Local stack

| Command | What it does (`Makefile`, `deploy/compose.yaml`) |
|---|---|
| `make up` / `make stack` | `docker compose -f deploy/compose.yaml -p corpusplat --profile four up -d`: identity, shards 0 to 3, test Postgres, Redis, Redpanda (+ retention init job), LocalStack, OpenSearch, Toxiproxy |
| `make up1` | The same without profile `four`: one shard (the production-like start) |
| `make down` | `docker compose ... --profile four down -v`: removes only this project's containers and volumes |
| `make bootstrap1` / `make bootstrap4` | `python -m corpus.cli bootstrap --shards N`: apply schemas, initialise routing (only if the map is empty; `--force-routing` overrides), create the demo project (`uuid5(DNS, "corpus-demo-project")`, `bbox` v1) |
| `make test` | `pytest -q` over `tests/` and `corpus/` |
| `make k3d-up` / `make k3d-down` | Create or delete the k3d cluster (below) |

Low-write settings (`docs/contracts/ssd-budget.md`, `deploy/postgres/postgresql.conf`): Postgres `shared_buffers=1GB`, `max_wal_size=2GB`, `checkpoint_timeout=15min`, `wal_compression=on`, with `fsync` and `synchronous_commit` left on (`deploy/postgres/postgresql.conf`); Redpanda retention 1 h / 2 GB; LocalStack non-persistent; Redis, OpenSearch data and scratch on tmpfs; log rotation 20 MB × 2.

### 12.2 k3d and autoscaling

`deploy/k3d/k3d-up.sh` creates cluster `cpx` (API server 127.0.0.1:16443, load balancer 127.0.0.1:16880), installs metrics-server and KEDA 2.16.1 with `kubectl` (no helm), builds and imports image `cpx-api:dev` from `deploy/api.Dockerfile`, and applies the manifests. The kubeconfig goes to `/tmp/cpx-kubeconfig`, never `~/.kube/config`. Flags: `SKIP_BUILD`, `SKIP_APP`, `SKIP_KEDA`.

| Manifest | Contents |
|---|---|
| `deploy/k3d/manifests/api.yaml` | ConfigMap `cpx-config` (pods reach host services at `host.k3d.internal`), Deployment `cpx-api` (requests 250m CPU / 256 Mi, limit 1 CPU / 512 Mi; one uvicorn worker per pod), Service, Traefik Ingress, and an **HPA** from 1 to 8 replicas at 60% average CPU (scale-up stabilisation 0 s, scale-down 30 s). FINDING-300 fix: `preStop` sleep 10 s, `terminationGracePeriodSeconds: 45`, readiness `timeoutSeconds: 2`. |
| `deploy/k3d/manifests/relay.yaml` | Deployment `cpx-relay` running `python -m corpus.cli relay`, and a **KEDA ScaledObject** (1 to 8 replicas) with a Kafka trigger on consumer group `identity-ladder`, topic `corpus.events`, lag threshold 100 |
| `deploy/api.Dockerfile` | `python:3.13-slim`, `pip install .`, user `nobody`, `uvicorn ... --timeout-keep-alive 120 --timeout-graceful-shutdown 25`. Keep-alive 120 s is longer than Traefik's 90 s idle timeout (FINDING-300). The FINDING-302 fix (a missing `\` in `CMD`) is present on line 12. |

Note on KEDA: the ScaledObject scales the **relay** Deployment on the **ladder's** consumer-group lag. The relay is not a member of that group, so this trigger does not measure the relay's own backlog. It was validated by server-side dry run only (`handoff/infra.md`).

**Builder measurement** (`handoff/infra.md`): with a CPU-burn test deployment, HPA scaled up in about 70 s and back down in about 1 minute. Experiment B measured the real API: pods 1 → 8 → 2 under load.

### 12.3 Toxiproxy and chaos

`deploy/toxiproxy/proxies.json` (generated by `gen.py`): proxy `shard-N` listens on 1664N and forwards to `host.docker.internal:1654N`. Shard 4's proxy is published on host port **16648** because 16644 is Redpanda's admin port. `stress/chaos/` drives it (section 13.3).

### 12.4 Terraform skeleton (never applied)

`deploy/terraform/` (`main.tf`, `variables.tf`, `outputs.tf`, modules `aurora_shards`, `media`, `streaming`). Validated with OpenTofu (`tofu fmt`, `tofu validate`); the `terraform` binary is not installed and nothing was applied.

| Module / resource | Creates |
|---|---|
| `module.vpc` (terraform-aws-modules/vpc) | VPC across 3 AZs (`10.40.0.0/16`) |
| `module.eks` + `module.karpenter` | EKS 1.31 and Karpenter |
| `modules/aurora_shards` | Aurora PostgreSQL 16.4 Serverless v2 clusters (0.5 to 64 ACU), `shard_count` shard clusters plus the identity cluster, parameter group, security group |
| `modules/media` | S3 media bucket with versioning, Object Lock (30 days), Intelligent-Tiering and lifecycle; CloudFront with origin access control, a signer key group and WAF |
| `modules/streaming` | MSK Serverless, OpenSearch 2.17, ElastiCache Redis (`cache.r7g.large`), SQS queue and DLQ |

Gaps: `shard_count` defaults to **4**, while the SPEC says production starts with 1 shard; sizes are placeholders; there is no remote state backend; the CloudFront public key must be supplied; region defaults to `us-west-2`.

### 12.5 Vercel

Both frontends deploy to Vercel in demo mode (section 11.1). Per `DEPLOY_VERCEL.md` in each app: import the repo, set the Root Directory to `web/labeler` or `web/admin` (framework Next.js, from `vercel.json`), set **no** environment variables, deploy; or `npx vercel` / `npx vercel --prod` from that directory. To connect a real backend later: set `CORPUS_API_URL` (no trailing slash) in the Vercel project and redeploy.

---

## 13. Testing strategy and results

### 13.1 Layers

| Layer | Where | What it does | Needs |
|---|---|---|---|
| Module tests (builders) | `corpus/*/tests/` | Each builder's own tests, against throw-away databases from `corpus/common/testing.py` `temp_cluster(n_shards)` (fresh identity + N shard databases, unique Redis prefix, topic and resource prefix, dropped afterwards) | RAM test Postgres on 16531, Redis, sometimes Redpanda, LocalStack, OpenSearch, Docker |
| Unit tests | `tests/unit/` | No network: ids and bucket uniformity (chi-square over 100k hashes), error mapping vs openapi, payload schemas, comparers at exact thresholds, API through fakes, the connection-death classifier | nothing |
| Integration tests | `tests/integration/` | One session-scoped real stack: `temp_cluster(4)`, real `create_app` + lifespan over an httpx ASGI client, outbox relay, `identity-ladder` consumer and OpenSearch read-model consumer | Full compose stack |
| Invariant checker | `tests/invariants/check.py`, self-test `test_check.py` | Reads every shard, identity, the harness's `acks.jsonl`, metrics ids and audit lines; reports I1 to I12, and I13 for an export file with `check_export` (`docs/contracts/invariants.md`). Self-test: a clean real run passes, then one seeded violation per invariant must be reported. | Postgres |
| Property tests | `tests/property/test_stateful.py` | A Hypothesis `RuleBasedStateMachine` that predicts every response and the DB state of every task after every step, including duplicated and reordered ladder delivery and real bucket moves; full checker at teardown | Postgres, Redis |
| Race tests | `tests/race/` | Multi-process races against real services: claim storm, submit floods, review/admin double decides, claims through live fences, two relays at once, regressions for FINDING-001/002 | Postgres, Redis, Redpanda |
| Stress harness tests | `stress/tests/`, `stress/seed/tests/`, `stress/chaos/tests/` | diskguard, plans, an e2e run against `stress/tests/fake_api.py`, seeder and snapshot, chaos actions | Docker, Postgres |
| Frontend tests | `web/labeler/tests/`, `web/admin/e2e/`, `*.test.ts` | Vitest unit tests and Playwright e2e | Node, Chrome |

Every race and property test ends with the full checker (zero violations and zero extra), and any exception that is not a `CorpusError` fails the test (`handoff/property-race-tests.md`).

### 13.2 The thirteen invariants

From `docs/contracts/invariants.md`; checked by `python -m tests.invariants.check --identity <dsn> --run <run_dir> [--metrics ...]`.

| ID | Invariant |
|---|---|
| I1 | No lost acknowledged write: every 2xx submit, review or resolve exists afterwards, on the shard that owns its bucket |
| I2 | No duplicate effects: ≤ 1 label per task; ≤ 1 approved and ≤ 1 reversal ledger row per task; replays return the first body; score events unique; consumer effects applied once |
| I3 | Single winner per lease: the accepted label's token matches a lease row of that worker; tokens strictly increase |
| I4 | Nobody checks their own work: reviews, pairs and excluded workers |
| I5 | Every task reaches a final or properly waiting state at quiescence |
| I6 | Single bucket ownership: each of 4,096 buckets active on exactly one shard, matching the map |
| I7 | Outbox completeness: nothing unpublished at quiescence; every event id reached the topic |
| I8 | Ladder correctness: status equals a replay of score events; cut-off workers' work rechecked; no label created later than status change + 2 × TTL |
| I9 | Double-label rate within 3σ of the configured rate |
| I10 | Every disagreement and every rejection reaches an admin |
| I11 | Ledger matches state; gold never in the ledger |
| I12 | Append-only tables reject UPDATE/DELETE outside maintenance; row counts never decrease except on a cleaned source |
| I13 | An export file agrees with the database: documented fields, no worker / reviewer / admin id, one line per approved work task, the applied correction else the original (`check_export`; decision #87) |

Scale: **builder measurement** (`handoff/property-race-tests.md`) of 20 s on a 1M-task shard, linear in rows. In experiment C it ran over 53.4M tasks.

### 13.3 Test counts (final full suite)

The full run of `pytest` (testpaths `tests` and `corpus`, `pyproject.toml`) after the UI stage step 10 collected **986 tests: 986 passed, 0 xfailed** (the per-file counts below are from the earlier 603-test tree and are not refreshed).

| Area | Files | Tests |
|---|---|---|
| API (HTTP via fakes, CLI, FINDING-304/305 fixes) | `corpus/api/tests/test_http.py` 32, `test_fix_304_305.py` 33, `test_cli.py` 4 | 69 |
| Routing | `corpus/core/routing/tests/test_router.py` | 12 |
| Task engine | `corpus/core/tasks/tests/test_engine.py` 22, `test_unit.py` 31 | 53 |
| Review and admin | `corpus/core/review/tests/test_review_admin.py` | 31 |
| Consensus comparers | `corpus/core/consensus/tests/test_comparers.py` | 26 |
| Identity and ladder | `corpus/identity/tests/test_ladder.py` 19, `test_stale_read.py` 1 | 20 |
| Rebalancer | `test_crash_resume.py` 1, `test_failures.py` 5, `test_lost_lock.py` 3, `test_move_concurrent.py` 2, `test_outbox.py` 2, `test_policy.py` 7, `test_provisioner.py` 3, `test_throttle.py` 7 | 30 |
| Events | `corpus/events/tests/test_consumers.py` 11, `test_relay.py` 6, `test_metrics_writes.py` 4 | 21 |
| Ingest | `corpus/ingest/tests/test_ingest.py` | 10 |
| **Module tests subtotal** | | **272** |
| Unit | `tests/unit/`: `test_ui_schemas.py` 88, `test_ui_ids.py` 34, `test_ui_comparers.py` 33, `test_ui_api_fakes.py` 31, `test_conn_death.py` 31, `test_ui_errors_idem.py` 15 | 232 |
| Integration | `tests/integration/`: `test_it_routes.py` 36, `test_it_flow.py` 11, `test_it_misc.py` 10, `test_it_rules.py` 8, `test_it_zz_events.py` 1 | 66 |
| Invariant checker self-test | `tests/invariants/test_check.py` | 23 |
| Property | `tests/property/test_stateful.py` | 1 |
| Race | `tests/race/`: `test_claim_storm.py` 1, `test_submit_races.py` 2, `test_review_admin_races.py` 2, `test_fence_relay.py` 2, `test_findings.py` 2 | 9 |
| **Total** | | **603** |

**No xfailed tests.** The former strict `xfail` (FINDING-102, `test_status_change_publishes_worker_status_changed_event`) now passes: the API's ladder has a publisher (UI stage step 7), so `WorkerStatusChanged` reaches the events topic from admin actions too, and the marker was removed.

**Tests outside the 603:**

| Suite | Count | Source |
|---|---|---|
| `stress/` harness (diskguard, plans, e2e against a fake API) | 20 test functions | `stress/tests/*.py`; `handoff/load-harness.md` |
| `stress/seed/tests/` | 14 test functions | `test_seed_gen.py` 12, `test_seed_snapshot.py` 2 |
| `stress/chaos/tests/` | 12 test functions | `test_chaos_actions.py` |
| Labeler Vitest | 23 | `handoff/web-labeler.md` (`tests/unit/outbox.test.ts`, `geometry.test.ts`) |
| Labeler Playwright | 15 (handoff); 17 in demo mode (commit `ce62ef9`) | `tests/e2e/labeler.spec.ts` has 15 tests, `demo-login.spec.ts` 2, `landing.spec.ts` 1, `screenshots.spec.ts` 3 |
| Admin Vitest | 12 | `handoff/web-admin.md` (`src/lib/resolve.test.ts`, `util.test.ts`) |
| Admin Playwright | 4 (handoff); 6 in demo mode (commit `ce62ef9`) | `e2e/admin.spec.ts` 4, `demo-login.spec.ts` 2, `screenshots.spec.ts` 1 |

These were not rerun for this document.

### 13.4 Notable test scenarios

- **Claims**: 50 claimers on 20 tasks, each leased exactly once; 1,000 claimers × N rounds on one task, exactly one winner (`tests/race/test_claim_storm.py`, rounds set by `CORPUS_RACE_ROUNDS`, default 200).
- **Submits**: 200-way floods across 4 processes. Same key → 1 OK plus identical replays; distinct keys → 1 OK plus `INVALID_STATE`; same key with two bodies → replays plus `IDEMPOTENCY_CONFLICT`; strangers → `LEASE_MISMATCH`; submit vs 1 s lease expiry vs sweeper vs re-claimers.
- **Moves under load**: 40 workers claim and submit through 5 real rebalancer moves with a widened fence; 165 submits landed inside fenced windows, all completed (some after a same-key retry), no lost acks.
- **Crash resume**: the rebalancer is crashed at 12 points (after each effect, and between each effect and its phase record) and in the middle of an abort (`corpus/rebalancer/tests/test_crash_resume.py`).
- **Lost advisory lock**: two drivers of one bucket after the lock's connection dies (`test_lost_lock.py`, FINDING-252).
- **Ladder**: 300 labels across 4 shards for probation; probation → cut-off; a bucket moved into a finished cursor caught by the verify pass; crash mid-page; concurrent saga runners; late approvals.
- **Poison inputs**: NUL, NaN, huge integers, NUL in keys, huge tokens → 422, never 500.

---

## 14. Stress experiments A to G

### 14.1 Method

Sources: `reports/stress-test.md`, `stress/results/summary/`, `handoff/breaker.md`, `stress/results/BREAKER_PROGRESS.md`.

- **Who.** A separate adversarial agent (the "breaker") that did not write the code ran every experiment and invented further attacks. It wrote findings, not fixes.
- **Machine.** One M1 Max laptop, 10 cores, 64 GB RAM; Docker capped at 8 CPUs and 32 GB (decision #24); shared with other agents' jobs and renders. Background load is recorded per run.
- **Stack.** The real compose shards (`fsync=on`, `synchronous_commit=on`) for A, B, C, E, F, G and the attacks. D used the RAM test Postgres, so it proves correctness only, never durability. The API ran as k3d pods behind Traefik (one uvicorn worker per pod, 1 CPU limit).
- **Load.** Locust on the host (`stress/locustfile.py`, 4 processes, `nice -n 5`) with 90/9/1 labeler/reviewer/admin users, think time up to 100 ms, 5% same-key replays, 1% deliberately late submits, 2% concurrent double submits, 2% releases. Project lease 6 s. 503s and timeouts are retried with the same key.
- **Evidence.** Every 2xx mutating response is appended to `acks.jsonl` after it is received. `stress/recorder.py` writes a per-second `timeseries.csv`. `acks_s` (acknowledged mutating actions per second: submits, reviews, resolves, releases; not claims) is the "actions/s" headline.
- **Correctness.** After each run, at quiescence and at ladder consumer lag 0, the invariant checker runs over all acks.
- **SSD.** Every run executes under `python -m stress.diskguard run --phase ...` (`stress/diskguard.py`), which records the device-wide write counter every 10 s, pauses at the soft cap (exit 3) and stops everything at the hard cap (exit 4).

### 14.2 Results

#### A. Capacity of one shard

| | First run (before the FINDING-300 fix) | Rerun on the fixed image |
|---|---|---|
| Runs | Ramp `stress/results/A/20261130T154512Z`; hold `F/20261130T155620Z` | Ramp `A/20261130T192749Z`; hold `F/20261130T193049Z` |
| Setup | 1 shard, 6 API pods pinned | Same; shard held a 200k-asset seed + 300k backlog |
| Ramp | ≈200 acks/s at 40 users, ≈240 at 60; stopped at 80 users (p99 450 ms) | 194 (40u), 246 (60u), 289 (80u), **310 (100u), 323 (120u)**; stopped at 140 users (p99 310 ms, 330 acks/s) |
| 5-min hold at 50 users | 214 acks/s mean, request p99 150 ms, p50 55 ms; 1 error (502 keep-alive race) | **223.6 acks/s, p99 120 ms, 0 errors**, load average 12.7 |
| Checker | 0 violations over 191,924 epoch-A acks (no output file kept) | 0 violations for the stress project; 3 I9 flags on seeded projects (seeder mix, not the platform) |
| Labelers at 1 action / 30 s | ≈6,400 | **≈9,600** (report); 9,300 to 9,700 (`headline.json`) |

Interpretation (`handoff/breaker.md`): this is a **lower bound**. The shard used about 1 of 8 CPUs; the limit was the request path on the laptop (Python API, Docker Desktop networking). A host-run API with 8 uvicorn workers reached about 350 acks/s in a diagnostic (no run directory kept).

#### B. Self-scaling demo

Run `stress/results/B/20261130T170252Z` (after the FINDING-300 and 301 fixes). Fresh reset, 1 shard, 1 API pod, HPA 1 to 8 at 60% CPU, rebalancer on (`stress/results/epoch-B2/rebalancer.env`: split at > 480 xact/s sustained 30 s, p95 and in-flight components neutralised, move batch 256 × concurrency 8). Load 6 → 60 users in 5 steps of 60 s, 900 s peak, 300 s drop.

| Measure | Value |
|---|---|
| Duration | 1,567 s (`b_summary.json`); 1,556 s in the narrative |
| Errors | **0** total; 0 during the 296 s with migrations in flight; 0 within 5 s of a pod change |
| API pods | 1 → 2 (36 s) → 3 (97 s) → 5 (152 s) → 6 (183 s) → 8 (213 s); down to 5 (1,311 s), 3 (1,327 s), 2 (1,342 s), back to 3 (1,448 s) and 2 (1,488 s) |
| Shards | 1 → 2 (171 s) → 3 (372 s) → 4 (540 s) |
| Bucket moves | 3,584 |
| Fence | p50 184 ms, p95 315 ms, p99 466 ms, max 1,739 ms |
| Throughput by stage | 34.5 (base), 60.2, 94.3, 105.8, 127.6, 228.8 (ramp steps), **196.6 (peak)**, 36.0 (drop) acks/s; per-second peak 264 |
| Checker | 0 violations over 226,916 acks, quiescent |

Caveats: throughput did not rise with more shards (about 200 acks/s at peak in both B runs), because the laptop, not the shard, was the limit. The final layout was lopsided: shard-0 1,024, shard-1 2,048, shard-2 512, shard-3 512 buckets (FINDING-303, fixed afterwards and not re-run). The earlier run B1 (`B/20261130T161407Z`) stalled at 1 → 2 (FINDING-301) and had 17 errors around pod scale-down (FINDING-300). Chart data: `stress/results/summary/b_timeseries.csv`.

#### C. Metadata at about petabyte size

**Measured, confounded, not quotable as capacity.**

| | Baseline (200k assets + 300k backlog) | C (17.8M assets / 53.4M tasks, 70 GB) |
|---|---|---|
| 5-min hold, 50 users | 223.6 acks/s | 23.6 acks/s |
| p50 / p95 / p99 | 50 / 95 / 120 ms | 930 / 1,800 / 2,800 ms (max 10.4 s) |
| Errors | 0 | 16 submit 409s in the first 5 s (stale leases from warm-up) |
| Ramp | 140 users before p99 > 300 ms | stopped at the first step, 40 users, p99 8.1 s |
| Host load average | 12.7 | 32.5 (15-minute 43) |

Runs: ramp `A/20261201T021431Z`, hold `F/20261201T021504Z`, run by the user with `stress/run_C_user.sh` (decisions #40 and #41).

**Why confounded.** Two effects overlap and cannot be separated without a rerun: the cache was cold (70 GB of data against 1 GB `shared_buffers`), and other agents' CPU-heavy jobs ran at the same time. The claim query itself runs in **1.9 ms** at 53M tasks (EXPLAIN ANALYZE, index-ordered), so the index path is not the cause.

**What it does show.** The data model and indexes work at this size, and correctness holds: the checker over 53.4M tasks found only the 3 known seed I9 flags (0.1059 to 0.1061, a seeder-mix vs checker-denominator mismatch); I1 to I8 and I10 to I12 were clean.

**Not done.** The 20M-asset seed stopped at about 17.8M (89%) to save time (decision #41). The 304/305 live check needs at least 2 shards and was not run. A split of a petabyte-sized shard was not attempted. **Next step**: rerun only the C hold on a quiet machine after a warm-up pass with `shared_buffers` at 8 to 16 GB (about 15 minutes, almost no SSD writes).

Note: `stress/results/summary/headline.json` still says C was "not measured", because it was built before C ran. `reports/stress-test.md` and `BREAKER_PROGRESS.md` step 8d are current.

#### D. Races

`CORPUS_RACE_ROUNDS=1200 pytest tests/race` (`stress/results/D/20261130T164126Z/pytest.log`, RAM Postgres, 4 temp shards): **9 passed in 1,140 s**. Claim storm: **1,200 rounds × 1,000 concurrent claimers on one task (4 OS processes) = 1.2M claims → exactly 1 winner and 1 lease row per round** (0.92 s per round). Duplicate-submit floods, submit vs lease expiry vs sweeper, review/admin double decides, fence races and a double relay all ended with 0 violations. The FINDING-002 regression test passes. 10,000 rounds (the SPEC's number) were not run: about 2.5 h at 0.92 s per round; 1,200 fitted the 60-minute budget.

#### E. Chaos under load

Three runs on 4 shards, 6 pods pinned, 50 users, lease 6 s:

| Run | Faults | Acks | Result |
|---|---|---|---|
| E1 `E/20261130T173112Z` (`stress/attacks/plan_E.yaml`) | 10 scheduled, 9 executed: shard-0 latency 300 ms; `kill` shard-0; Redpanda restart; shard-0 reset_peer; `kill` Redis; `stop` identity 20 s; shard-0 timeout; `kill` shard-1; `pause` shard-2. The `api_pods` delete failed because every pod was unready at that moment (FINDING-304). | 89,795 | Checker ok on the rerun at ladder lag 0 (the first pass had 2 I8 false positives while the ladder was still catching up) |
| E2 `E/20261130T174331Z` (`plan_E2.yaml`) | 3 API pod deletions (2, 3, 2 pods), Redpanda **stopped 180 s** | 90,550 | 0 errors; checker ok |
| E3 `E/20261130T183623Z` | 314 random bucket moves with **104 movers SIGKILLed** at random phases, 3 churn loops | 60,281 | 0 failed re-drives, 0 client errors; all 4,550 migrations `cleaned`; checker ok |

**Totals: 14 scheduled faults, 13 executed, plus 104 mover SIGKILLs; 0 acknowledged writes lost over 240,626 acks.** Infrastructure recovered within about 30 s per fault, except the deliberate 180 s Redpanda stop in E2 (183 s infra, 186 s client, 0 client errors).

Per-fault recovery (`stress/results/summary/e_chaos.csv`):

| Fault | Infra recovery (s) | Client recovery (s) | Errors in window |
|---|---|---|---|
| shard-0 latency | 30.0 | 0 | 0 |
| kill shard-0 | 10.0 | **73** | 3,222 |
| Redpanda restart | 22.9 | 23 | 0 |
| shard-0 reset_peer | 10.0 | 10 | 5 |
| kill Redis | 5.8 | 6 | 0 |
| stop identity | 23.3 | 24 | 1,721 |
| shard-0 timeout | 10.0 | 0 | 0 |
| kill shard-1 | 9.4 | 10 | 31 |
| pause shard-2 | 12.6 | 13 | 8 |
| API pods ×3 (E2) | 2.9 to 5.3 | 0 to 3 | 0 |
| stop Redpanda 180 s (E2) | 183.3 | 186 | 0 |

Error windows overlap, so the counts do not add up to the narrative's 5,006 unexpected errors in E1. The errors were: full-fleet 503 outages when one shard was recovering (FINDING-304), 6 × HTTP 500 on a shard crash (FINDING-305), and 26 submit 409s (`LEASE_EXPIRED`) during database stalls, which the breaker verified were not applied writes (`stress/attacks/unacked_keys.py`). `docker kill` is a process crash (SIGKILL), **not** a power loss.

#### F. Double labeling

Run `F/20261130T175718Z`: 4 shards, 50 users, 600 s, 20% injected disagreement (`--disagree 0.2`), admins approve. Measured from the databases (`f_db.json`):

| Measure | Value |
|---|---|
| Label submits | 77,970 |
| Double-label children | 7,762 → **9.955%** (Wilson 95% CI 9.747% to 10.167%) |
| Consensus pairs | 7,767: 6,180 agreed (79.6%), 1,587 disagreed |
| Disagreements with a dispute on both tasks | **1,587 / 1,587 = 100%** |
| Errors / checker | 0 / ok |

The 79.6% agreement rate reflects the injected disagreement on synthetic labels, not real labeler quality.

#### G. Ingest

Runs `G/20261130T181*` (LocalStack S3/SQS/DynamoDB, ffprobe and ffmpeg thumbnails, 4 real shards, ~1 KB JPEGs, 2,000 files per run, load average about 15):

| Workers (8 in flight each) | Steady files/s | Wall-clock files/s |
|---|---|---|
| 1 | **40.84** | 39.15 |
| 2 | 51.97 | 49.1 |
| 4 | 52.6 | 49.68 |
| 50% video mix | 38.6 messages/s, 19.4 new assets/s (duplicates deduped by hash) | |

0 messages went to the DLQ. The plateau is LocalStack and the host, not the worker. One run (`G/20261130T181030Z`) failed with an asyncpg `DataError` and has no result. The harness's ingest hook passed flags `corpus.ingest synth` does not accept, so the breaker used `stress/attacks/g_ingest.py`.

**Projection (not measured)**: 40 files/s per worker ≈ 3.5M files/day; 10 TB/day of 2 MB images = 5M files/day ≈ 58 files/s ≈ 2 workers (3 for headroom). Assumes per-file cost dominates for files up to about 1 MB. Video is byte-bound (download, SHA-256, copy, MediaConvert), which was not measured.

### 14.3 Invented attacks (all ended with 0 checker violations)

From `stress/results/BREAKER_PROGRESS.md` steps 9a and 9b: 22 poison body, header and ref cases (no 5xx); 60 rounds × 40 concurrent submits on one lease; one idempotency key reused across 150 tasks; lease-edge submits at −0.3 to +0.3 s around expiry with a thief re-claiming 3,213 times (none accepted late); 80 disputes × 30 concurrent resolves; empty-queue claim storms; slowloris; a cut-off during a rebalance (probation → cut-off under bucket churn with movers SIGKILLed mid-saga); the last 30,000 events re-produced in reverse and shuffled (ladder counters unchanged); Kafka down 3 minutes; Redis, identity and shard kills; Toxiproxy latency, reset and timeout.

Low-severity notes not filed: pydantic's lax mode accepts `lease_token: "1"` (a string) and duplicate JSON keys (last wins).

### 14.4 SSD writes

| Measure | Value | Source |
|---|---|---|
| Original budget | 300 GB target, 500 GB soft cap, 1 TB ceiling | `docs/SPEC.md`, `docs/contracts/ssd-budget.md` |
| Raised by the user | "don't go over 3 TB" (decision #23), then past 3 TB (#40), then up to 10 TB (#41) | `docs/decisions.md` |
| At breaker start | ~293 GB since baseline | `handoff/breaker.md` |
| Before the 20M seed | 639.6 GB | `handoff/breaker.md` |
| 20M seed | +1,863.7 GB in 3,542 s (≈110 KB per asset, FINDING-307); soft cap hit at 2.503 TB | `findings/307-...md`, `disk_ledger.csv` last line |
| Unattributed gap | +772 GB while no breaker process ran | `BREAKER_PROGRESS.md` step 8b |
| Final | **3.679 TB** device-wide since the baseline; free space at the end 240 GB | `reports/stress-test.md` |

The disk guard reads the **device-wide** counter, so these totals include every other program on the Mac. `reports/stress-test.md` says about 0.77 TB came from programs other than Corpus; `stress/results/summary/README.md` notes that the breaker log calls the same 772 GB "not attributable" and that a figure of 3.279 TB in the brief appears in no repo file (the log says 3.276 TB). The summary's SSD figures stop at 2.503 / 3.276 TB because it was built before C. Largest single cause during the breaker phases: the metrics consumer rewriting its file every 2 s (FINDING-306, ~37 MB/s).

---

## 15. Findings 001 to 307

23 findings in `findings/`. Numbering: 001 to 002 from the property and race test author, 100 to 102 from the unit and integration test author, 200 to 205 from the core correctness reviewer, 250 to 253 from the distributed-systems reviewer, 300 to 307 from the breaker's live stress runs. Each file has a reproduction, the contract clause broken, and (for most) a "Fixed" section.

Status key: **Fixed, verified live** = re-checked in a stress run. **Fixed, tests** = fixed with unit, integration or race tests, not re-checked live. **Partly fixed** = see note.

| # | One line | Severity | Status | Basis |
|---|---|---|---|---|
| 001 | Concurrent claims got 204 while tasks were claimable (claim locked 8 rows to lease 1) | liveness | Fixed, tests (duplicate of 101) | File header; decision #20; regression test `tests/race/test_findings.py` |
| 002 | The lease-cap self-healing dropped live leases after a bucket move (stale non-ownership-checked read) | low | Fixed, tests | File "Fixed" section; decisions #30/#31; regression passes in D. `handoff/property-race-tests.md` still says "open" (stale). |
| 100 | Non-canonical refs and sha256 strings accepted; a negative bucket leaked as a retryable 503 | low-medium | Fixed, tests | Decision #22; strict regexes in `corpus/common/ids.py` (the file has no "Fixed" section) |
| 101 | Contract defect: the claim query locked up to 8 candidates, so concurrent claimers saw 204 | low | Fixed, tests | Decision #20; `LIMIT 1` in `_CLAIM_SQL`; `behavior.md` §3 updated (no "Fixed" section in the file) |
| 102 | `WorkerStatusChanged` was never published | medium | **Fixed** | Decision #21 wired the publisher into the ladder process and the UI stage step 7 into the API's ladder; the integration test no longer carries an xfail. |
| 200 | Probation ended ("flagged") before probation-time labels were confirmed, so a worker with 2+ bad labels could dodge cut-off | high | Fixed, tests | Decision #30; `_probation_outcome` gate in `corpus/identity/sagas.py` |
| 201 | Worker status was read once, before a 7 s retry window, so labels landed long after cut-off | medium | Fixed, tests | Decision #25; `corpus/common/status_guard.py`; fixed in d9d7483 |
| 202 | Identity unreachable on a cache miss gave 500 instead of 503 | low-medium | Fixed, tests | Decision #27; fixed in d9d7483 |
| 203 | Release replays did not send `Idempotent-Replay: true` | low | Fixed, tests | Decision #26; `release()` returns the replay flag |
| 204 | bbox/segment comparers matched across classes, giving false disagreements and false gold failures | low-medium | Fixed, tests | Decision #29; class-aware matching, comparer version 2; fixed in 5a1cdcf |
| 205 | Review/admin accepted inputs the engine rejects (huge token, NUL in reason/note) → 500 | low | Fixed, tests | Decision #28; fixed in d9d7483 |
| 250 | A ~3 s transient outage dead-lettered and committed ladder events, losing ladder facts for good | high | Fixed, tests | Decision #35; transient errors retry forever; `dlq-replay` command; fixed in ecf54c4 |
| 251 | Reads through a stale router returned "not found" after a bucket move, so probation rejections were miscounted | medium | Fixed, tests | Decision #31; `bucket_read` / `assert_bucket_readable` |
| 252 | `_abort` unfenced before re-checking the phase; after advisory-lock loss a bucket could end up active on two shards | medium | Fixed, tests | Decision #32; guarded abort under identity row locks; fixed in 1f87015 |
| 253 | A catch-up pass hit `disputes_one_open_per_task` on out-of-order commits; only FK errors fell back to a full pass | low | Fixed, tests | Decision #32; catches `IntegrityConstraintViolationError`; fixed in 1f87015 |
| 300 | API pod scale-down returned 502 (keep-alive race, no drain) | medium | **Fixed, verified live** | Decision #36; B final 0 errors; E2 0 errors |
| 301 | The rebalancer throttle stalled the split forever under load (last-writer-wins p95 baseline) | high | **Fixed, verified live** | Decision #37; B final split 1 → 2 at 171 s |
| 302 | `deploy/api.Dockerfile` did not parse (CMD split without `\`) | high (deploy) | Fixed | `\` present on line 12; the B image was built from a copy with the same one-character fix; a build from `main` was not re-run in the summary |
| 303 | The split policy picked a near-arbitrary shard → lopsided layout (shard-0..3 = 1,024 / 2,048 / 512 / 512; the finding title lists it as 2048/1024/512/512) | low | Fixed, tests | `handoff/fix-303.md`; `choose_hot` near-tie break wired in `_maybe_split` (bucket counts only; DB size not passed) |
| 304 | One recovering shard (or identity) made every API pod unready → full outage | high | Fixed, tests; **not checked live** | Decision #38; `pools_ready`; needs ≥ 2 shards, C ran on 1 |
| 305 | A shard crash mid-transaction returned HTTP 500 instead of 503 | medium | Fixed at the API, tests; **not checked live**; router follow-up open | Decision #38; `is_connection_death` in the API middleware. `map_db_error` in `router.py` does not use it, so non-API processes still see raw errors and a claim does not fail over to the next shard within the same request. |
| 306 | The metrics consumer rewrote its whole JSON every 2 s (~37 MB/s of SSD writes) | medium | Fixed, tests | `handoff/fix-306.md`; journal + sidecar |
| 307 | The 20M seed wrote ~110 KB per asset to the SSD (≈8× the estimate) and tripped the soft cap | high (SSD) | Fixed, tests; not re-verified by a rerun | `handoff/fix-307.md`; device-byte tripwire and estimate |

Not filed but worth knowing (from reviewer and breaker notes):
- An admin can resolve a dispute about their own label (no `resolved_by ≠ labeler` check; v0 header auth).
- An approved `gold_failed` dispute leaves the worker `trial_failed` with no ladder path back.
- Per-aggregate event order is not preserved across a bucket move or with two relays per shard; the read model is order-independent, the ladder was not audited for order sensitivity.
- The rebalancer counts copied outbox rows on the target as new writes (policy only).

---

## 16. Decisions log highlights

`docs/decisions.md` is an append-only log of 41 rulings, all dated 2026-11-30. Most were made by the orchestrator on the user's behalf while merging builders' work; five record the user's own words.

### 16.1 Rulings made on the user's behalf

**Product and ladder rules** (these change what the business rules mean; the report asks the user to confirm or overrule them):

| # | Ruling |
|---|---|
| 3 | An admin-approved gold task writes no ledger row (invariant I11 wins over the §6 wording) |
| 4 | A recheck reject adds an export exclusion even if the work was never paid (a bad label must never be exported) |
| 9 | Probation rechecks only labels created up to `not_before`; later labels are 100% reviewed at submit |
| 10 | "Additional bad" during probation = confirmed recheck failures **plus** confirmed rejections of labels submitted during probation |
| 11 | Gold labels are not rechecked on probation or cut-off |
| 12 | Cut-off rechecks everything again, including what probation just rechecked (the user asked for ALL work) |
| 13 | An approval that lands after a cut-off saga finished still queues a recheck |
| 33 | For a probation worker, a blind double label that agrees counts as a passed check (no separate review) |
| 37 | The rebalancer's minimum-progress guarantee may move buckets while throttled; split liveness beats "moving never doubles latency" |

**API and contract adjustments:**

| # | Ruling |
|---|---|
| 1 | Header errors return 400 `BAD_REQUEST` (not an `ErrorCode`) |
| 2 | No Idempotency-Key on claim and create-worker |
| 5 | `WorkReversed` is emitted when a reversal row is written |
| 6 | Dispute listing scans shards; the OpenSearch read model is not wired into the API yet |
| 7 | `MAX_ACTIVE_LEASES` is a self-healing Redis ZSET, best effort |
| 8 | Audit may contain a duplicated batch after a restart; count lines distinct by `event_id` |
| 14 | `with_bucket` maps database errors to contract errors (UniqueViolation passes through) |
| 15 | Release emits `LeaseExpired`; failed gold emits `DisputeOpened`; follow-up tasks emit `TaskCreated`; comparer stored as `name@version` |
| 16 | Idempotency keys are scoped per `(worker_id, bucket, key)` |
| 17 | The router retries `WrongShard` until a 7 s deadline (at least 5 attempts) |
| 18 | Optional `fenced_recopy="diff"`; the default stays a full re-copy |
| 19 | Test databases moved to a RAM-backed Postgres (`cpx-testpg`, 16531, `fsync` off) after test churn wrote ~184 GB to the SSD in 1.6 h |
| 34 | Redis client `max_connections` defaults to 64 (`CORPUS_REDIS_MAX_CONNECTIONS`) |

**Bug-fix rulings:** #20 (FINDING-101), #21 (102), #22 (100), #25 (201), #26 (203), #27 (202), #28 (205), #29 (204), #30 (200), #31 (251 + 002), #32 (252/253), #35 (250), #36 (300), #38 (302 to 307).

### 16.2 The user's own rulings

| # | Ruling |
|---|---|
| 23 | Raised the SSD ceiling: "don't go over 3 TB" (diskguard soft 2.5 TB, hard 2.9 TB; full 20M seed allowed) |
| 24 | Cap Docker at 8 CPUs for the breaker phase, because another agent shares the Mac |
| 39 | At 2.51 TB of 3 TB: finish the 20M seed, but first pause all heavy compute; resume only on the user's word |
| 40 | "Yes, go past 3 TB": finish the seed, build indexes, run C (caps soft 4.3e12, hard 4.5e12) |
| 41 | "the time is the bigger issue you can go up to 10 tb": do not finish 20M; index the ~17M-asset shard and run C there (caps 9.5e12 / 9.9e12); capped steps run by the user |

The SPEC also records earlier user decisions: Docker memory raised to 32 GB, one AWS region for now, the SSD protection rule, and that payments are deferred.

---

## 17. Known gaps and next steps

### 17.1 Measurement gaps

| Gap | Why it matters | Next step |
|---|---|---|
| **Experiment C is measured, confounded, not quotable** | Latency at petabyte-sized metadata is unknown | Rerun only the C hold on a quiet machine, after a warm-up pass, with `shared_buffers` 8 to 16 GB (about 15 minutes; almost no SSD writes; the seed exists) |
| **FINDING-304 and 305 not checked live** | Both are high or medium availability fixes validated by unit tests only | Kill one shard of a ≥ 2-shard stack under load and confirm pods stay ready and clients get 503 + Retry-After, not 500 |
| Splitting a petabyte-sized shard | Unknown whether ~60,000-row buckets move inside the 5 s fence budget | Attempt a split on the seeded shard; consider `fenced_recopy=diff` |
| Throughput above the laptop's limit | A and B are lower bounds set by the laptop's request path | Measure on AWS staging |
| 10,000-round claim storm | D ran 1,200 rounds | Run overnight if the SPEC number matters |
| I2's OpenSearch and audit clauses | The admin and audit consumers were not running in the stress runs | Run them during a stress run |
| Byte-bound ingest | G used ~1 KB files | Measure MB- and GB-sized files |

### 17.2 AWS staging

Nothing has run on AWS. A small staging environment from the same Terraform (SPEC) is needed for: real Aurora failover and Serverless v2 scaling, Karpenter adding nodes, CloudFront signed URLs, AWS FIS chaos (pod kills, Aurora failover mid-write, network partitions), and full-scale load tests. Before that:
- implement `AuroraProvisioner` (`corpus/rebalancer/provision.py`, currently `NotImplementedError`) and make the CLI choose it;
- decide `shard_count` (Terraform defaults to 4; the SPEC starts at 1);
- add a remote state backend and real sizes;
- point the KEDA trigger at the right workload (it scales the relay on the ladder's lag).

### 17.3 Code follow-ups

| Item | Where |
|---|---|
| Use `is_connection_death` in the router's `map_db_error`, so non-API processes and claim failover treat connection death as `Unavailable` | `corpus/core/routing/router.py` |
| Per-shard lock for pool creation (one hung `create_pool` delays every other shard on a cold pod) | `corpus/common/db.py` `Pools.shard` |
| Give the API's ladder a publisher, or move the FINDING-102 integration test onto a ladder with one | `corpus/api/app.py`, `tests/integration/test_it_rules.py` |
| Pass `db_bytes` to `choose_hot` (FINDING-303 follow-up) | `corpus/rebalancer/rebalancer.py` |
| Wire the OpenSearch read model into dispute listing, or update the contract | `corpus/core/review/service.py`, `openapi.yaml` |
| Drop the legacy shared `apistats:{shard}` hash once nothing reads it | `corpus/core/routing/router.py` |
| Presign TTL ≥ lease TTL, or a re-sign endpoint | `corpus/api/app.py` |
| SPEC features with no code yet: read replicas, HLS renditions (MediaConvert), Parquet exports (JSONL export is built, section 5.6b), OpenTelemetry, audit Object Lock, cross-region options | various |

### 17.4 Backend endpoints the frontends need

See the table in section 11.4. In short: list a worker's projects; per-project task config on the lease; `trial_size` in the status view; a real "skip"; self-enrolment; media re-signing; a grace period for offline submits; admin worker list; dispute detail with the asset and competing labels; dispute counts and resolved history.

### 17.5 Real authentication

v0 trusts two headers: `X-Worker-Id` (any UUID) and `X-Admin: 1`. Anyone who can reach the API can act as any worker or as an admin, and the admin dashboard even reads other workers' status by sending their ids. The Vercel demo sign-in (`test`/`test`, `admin`/`admin`) is a published, demo-only gate in front of fake data. Real authentication (identity checks, one account per person, phone or email login per the open business questions) must replace both before any real data is served.

### 17.6 Questions waiting on the stakeholder

`docs/corpus-questions-for-stakeholder.pdf` (built by `docs/pdf_build/build.py`) groups the open business questions: scale targets, vendor data formats and volume, budget, regions, durability (RPO/RTO), data contracts and residency, label consumers, first task types, payments (provider, currencies, whether trial work is paid, clawbacks), ladder numbers, admin team size, identity, compliance, and PWA vs native.

---

## 18. Glossary

| Term | Meaning |
|---|---|
| Ack | A 2xx response to a mutating request (submit, decide, resolve, release), logged by the load harness to `acks.jsonl` after receipt |
| Acks/s | Acknowledged mutating actions per second; the "actions/s" in experiment A |
| Additional bad | Confirmed bad labels during probation beyond the first failure: recheck failures plus confirmed rejections of probation-time labels (ruling #10) |
| Bucket | One of 4,096 fixed slices of the asset space, from the first 12 bits of the SHA-256 |
| `bucket_shard_map` | Identity table mapping each bucket to a shard; the routing truth |
| Breaker | The separate adversarial agent that ran the stress experiments and wrote findings 300 to 307 |
| Catch-up | Copy passes of rows changed since the watermark, to shrink the fenced window |
| Checker | `tests/invariants/check.py`, which verifies invariants I1 to I12 |
| Claim | Leasing the next task from a pool |
| Comparer | Function scoring two labels (or a label and a gold answer): `bbox_iou`, `segment_overlap`, `classify_exact`, `freeform_exact` |
| Cut-off | Ladder status of a worker with multiple confirmed bad labels; may not claim or submit; all work rechecked |
| Demo mode | Frontend build with no `CORPUS_API_URL`: an in-memory fake API, a banner and a demo sign-in |
| diskguard | `stress/diskguard.py`, which meters device-wide SSD writes and pauses or stops runs at caps |
| Dispute | An item waiting for an admin: `consensus_disagreement`, `review_rejected`, `recheck_failed`, `gold_failed` |
| DLQ | Dead-letter queue: `{prefix}-dlq` (Kafka) or `{prefix}-ingest-dlq` (SQS) |
| Double label | A blind second labeling of a sampled label, compared automatically |
| Epoch | Per-bucket counter bumped on every move; `owned_buckets.epoch` must equal the map's |
| Fence | Setting a bucket's `owned_buckets` row to `fenced` on the source; waits for in-flight writers and blocks new ones |
| Fencing token | `tasks.lease_version`; a submit must present the current one |
| Flagged | Ladder status after a clean probation; normal work, flag kept |
| Gold task | A trial task on an asset with a known answer, created per trial worker |
| Idempotency key | Client-chosen key per mutating action; stored with the response in the same transaction; replays return it |
| Identity database | The single global Postgres for workers, routing, projects, sagas and score events |
| k3d | Kubernetes-in-Docker cluster used locally for HPA and KEDA |
| KEDA | Kubernetes event-driven autoscaler (scales on Kafka lag here) |
| Ladder | The labeler progression: trial, standard, probation, flagged, reviewer, cut-off |
| Lease | A time-limited exclusive claim on a task |
| Maintenance mode | `SET LOCAL corpus.maintenance = 'on'`, bypassing append-only and transition triggers; rebalancer only |
| `mod_seq` | Per-shard sequence stamped on every insert and update of a bucketed row |
| `not_before` | Status change time + 2 × status cache TTL; sagas do not scan before it |
| Outbox | Per-shard table of events written in the same transaction as the change |
| `owned_buckets` | Per-shard table saying which buckets that shard may write (`active`, `fenced`, `incoming`) |
| Pool | Claim pool: `label` (label, double_label), `gold`, `review` (review, recheck) |
| Pressure | The rebalancer's per-shard load: the max of five normalised ratios |
| Probation | Ladder status after a confirmed spot-check failure; past work rechecked, new work reviewed |
| Proxy mode | Frontend build with `CORPUS_API_URL` set: `/api/*` is rewritten to the real API |
| Quiescent | Load stopped, leases ended, outbox drained, consumers caught up, no migration in flight |
| Recheck | Re-review of an already approved label during probation or cut-off |
| Relay | The process that publishes outbox rows to Kafka |
| `routing_version` | Global counter bumped on every bucket move; routers poll it |
| Saga | A resumable multi-step job: bucket moves (`bucket_migrations`) and recheck sagas (`sagas`) |
| Shard | One Postgres (Aurora in production) holding the rows of the buckets it owns |
| `SKIP LOCKED` | Postgres option that skips rows another transaction has locked, so claimers never wait on each other |
| Spot check | A random review of a label (default 10%) |
| `StatusGuard` | Helper that re-reads worker status on every retry and before commit (FINDING-201) |
| Sweeper | The loop that returns expired leases to `queued` |
| `task_ref` / `dispute_ref` | Public ids: a letter, 3 hex digits of bucket, 32 hex digits of UUID |
| Trial | First ladder status: the first `trial_size` (100) tasks are gold, and every one must pass |
| `WrongShard` | Internal error when a shard does not own a bucket; the router refreshes and retries |
| `worker_task_index` | Identity read model of which tasks a worker labeled; not authoritative for rechecks |

---

## 19. Appendix: inconsistencies found while writing this document

The code is authoritative in every case below.

| # | Where | Document says | Code or later evidence says |
|---|---|---|---|
| 1 | Brief, SPEC "Controls" | `interfaces.py` is in `docs/contracts/` | It is `corpus/contracts/interfaces.py` |
| 2 | `behavior.md` §0; `router.py` module docstring | Retry `WrongShard` up to 5 times | Retry until a 7 s deadline with at least 5 retries (`WRONG_SHARD_RETRY_BUDGET_S`, decision #17) |
| 3 | `behavior.md` §4 step 1 | Idempotency lookup on `(worker_id, key)` | `(worker_id, bucket, key)` (decision #16; `schema.sql` is updated) |
| 4 | `behavior.md` §4 | Ownership check is step 2, after the idempotency lookup | Submit does lookup, ownership check, row lock, lookup again; review and resolve check ownership first (`bucket_tx`). Same transaction either way. |
| 5 | `openapi.yaml` `/v1/admin/disputes`; `behavior.md` §6 | Disputes listed from the OpenSearch read model | Always a shard scan; the OpenSearch client is ignored (decision #6) |
| 6 | `behavior.md` §9 | A separate `worker-task-index` consumer group | The ladder's handler writes `worker_task_index` |
| 7 | `handoff/router-tasks.md` | Claim uses `LIMIT 8` | `LIMIT 1` (decision #20) |
| 8 | `handoff/api.md` | `/readyz` needs identity + a shard | Identity is not a readiness dependency (FINDING-304); `openapi.yaml` was updated |
| 9 | `reports/stress-test.md` "Not done" | "identity pool creation is serialised behind one lock" | The lock is on **shard** pool creation (`Pools.shard`); the identity pool is created once at start |
| 10 | `reports/stress-test.md` | Findings 001 to 253 are "fixed and covered by tests" | FINDING-102 is now fixed too: the API's ladder publishes and the integration test no longer carries an xfail |
| 11 | `handoff/property-race-tests.md` | FINDING-002 open | Fixed (finding file; D regression passes) |
| 12 | `stress/results/summary/headline.json` | C "not measured"; SSD 2.503 / 3.276 TB | C was measured later (confounded); final SSD 3.679 TB (`reports/stress-test.md`). The summary predates C. |
| 13 | `stress/results/summary/README.md` | `DISKGUARD_PAUSED` is still present | It is deleted in the current working tree (uncommitted), per `git status` |
| 14 | B duration | 1,556 s (narrative) | 1,567 s (`b_summary.json`) |
| 15 | E fault count | "13 faults injected" (report) | 14 scheduled, 13 executed (`headline.json`); `chaos_summary.json` counts 10 injected in E1 including the failed one |
| 16 | Labelers per shard | ≈9,600 (report) | 9,300 to 9,700 (`headline.json`) |
| 17 | The 0.77 TB of non-Corpus writes | Attributed to other programs (report) | "Not attributable" from the breaker side (`BREAKER_PROGRESS.md`); 3.279 TB in the brief vs 3.276 TB in the log |
| 18 | C seed size | `run_C_user.sh` header: ~17.1M assets / ~51.3M tasks | 17,812,864 assets / 53,435,892 tasks after the index build (`BREAKER_PROGRESS.md` step 8d, report) |
| 19 | `schema.sql` comment | Any non-terminal state → `cancelled` | `task_transitions` allows `cancelled` only from `queued`, `leased`, `in_review`, `in_consensus`; no code cancels tasks |
| 20 | `openapi.yaml` vs engine | Idempotency-Key 1 to 128 characters | API enforces 128; the engine accepts up to 255 |
| 21 | `deploy/k3d/manifests/relay.yaml` | KEDA scales the relay on Kafka lag | The trigger watches the `identity-ladder` group, which the relay does not belong to |
| 22 | `deploy/terraform/variables.tf` | `shard_count` default 4 | SPEC: production starts with 1 shard |
| 23 | SPEC architecture | Read replicas, HLS renditions, Parquet exports, OpenTelemetry, audit Object Lock | Not implemented (grep of `corpus/`); a JSONL export job exists since UI stage step 9 |
| 24 | `handoff/fix-303.md` | `choose_hot` should get bucket counts and DB bytes | `_maybe_split` passes bucket counts only |
| 25 | `handoff/web-labeler.md` | Default API target is the fake API on 16810 | Unset `CORPUS_API_URL` means demo mode (`next.config.ts`) |
| 26 | `web/labeler/DEPLOY_VERCEL.md` | Dev sign-in screen "unchanged" | A `test`/`test` demo sign-in was added in front of it (commit `ce62ef9`) |
| 27 | Frontend test counts | Labeler e2e 15, admin e2e 4 (handoffs) | 17 and 6 in demo mode (commit `ce62ef9`); the labeler later gained a landing test (`a66d854`) |
| 28 | `docs/contracts/ssd-budget.md` | Mixed: header says caps are 2.5 / 2.9 TB; table keeps 500 GB / 1 TB "for history" | Later user rulings raised caps further (#40, #41); `stress/diskguard.py` defaults are 2.5e12 / 2.9e12 |
| 29 | Live Vercel URLs | Given in the brief | Not found in any repo file |
| 30 | `web/labeler` | Described as committed at `a66d854` | Uncommitted edits by other agents were in progress at read time (new `app/onboarding/`, `tests/e2e/onboarding.spec.ts`, changed sign-in, i18n, `sw.js`, manifest) |
