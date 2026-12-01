> **READ FIRST — precedence and corrections (orchestrator, 2026-11-30).**
> This file is the approved plan, kept verbatim. Where it conflicts with `docs/contracts/*` or
> `corpus/contracts/interfaces.py`, **the contracts win**. Known corrections:
> - The repo is **`<repo>`**. `~/corpus` is a DIFFERENT, uncommitted
>   project of the user's — never read or write it.
> - Python is **3.13** (not 3.12).
> - **Never run `docker system prune`** (or any global prune). Clean up only with
>   `docker compose -p corpusplat down -v` or label-filtered commands (`docs/contracts/coexistence.md`).
> - Other agents share this machine — follow `docs/contracts/coexistence.md` (ports 16xxx, labels, no kill-by-name).
> - Asset routing is by `bucket_of(sha256)`; full flows in `docs/contracts/behavior.md`.

# Corpus: data labeling platform (features, architecture, build and break-it plan)

## Context
Corpus is a data labeling service, but its labelers are farmers, ranchers, growers and students in the US, Mexico and Colombia (see the landing page artifact "Corpus Landing (Copy)"). Vendors supply the data, mostly images and video, through cloud bucket transfers. People sign up to Corpus to label it; the user calls them "our customers".

v1 has to hold 1 PB, scale itself automatically, never lose data, and stay correct under concurrency, retries and rework. It needs standard tests plus adversarial tests that try to break it.

Payment details and several business rules are waiting on stakeholders, so a PDF of questions for the stakeholder is one deliverable. The other is a working backend core with stress-test results that give concrete numbers ("this supports X"), including a live demonstration of the system scaling itself.

## Decided features
- **Roles:** labeler, reviewer (a promoted labeler), admin/QA team, ops. Nobody ever reviews or double labels their own work, and the database enforces this.
- **Labeler ladder:**
  1. **Trial:** the first 100 tasks are all scored against gold answers with a tolerance per label type (for example, box overlap ≥ 90% and the correct class), and the labeler needs 100% to pass.
  2. **Standard:** random spot checks after that.
  3. **Reviewer:** labelers with a very low failure rate are promoted.
- **Double labeling:** 10% of each person's labels are blind double labeled (configurable per project). The two labels are compared automatically; if they disagree beyond a set tolerance, the item goes to the admin dashboard.
- **Failing a spot check:** the labeler goes on probation and every label they have ever submitted gets checked. One bad result means they're flagged; several means they're cut off.
- **Cut-off:** all of their work ever submitted, approved and unreviewed, is queued for re-review, and bad labels are pulled from exports.
- **Rejected work:** goes to the admin dashboard, and an admin decides what happens. Nothing is reassigned automatically.
- **Task types:** generic. A task type is a versioned JSON schema plus a UI component, so adding one doesn't touch the backend.
- **Devices:** phones on weak connections and laptops. Video streams at adaptive quality, and saves are queued and retried safely.
- **Sensitive data:** no downloads, short-lived signed URLs, watermarking, every access logged, and labelers see only the items assigned to them.
- **Payments:** deferred. v1 keeps an append-only record of approved work so payouts can be added later.

## Architecture (AWS, one region, Python)
- **Blob storage:** S3 holds the images and video, keyed by their SHA-256 hash so each file is stored once. Versioning and Object Lock are on, and storage tiers change automatically as files age.
  - S3's design durability is 11 nines.
  - Cross-region replication is optional; it roughly doubles the storage cost.
- **Ingest:**
  1. The vendor bucket is copied into ours with S3 Batch Operations or DataSync.
  2. Each new file sends an event through SQS to ingest workers.
  3. The workers verify the checksum, read the media's properties, make HLS renditions for adaptive streaming (360p/720p for phones) with MediaConvert, generate thumbnails, and write the metadata row.
- **Correctness:**
  - **Tasks as a state machine:** each task moves through fixed states (queued → leased → submitted → reviewed or disputed → approved or rejected), enforced with database constraints.
  - **Claiming:** a worker claims a task with `SELECT … FOR UPDATE SKIP LOCKED` and gets a time-limited lease.
  - **Lease tokens:** each lease carries a version number, so a submit from an expired lease is rejected.
  - **Retries:** every write carries an idempotency key, so retrying it can't apply it twice.
  - **History:** label versions are append-only and nothing is overwritten.
  - **Events:** they're written to an outbox table in the same transaction as the change, then delivered to Kafka. Delivery can repeat, so every consumer (comparer, scoring, export, audit) has to handle duplicates.
- **Compute:**
  - FastAPI services run on EKS behind an ALB. They keep no state of their own, so new copies can be added at any time. They scale on request rate and CPU, and Karpenter adds machines as needed.
  - Queue workers scale on queue depth with KEDA.
- **Media delivery:** CloudFront with short-lived signed URLs and AWS WAF.
- **Front end:** Next.js. On phones it runs as a PWA (an installable web app) that queues submits in IndexedDB and retries them with idempotency keys.
- **Exports:** versioned Parquet/JSONL snapshots of approved labels, written to S3.
- **Operations:** Terraform for infrastructure, OpenTelemetry for metrics and tracing, and an audit log in S3 with Object Lock.

## Database structure (decided)
Each kind of data goes to a store built for that job, and each service owns its own store. No single database holds or serves everything.

| Data | Store | Why |
|---|---|---|
| Media bytes (images, video), almost all of the 1 PB | S3 + CloudFront | Never stored in a database. S3 already spreads data across many servers, and CloudFront serves users from nearby caches. |
| Asset catalog (hundreds of millions of rows) | DynamoDB, keyed by asset hash | Huge, simple lookups, capacity grows automatically. |
| Tasks, leases, labels, reviews (the correctness core, a few TB at 1 PB) | Sharded Aurora PostgreSQL (Serverless v2), split **by asset** through our own router | Needs real transactions and constraints. |
| Workers, ladder status, scores, bucket map | Separate identity Aurora Postgres | One global record per person. |
| Events between services | Kafka (MSK), fed by an outbox table in each database | The backbone that keeps the stores in sync. Consumers have to handle duplicates. |
| Admin dashboard search and queues | OpenSearch, built from the events | Admin reads never touch the core databases. |
| Hot task queue and cache | ElastiCache Redis | Speed only. It can always be rebuilt from Postgres. |
| Analytics and exports | S3 (Parquet) + Athena | Heavy reads go here, away from production. |
| Audit log | S3 with Object Lock | Tamper-proof. |

### Routing and sharding
- **Buckets:** the asset's SHA-256 hash maps to one of 4,096 fixed buckets, and the `bucket_shard_map` table maps buckets to Aurora clusters.
  - Both labels of a double-labeled asset end up on the same shard, so comparing them stays inside one database.
- **"Give me a task"** goes to the least-loaded shard that has open tasks for the worker's project. This is the user's routing idea.
- **Submits, reviews and admin decisions** go to the shard that owns the asset.
- **Copies of each shard:** each shard has one writer and Aurora read replicas that scale automatically. Reads go to the least-busy replica of the correct shard.
- **Work that spans shards:**
  - A worker's whole history (needed for probation and cut-off rechecks) comes from `worker_task_index` in the identity database, then a fan-out query to each shard.
  - Exports are built from the Parquet copies in S3.
- **Starting size:** 1 shard, with all 4,096 buckets pointing to it.
  - The routing code always runs, even with only 1 shard.
  - CI and the break-it tests run with 4 shards, so the paths between shards are tested before production ever needs them.

### How the system scales itself (2 TB → 1 PB with no redesign)
- **S3:** storage grows automatically and is billed per GB.
- **Each shard:** Aurora Serverless v2.
  - Compute scales up and down in seconds and drops to near zero when idle.
  - Storage grows automatically up to 128 TiB.
  - Read replicas are added and removed automatically.
- **Number of shards:** the **rebalancer** adds them.
  1. It watches each shard's load and size.
  2. When a shard crosses a threshold, it creates a new cluster through the AWS API (locally, it starts a new Postgres container).
  3. It moves buckets to the new shard while the system stays online: copy, catch up, briefly fence writes, switch the route.

### Core tables (each shard)
| Table | What it holds |
|---|---|
| `assets` | hash, S3 key, renditions, project, bucket |
| `tasks` | the task's state, a version number for lease tokens, kind (label, double label, review, recheck) |
| `leases` | task, worker, token, expiry |
| `label_versions` | the label itself; append-only, and records which schema version it follows |
| `reviews` | the reviewer's decision on a label |
| `consensus_pairs` | the two blind labels of a double-labeled item and their comparison score |
| `disputes` | items sent to the admin dashboard |
| `idempotency_keys` | keys of writes already applied, so retries are ignored |
| `outbox` | events waiting to be delivered |

Rules the database enforces:
- Nobody reviews their own work: `reviewer_id <> labeler_id` is a CHECK constraint, combined with a uniqueness rule.
- A task can only move between states along the allowed paths.

### Identity database (global)
`workers`, `ladder_state`, `score_events`, `worker_task_index`, `bucket_shard_map`

Reads are split from writes (CQRS): users and admins read from read models built from events.

**The trade-off:** data in different databases isn't updated in one transaction. When someone is cut off, every shard has to learn about it. Two safeguards cover this:
1. The claim and submit paths check worker status against a cached copy that is refreshed from the event stream.
2. Recheck jobs run as sagas: multi-step jobs that pick up where they left off if they crash, and are safe to retry.

### How the work divides
- **Backend (about 70–75%):**
  - Ingest pipeline.
  - Shard router and rebalancer.
  - Task, lease and review engine.
  - Double-label comparer.
  - Labeler ladder and scoring.
  - Event outbox and consumers.
  - Admin and labeler APIs.
- **Frontend (about 20%):**
  - Labeler PWA: the labeling tools, video player, offline submit queue.
  - Admin dashboard: disputes, rejections, probation, cut-offs.
- **Infrastructure (about 10%):** Terraform for AWS.

## Running everything locally (the user's M1 Max: 64 GB RAM, 10 cores, 384 GB free disk, Docker Desktop 4.61)
- **One command brings up the whole stack** (docker compose), with each AWS service replaced by a local stand-in:

  | Production (AWS) | Local stand-in |
  |---|---|
  | Aurora shards + identity database | Postgres 16 containers (1 to 4 shards, plus identity) |
  | S3, SQS, DynamoDB | LocalStack |
  | Kafka (MSK) | Redpanda |
  | OpenSearch | OpenSearch |
  | Redis | Redis |
  | MediaConvert | ffmpeg |
  | API, workers, rebalancer | The same code |

- **Autoscaling:** a k3d Kubernetes cluster runs the autoscaler and KEDA.
- **Chaos:** Toxiproxy (network faults) plus scripted container kills.
- **Needs a small AWS staging environment later** (built from the same Terraform):
  - Real Aurora failover and Serverless scaling.
  - Karpenter adding machines.
  - AWS FIS chaos.
  - CloudFront signed URLs.
  - Load tests at full scale.

### SSD protection (hard rule from the user)
Using as much RAM, CPU and GPU as needed is fine. Writes to the SSD are budgeted:
- **Budget for the whole effort:** about 300 GB target, **500 GB soft cap**, **1 TB absolute ceiling.** Never get near 1–2 TB.
- **Disk guard (`stress/diskguard.py`):**
  - Records the SSD's cumulative bytes written (`ioreg` "Bytes (Write)"; see contracts/ssd-budget.md) and free space at the start.
  - Checks every 10 s and writes the running total to `stress/results/disk_ledger.csv`.
  - Sends SIGTERM to the load generators and seeders at the 500 GB soft cap, and pauses for the user's OK.
  - Hard-stops all containers if free space drops below 100 GB or writes approach 1 TB.
  - Every stress run and seeder **must** run under it.
- **How write volume is kept low:**
  - Synthetic media is small: thumbnails of a few KB and a handful of short clips reused by hash. No petabyte-style media is ever written.
  - Postgres `max_wal_size` and checkpoint settings are bounded.
  - Redpanda and LocalStack retention are short, and logs rotate.
  - The 20M-asset seed is generated once (about 60–100 GB), snapshotted, and reused across runs rather than re-seeded.
  - Containers that hold no durable data (Redis, read models, scratch) use `tmpfs` in RAM. Postgres stays on disk, because durability claims have to be measured on real disk.
  - Docker's disk image is capped, and `docker system prune` runs between phases.

## Testing
- **Standard:** pytest unit tests; integration tests against real Postgres and LocalStack via testcontainers; Playwright end-to-end tests once there is a frontend.
- **Break-it tests:**
  - Hypothesis stateful tests of the task state machine and the labeler ladder.
  - Race tests: N workers claim the same task, double submits, a submit after the lease expired, duplicate event delivery.
  - Chaos tests: locally, container kills and Toxiproxy network faults; in staging later, AWS FIS (pods, Aurora failover mid-write, network partitions).
  - Invariant checker after every chaos and race run: no acknowledged label is lost, no approved work is recorded twice, every task reaches a final state, and nobody reviews their own work.
  - Locust load tests.
  - Optional: a TLA+ spec of the lease, review and consensus protocol.

## Execution plan after approval
1. **Docker memory to 32 GB** (the user asked for this explicitly):
   - Add `"MemoryMiB": 32768` to `~/Library/Group Containers/group.com.docker/settings-store.json`. The key isn't there now, so Docker is on its default of about 8 GB.
   - Restart Docker Desktop and check with `docker info` that it now has about 32 GB.
2. **Project folder:** create `~/corpus`, run `git init`, and move the session there with change_directory.
3. **Contracts:** SPEC.md and the contracts, frozen before any builder starts (see "Controls against losing information").
4. **Build in parallel:** parallel builders, test authors and the questions PDF (see "Who does what").
5. **Review:** independent reviews, then fixes.
6. **Break it:** a separate Opus breaker agent runs the stress experiments and invents attacks. Fixes and re-runs repeat until nothing new breaks.
7. **Report:** `reports/stress-test.md`, plus an HTML report with charts published as an artifact.

## Subagent structure
Models: **Opus** for work where correctness is critical, adversarial work, or work that needs design judgment; **Sonnet** for well-specified building; **Haiku** for mechanical extraction. **No Fable subagents:** Fable is the user's advisor, which I consult through the `advisor` tool at the checkpoints below. Concurrency is high wherever files don't overlap. The one exception is stress experiments, which run one at a time because parallel load runs would distort each other's numbers.

### Controls against losing information
1. **One source of truth before any agent starts.** I write these to `~/corpus` and commit them:
   - `docs/SPEC.md`: this entire plan, copied verbatim, never summarized.
   - `docs/contracts/`:
     - `schema.sql`: shard and identity DDL.
     - `interfaces.py`: Python Protocols and Pydantic models shared by every module.
     - `openapi.yaml`.
     - `events.json`: event schemas.
     - `buckets.md`: routing rules.
     - `invariants.md`: the rules the invariant checker enforces.
     - `ssd-budget.md`.
2. **What every brief contains:**
   - The goal.
   - Pointers to SPEC.md and the contracts, with an instruction to read them in full.
   - The directories the agent owns and the ones it must not touch.
   - Acceptance tests that must pass.
   - What has already been decided or ruled out.
   - The rule: "if the contract seems wrong, stop and report; do not improvise".
3. **Agents hand back files, not just summaries.** Each one commits its code plus `handoff/<module>.md`, which covers decisions made, deviations, known gaps and how to run its tests. I read the diff and the handoff and rerun the tests myself before merging.
4. **No overlapping writes.** Builders running in parallel each get their own git worktree and their own directories. Contracts change only through me. If one changes, every affected agent is told by SendMessage.
5. **Independent checking.** Test writers, reviewers and the breaker get the spec, contracts and code, never the builders' reasoning, so their checks aren't anchored to the builders' view.
6. **Breaker findings are written down exactly.** Each one is a `findings/NNN-<slug>.md` with a command that reproduces it, the invariant broken, and logs. Fix agents get the finding file itself, not my paraphrase.

### Who does what
| Phase | Agent | Model | Owns / task | Runs |
|---|---|---|---|---|
| 0 | **Orchestrator (me)** | Opus 5.5 | Docker memory, folder and git, SPEC.md, all contracts, repo skeleton (`pyproject`, package layout, `make` targets). **Advisor checkpoint 1:** before contracts are frozen. | Sequential |
| 0 | pdf-writer | Sonnet | `docs/corpus-questions-for-stakeholder.pdf`, from the full "Questions PDF" section pasted into its brief word for word. Uses the pdf skill, renders the PDF and checks it. | Background from phase 0 |
| 1 | router-tasks | **Opus** | `corpus/core/routing/`, `corpus/core/tasks/`: bucket router, claim with `SKIP LOCKED`, leases and tokens, idempotent submit, state machine. | Worktree, parallel |
| 1 | review-consensus | **Opus** | `corpus/core/review/`, `corpus/core/consensus/`: review flow, 10% blind double-label assignment, comparer (IoU, class match, segment overlap), disputes. | Worktree, parallel |
| 1 | ladder-identity | **Opus** | `corpus/identity/`: trial with gold answers, spot checks, probation (recheck all past work), cut-off saga, promotion, `worker_task_index`. | Worktree, parallel |
| 1 | rebalancer | **Opus** | `corpus/rebalancer/`: load-based split policy, online bucket migration (copy → catch up → fence → switch), local "new shard" provisioning. | Worktree, parallel |
| 1 | events | Sonnet | `corpus/events/`: outbox relay to Redpanda, idempotent consumers, OpenSearch admin read model. | Worktree, parallel |
| 1 | api | Sonnet | `corpus/api/`: FastAPI labeler, reviewer and admin endpoints wired to the `interfaces.py` protocols. Any module that isn't merged yet is replaced by an in-memory fake built against the same protocols. | Worktree, parallel |
| 1 | ingest | Sonnet | `corpus/ingest/`: LocalStack S3 → SQS → checksum, ffmpeg thumbnails, asset rows. | Worktree, parallel |
| 1 | infra | Sonnet | `deploy/`: docker compose, k3d manifests, HPA + KEDA, Toxiproxy, Terraform skeleton for AWS. | Worktree, parallel |
| 2 | unit-integration-tests | Sonnet (fresh) | `tests/unit/`, `tests/integration/`: written from the spec and contracts alone. | Parallel, once phase 1 merges start |
| 2 | property-race-tests | **Opus** (fresh) | `tests/property/`, `tests/race/`, `tests/invariants/`: Hypothesis stateful tests, race tests, invariant checker. | Parallel |
| 2 | load-harness | Sonnet | `stress/`: Locust labeler and reviewer scenarios, metrics recorder (per second: pods, shards, throughput, p50/p95/p99, errors), `diskguard.py`. | Parallel |
| 2 | seeder-chaos | Sonnet | `stress/seed/` (20M-asset seed generated once, then snapshotted) and `stress/chaos/` (container kill and Toxiproxy scripts). | Parallel |
| 3 | reviewer-core | **Opus** (fresh, read-only) | Correctness review of tasks, review/consensus and ladder against `invariants.md`. | Parallel |
| 3 | reviewer-dist | **Opus** (fresh, read-only) | Correctness review of the rebalancer, events, outbox and sagas against `invariants.md`. | Parallel |
| 3 | fixers | Opus or Sonnet, chosen by severity | Each one fixes one confirmed finding in its own worktree. | Parallel, one per non-overlapping finding |
| 4 | **breaker** | **Opus** (separate, fresh) | Goal: **break the system.** Runs experiments A–G under `diskguard`, then invents its own attacks (lease timing edges, duplicate floods, reordered events, crashes in the middle of a migration, a cut-off during a rebalance, clock skew, poison payloads). Writes `findings/` and raw results to `stress/results/`. It doesn't fix anything. **Advisor checkpoint 2:** before the breaker starts. | Sequential, owns the machine |
| 4 | fixers (round 2+) | Opus or Sonnet | Fix each breaker finding from its finding file. The breaker reruns them, and this repeats until a round finds nothing new (at most 3 rounds, then I report what's still open). | Parallel fixes, sequential reruns |
| 5 | metrics-extractor | Haiku | Turns the raw CSV and JSON into summary tables and chart data. Mechanical only, and I check its output. | After the final run |
| 5 | Orchestrator (me) | Opus 5.5 | `reports/stress-test.md` and the published HTML artifact with charts. **Advisor checkpoint 3:** before calling it done. | After metrics |
| 6 | **demo-video** | Sonnet (fresh) | `reports/video/`: a 60–90 s, 1080p MP4 demo, `reports/corpus-stress-demo.mp4`. Details in "Demo video" below. | Last |

## Stress experiments (run by the breaker)
We can't push 1 PB of video through a laptop, and we don't need to, because the media path is S3 and CloudFront. These experiments prove what our own code has to handle. The breaker may add more.

| # | Test | Headline number it produces |
|---|---|---|
| A | **Capacity of one shard:** increase simulated labelers and reviewers until p99 exceeds 300 ms or any error appears. | "One shard sustains X actions/sec at p99 < 300 ms with 0 lost or duplicated writes. At 1 action per 30 s per labeler, that's about Y labelers working at once per shard." |
| B | **Self-scaling demo:** start with 1 shard and 1 API pod, then ramp load 10× in steps, then drop it. Record pods, shards, throughput, p99 and errors every second. | A chart showing pods scaling up and back down, the rebalancer splitting 1 → 2 → 4 shards on its own, and throughput rising, with 0 errors and 0 lost writes during the bucket moves. |
| C | **Data at petabyte size:** use the snapshotted metadata the size 1 PB would produce (about 20M video assets, 60M tasks, 60M labels) and rerun A. | "Latency at petabyte-sized metadata is Z ms." |
| D | **Races:** 1,000 workers grab the same task, repeated 10,000 times. Also duplicate submits and submits after the lease expires. | "Exactly 1 winner in all 10,000 rounds. 0 double-applied submits." |
| E | **Chaos under load:** kill a shard's Postgres, API pods and Redpanda, and inject network faults, during test A. | "N failures injected, 0 acknowledged writes lost, every task reached a final state, recovered in T seconds." |
| F | **Double labeling:** sample rate and agreement in practice. | "10.0% ± x double-labeled, and 100% of disagreements were sent to the admin dashboard." |
| G | **Ingest throughput:** small synthetic files through LocalStack and ffmpeg. | Files/sec per worker, then a projection of how many workers are needed for a given number of TB/day. |

The report separates numbers measured on this Mac from projections to AWS, states each assumption, and includes the SSD write total from the disk ledger.

## Demo video (phase 6, demo-video agent)
- **Inputs, and the only allowed source of numbers:**
  - `reports/stress-test.md`.
  - The metrics extractor's JSON and CSV in `stress/results/summary/`.
  - The per-second time series from experiment B.

  No number appears in the video unless it's in those files. The agent writes `reports/video/numbers.json`, mapping each on-screen number to its source file and line, and I check it.
- **Storyboard:**
  1. Title, "Corpus: stress-tested backend".
  2. Headline cards, one per experiment:
     - A: capacity per shard and the labelers it supports.
     - C: latency at petabyte-sized metadata.
     - D: race winners.
     - E: chaos results (zero lost writes).
     - F: double-label rate.
     - G: ingest throughput.
  3. **Animated self-scaling chart** from experiment B's per-second data: load rising, API pods scaling up and down, shards splitting 1 → 2 → 4, throughput rising, an errors line flat at 0.
  4. A "measured on a laptop vs projected to AWS" slide with the stated assumptions.
  5. Closing summary.
- **How it's made:**
  - Frames are rendered with matplotlib for the charts and HTML/CSS through Playwright for the cards.
  - They're encoded with ffmpeg (H.264, 1080p, 30 fps).
  - Captions are on screen and there's no voiceover by default.
  - Disk use is tiny: frames go in a tmpfs or scratch folder and are deleted after encoding.
- **Checks:**
  - The agent pulls about one frame per scene and looks at each.
  - It confirms the length and resolution with `ffprobe`.
  - I watch the frames and check `numbers.json` before sending the video to the user.

## Questions PDF
Write **`corpus-questions-for-stakeholder.pdf`**, about 1–2 pages and grouped by topic, with each question stating why it matters:
1. **Scale:** expected peak of labelers working at once, and growth. This sets the load-test target, database size and budget. More servers can be added automatically, but the database, AWS quotas and cost still need a number.
2. **Vendor data:**
   - File formats and sizes.
   - How much arrives per day (TB/day) and how often.
   - Size of the first load.
   - Whether the vendor keeps its own copy. This decides whether we need cross-region backup.
3. **Budget:** 1 PB costs roughly $10–21k a month in S3 depending on tier, plus video streaming egress. Cross-region copies roughly double the storage cost.
4. **Multiple regions (decided: one region for now):** the PDF includes estimates for adding regions:
   - **Cost:** roughly 2× storage for replicated media, plus cross-region transfer at about $0.02/GB.
   - **Speed:** for MX/CO users, about 30–80 ms less latency per request to a nearby region. CloudFront already covers most of the video latency.
5. **Durability and recovery:** whether multiple availability zones are enough or a second region is needed. How much data could be lost in a failure (RPO) and how long recovery may take (RTO).
6. **Data contracts:**
   - How long data is kept and how it's deleted.
   - Whether data has to stay in a particular country (MX/CO data residency).
   - Personal information in images, such as faces and license plates.
   - Where labelers are allowed to be located.
   - Watermarking requirements.
7. **Label consumers:** who uses the labels, in what export format, how they're delivered and how often.
8. **First task types to support.**
9. **Payments:**
   - Which provider, and USD/MXN/COP payouts.
   - Per-task or hourly pay.
   - Whether trial work is paid.
   - Whether pay is clawed back for work that's reversed after someone is cut off.
10. **Ladder numbers:**
    - The reviewer promotion threshold and minimum task count.
    - What "flagged" means in practice.
    - How many bad results count as "multiple".
    - Whether there is an appeals process.
    - Whether reviewers get spot-checked themselves.
11. **Admin team:** how many people, and how fast flagged items and rejections need to be handled.
12. **Identity:** ID checks, one account per person, phone or email login, and English and Spanish support.
13. **Compliance:** SOC 2 and vendor security requirements.
14. **Mobile:** a PWA or a native app.

## Verification
- `make up` brings up the local stack, and `make test` passes unit, integration, property and race tests.
- Every breaker experiment ends with the invariant checker reporting zero violations, or an open finding.
- The B chart shows the pod and shard counts changing on their own.
- The disk ledger shows total SSD writes under 500 GB.
- `reports/corpus-stress-demo.mp4` plays, is 60–90 s at 1080p, and every number in it traces to `numbers.json`.
