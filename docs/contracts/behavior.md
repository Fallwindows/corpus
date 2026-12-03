# Behaviour contract (FROZEN — changes only through the orchestrator)

This file pins down the exact flows so independently built modules agree. `schema.sql` is the data
contract; `corpus/contracts/interfaces.py` is the code contract; `events.json` the event contract;
`invariants.md` what the checker enforces. If anything here seems wrong, STOP and report.

Python 3.13 (the machine's interpreter; the plan said 3.12 — 3.13 is the accepted deviation).
Libraries: fastapi, uvicorn[standard], asyncpg, pydantic v2, redis (redis.asyncio), aiokafka,
boto3, opensearch-py, httpx, orjson. Tests: pytest, pytest-asyncio, hypothesis. Load: locust.

## 0. Identifiers and routing
- `bucket_of(sha256_hex) = int(sha256_hex[:3], 16)` → 0..4095 (first 12 bits). Implemented once in
  `corpus/common/ids.py`; nobody re-implements it.
- Every task row lives in the bucket of its asset. Review/recheck/double_label tasks of an asset are
  therefore on the same shard as the label task — all follow-up work is single-shard and transactional.
- Public task reference: `task_ref = f"t{bucket:03x}{task_id.hex}"` (1 + 3 + 32 chars). Decoding gives
  bucket + task_id; the API routes by bucket without a lookup. Same scheme for disputes:
  `dispute_ref = f"d{bucket:03x}{dispute_id.hex}"`. Helpers in `corpus/common/ids.py`.
- Router (`corpus/core/routing`): caches `bucket_shard_map` + `routing_version`; refreshes when
  `routing_version` changes (poll every 1 s) and immediately on any `WRONG_SHARD`.
  On `WRONG_SHARD` the caller refreshes the map and retries the SAME request (same idempotency key)
  up to 5 times with 20–200 ms jittered backoff. `WRONG_SHARD` is never shown to clients.
- Shard choice for *claims*: the router orders active shards by a load score
  (EWMA of in-flight requests + p95 latency over the last 10 s, per process; plus the shard pressure
  the rebalancer publishes in Redis key `shardload:{shard_id}`), and tries shards in that order until
  one returns a task. Submits/reviews/admin actions go to the shard owning the bucket.

## 1. Bucket ownership check (every write)
Every write transaction that touches a bucketed row starts with
`SELECT state, epoch FROM owned_buckets WHERE bucket = $1 FOR SHARE`. If the row is missing or
`state <> 'active'` → raise `WrongShard` (rollback). Claims run this check for the bucket of the row
they are about to lease (inside the same transaction, after selecting the candidate row; if not
active, skip that row and try the next candidate — `SKIP LOCKED` semantics preserved).

## 2. Worker status
- Source of truth: identity `workers.status`. Cached in Redis `{redis_prefix}wstatus:{worker_id}` =
  `{"status":..., "status_version":..., "flagged":...}` with TTL **5 s** (`STATUS_CACHE_TTL_S`).
  Miss → read identity DB → set cache. The ladder writes the cache (delete) on every status change.
- Claim/submit permissions by status:

  | status | may claim kinds | may submit |
  |---|---|---|
  | trial | gold (of projects they are enrolled in; v0: any project) | yes |
  | trial_failed | none | no (`WORKER_NOT_ALLOWED`) |
  | standard, flagged | label, double_label | yes |
  | probation | label, double_label | yes (every new label is reviewed, see §4) |
  | reviewer | label, double_label, review, recheck (role chosen per claim call) | yes |
  | cut_off | none | no |
- Submit re-checks status (from cache). A label that slips in during the ≤5 s staleness window is
  still caught: sagas start scanning only after `not_before = status_change_time + 2 × TTL` and
  re-scan to the end (see §7).

## 3. Claim (`TaskEngine.claim`)
Input: worker_id, project_id, role ∈ {labeler, reviewer}. Pool: role reviewer → `review`;
status trial → `gold`; otherwise `label`. One transaction per shard attempt. ONLY `queued` rows are
claimed (expired leases are returned to `queued` by the sweeper, below). The query (EXPLAIN-verified
index-ordered, ~0.1 ms at 3M rows):
```
SELECT t.* FROM tasks t
 WHERE t.project_id = $p AND t.pool = $pool AND t.state = 'queued'
   AND NOT ($worker = ANY(t.excluded_workers))
   AND EXISTS (SELECT 1 FROM owned_buckets ob WHERE ob.bucket = t.bucket AND ob.state = 'active')
 ORDER BY t.priority DESC, t.created_at
 FOR UPDATE OF t SKIP LOCKED LIMIT 1   -- decisions.md #20: one row at a time
```
(gold pool: `WHERE t.assigned_worker = $worker AND t.project_id = $p AND t.pool='gold' AND t.state='queued' ...`.)
Take the first candidate; re-check its bucket with `assert_bucket_active` (FOR SHARE) in the same
transaction (if it fails, try the next candidate). Set `state='leased'`, `lease_version + 1`,
`leased_by`, `lease_expires_at = now() + project.lease_seconds`; insert `leases`; outbox `TaskLeased`.
Return `Lease{task_ref, lease_token=lease_version, expires_at, asset, kind, ...}`. No candidate → try
the next shard in claim order; none anywhere → `None` (API 204).
- **Release** (`TaskEngine.release`): back to `queued`, outbox `LeaseExpired`. With `skip` (decisions.md
  #74) the same transaction appends the worker to `excluded_workers`, inserts `task_skips`, emits
  `TaskSkipped`; gold tasks cannot be skipped (`INVALID_STATE`); the third `image_broken` skip of an
  asset (asset row locked first) sets `assets.broken_flagged` and emits `AssetBrokenFlagged`.
- **Sweeper** (`TaskEngine.sweep_expired`, one loop per shard, every 1 s): `leased` rows with
  `lease_expires_at < now()` in active buckets → `queued` (`leased_by`/`lease_expires_at` NULL),
  outbox `LeaseExpired`. Batches of ≤1000 with `FOR UPDATE SKIP LOCKED`. The `leased→leased`
  transition remains legal but v0 does not use it.

## 3a. Gold (trial) tasks — owned by `corpus/core/tasks` (`GoldAllocator`)
Gold assets are ordinary assets with `gold_answer` set (ingested from a manifest). When a `trial`
worker claims in the gold pool and no queued gold task exists for them on any shard, the allocator
creates them lazily: choose `trial_size - (their gold tasks so far)` gold assets of the project they
have not had, ordered by `sha256(worker_id.bytes + asset_id.bytes)` (deterministic, different order
per worker), fan out over shards, and insert one `gold` task per asset with
`assigned_worker = worker` (`ON CONFLICT DO NOTHING` on `tasks_gold_once` → idempotent and never a
repeat). If the project has fewer than `trial_size` gold assets the worker cannot finish the trial —
log it and return 204 (ingest must provide ≥ trial_size gold assets per project).

- Blind double labeling: a `double_label` lease NEVER includes the first label. A `review`/`recheck`
  lease includes the label under review (payload + labeler is NOT revealed to the reviewer — only
  the payload).
- A worker may hold at most `MAX_ACTIVE_LEASES = 3` leases at once (self-healing Redis ZSET
  `{redis_prefix}leases:{worker}`, member = task_ref, score = expiry; best-effort, not a correctness property; decisions.md #7).

## 4. Submit label (`TaskEngine.submit`) — kinds label, double_label, gold
Input: worker_id, task_ref, lease_token, idempotency_key, schema_id, schema_version, payload.
Single transaction on the owning shard:
1. Idempotency: look up `(worker_id, key)`. Found + same `request_hash` → return stored response
   (HTTP 200, header `Idempotent-Replay: true`). Found + different hash → `IDEMPOTENCY_CONFLICT` (409).
2. Bucket ownership (FOR SHARE) → else `WrongShard`.
3. `SELECT ... FROM tasks WHERE task_id=$1 FOR UPDATE`. Not found → `NOT_FOUND`.
   `state <> 'leased'` → `INVALID_STATE` (409). `leased_by <> worker` or `lease_version <> token` →
   `LEASE_MISMATCH` (409). `lease_expires_at < now()` → `LEASE_EXPIRED` (409).
   worker ∈ excluded_workers → `WORKER_NOT_ALLOWED` (403).
   **Late submit (decisions.md #72):** an expired lease still counts when the task is `queued` (or
   `leased` to this worker and expired), `lease_version = token`, the last `leases` row is this
   worker's and expired at most 30 min ago: re-lease (`lease_version + 1`, `leases` row, `TaskLeased`)
   in the same transaction, then continue below; the label keeps the presented token; result
   `late: true`. Any other queued task stays `INVALID_STATE`; older than 30 min `LEASE_EXPIRED`.
4. Validate payload against the task-type JSON schema registry (`corpus/core/tasks/schemas.py`,
   v0 types: `bbox`, `classify`, `segment`(video time segments), `freeform`). Invalid → 422.
5. Insert `label_versions` (label_id = uuid4) ; task → `submitted`.
6. Decide follow-up (deterministic, so retries/replays are stable):
   - `u = int(sha256(label_id.bytes).hexdigest()[:8], 16) / 2**32`.
   - **gold**: compare with `assets.gold_answer` using the project comparer. Pass → task `approved`,
     outbox `GoldScored{passed:true}`. Fail → task `disputed` + dispute `gold_failed`, outbox
     `GoldScored{passed:false}` (ladder moves worker to trial_failed). Gold work is NOT added to the
     work ledger (payment for trial work is a open business question).
   - **label**:
     * if `u < project.double_label_rate` → create `double_label` task (parent = this task,
       excluded_workers = {labeler}, priority +10); this task → `in_consensus`. Outbox
       `DoubleLabelRequested`.
     * else if worker status = `probation` or `u2 < spot_check_rate` where
       `u2 = int(sha256(label_id.bytes + b"spot").hexdigest()[:8],16)/2**32` → create `review` task
       (parent = this task, excluded = {labeler}, priority +5); this task → `in_review`.
     * else → task `approved`; insert `work_ledger(approved)`; outbox `WorkApproved`.
   - **double_label**: load parent task's label (FOR UPDATE on parent). Compare (first, second) with
     the project comparer → `score, agreed`. Insert `consensus_pairs`.
     * agreed → parent `approved`, this `approved`; two `work_ledger(approved)` rows; outbox
       `ConsensusCompared{agreed:true}` + 2× `WorkApproved`. (Both workers get `check_pass`.)
     * not agreed → parent `in_consensus → disputed` and this task `submitted → disputed`; each
       task gets its own `disputes` row (kind `consensus_disagreement`, ref = pair_id; at most one
       OPEN dispute per task is enforced by a unique index). Outbox
       `ConsensusCompared{agreed:false}` + 2× `DisputeOpened`. The admin's resolution of each
       dispute decides only that task.
7. Insert idempotency row with the response; outbox `LabelSubmitted`. Commit. Return
   `SubmitResult{label_id, task_ref, next_state}`.

## 5. Review / recheck (`ReviewService.decide`) — kinds review, recheck
Input: reviewer_id, task_ref (the review task), lease_token, idempotency_key, decision, reason.
Same steps 1–3 as submit (lease checks on the review task). Then lock the reviewed (parent) task.
- Insert `reviews` (reviewer_id, labeler_id = parent label's worker; the CHECK forbids equality).
- review task → `submitted` → `approved` (two updates in the same transaction; a review task's
  own state just records completion — the decision lives in `reviews`).
- **approve**: parent `in_review → approved` (+ `work_ledger(approved)` + `WorkApproved`), or for
  recheck `recheck_pending → approved` (no new ledger row — it was already approved). Outbox
  `ReviewRecorded{decision:approve, is_recheck}`.
- **reject**: parent → `disputed`; dispute `review_rejected` (or `recheck_failed` for recheck),
  ref = review_id. For a recheck reject of already-paid work: append `work_ledger(reversal)` and
  `export_exclusions(label_id, 'recheck_failed')` immediately (admin may later re-approve, which
  appends nothing — v0 keeps the reversal; noted as a open business question). Outbox
  `ReviewRecorded{decision:reject}` + `DisputeOpened`.
- Rejected work is NEVER automatically reassigned: it waits for the admin.

## 6. Admin dispute resolution (`AdminService.resolve`)
Input: admin_id, dispute_ref, resolution ∈ {approve, reject}, note, idempotency_key.
Lock dispute (must be `open`, else `INVALID_STATE`) and its task (must be `disputed`).
- approve → task `approved`; `work_ledger(approved)` if no 'approved' row exists for the task
  (UNIQUE makes a duplicate impossible anyway); dispute resolved. Outbox `DisputeResolved`.
- reject → task `rejected`; `export_exclusions(label_id, 'admin_rejected')`; if an 'approved' ledger row
  exists and no 'reversal' → append reversal. Outbox `DisputeResolved` (carries `labeler_id`
  so the ladder can count a confirmed failure).
- Disputes are listed from the OpenSearch read model; the resolve call always hits the shard.

## 6a. Decision cards and Rapid Resolve (`PgDecisionService`, decisions.md #57-#66)
A **card** is one decision over one or two disputes of ONE bucket (so one shard transaction).
`card_ref` = `c` + bucket (3 hex) + 32 hex of `COALESCE(disputes.ref_id, disputes.dispute_id)`: the
pair id for a disagreement (both disputes), the review id for a review_rejected / recheck_failed,
the dispute id for a gold_failed. The ref is stable while one dispute of a pair is resolved alone
(detail page): the card then covers the dispute(s) still open.

| card_type | disputes | choice (key) | resolution applied to each dispute |
|---|---|---|---|
| disagreement | both `consensus_disagreement` of the pair (A = pair.first_task, B = second) | a_right (1) | A approve, B reject |
| | | b_right (2) | A reject, B approve |
| | | both_fine (3) | both approve |
| | | both_wrong (4, note) | both reject |
| review_reject | `review_rejected`, review has NO correction | uphold (R) | reject |
| | | overturn (A) | approve |
| major_fix | `review_rejected`, review HAS a correction | use_correction (C) | accept_correction |
| | | keep_original (A) | approve |
| | | both_wrong (R, note) | reject |
| recheck_fail | `recheck_failed` | uphold (R) | reject |
| | | overturn (A) | approve |
| gold_fail | `gold_failed` | fail_stands (R) | reject |
| | | pass_them (A) | approve |
| | | gold_wrong (G, note) | approve + gold_wrong (#54) |

Rules: every dispute behind the card is resolved by the same function as `AdminService.resolve`,
in one transaction (all or none); a choice outside the card type's list is 422; the caller being
the labeler or the reviewer on ANY dispute behind the card is 403 WORKER_NOT_ALLOWED (also on the
single-dispute route); an already resolved card is 409 INVALID_STATE (exactly one of two concurrent
resolvers wins); same Idempotency-Key + same body replays. The `disputes` row gets resolved_by,
choice, card_ref, decision_ms, mode, reasons, suggestion_shown, suggestion_accepted, features
(JSON: card type, scores, class pairs, ids: input for fitting better suggestions) and, for bulk,
bulk_id. `DisputeResolved` carries resolved_by, choice, card_ref, mode. Reviewer grading (ladder
consumer): `use_correction`/`uphold` = reviewer upheld; `overturn`/`keep_original`/`both_wrong` =
overturned, as score_events `reviewer_upheld` / `reviewer_overturned` keyed on the event id.
Reason chips: the admin's `reasons[]` (resolve) are free ids of at most 64 characters, stored as
given; the agreed vocabulary is `wrong_class`, `missed_object`, `extra_object`, `box_too_loose`,
`box_too_tight`, `blurry_image`, `unclear_instructions`, `gold_answer_wrong`, `other`. The
reviewer's `reason` on a review stays a free string (the labeler app sends `<chip id>[: note]`,
e.g. `wrong_class: thin and healthy cannot both apply`); the server does not validate either.
`speed_nudge: true` on a resolve records that the client's speed check fired before this card
(`disputes.features.speed_nudge`, plus a log line); nothing else changes.
Audit sample: rapid-mode cards with `unit_hash(card_ref + "audit") < 0.05` get an `admin_audits`
row after commit; a different admin answers blind; agreement feeds `stats/resolve`.

## 6b. Progress, export and bulk dry run (`corpus/core/progress.py`, `corpus/core/export.py`, decisions.md #81-#87)

Reads of many buckets (progress, export) never join across shards and never trust a shard for a bucket the
router's map does not name: a bucket is read from the shard that owns it right now, inside `bucket_read`
(read-only REPEATABLE READ + the readable-ownership check), and a `WrongShard` is retried through
`router.with_bucket`. **Progress:** one snapshot per shard grouped by (bucket, project), merged in Python
by the map; a bucket the mapped shard does not hold readable is read alone; an unreadable shard is
`UNAVAILABLE`, never a partial answer; cached 30 s. **Export:** pages of 1000 tasks per bucket, keyset on
`task_id`, each page its own `with_bucket` + `bucket_read`; the job row (`export_jobs`) has a heartbeat, a job
silent for 60 s reads as failed; one active job per project; the file format is `docs/contracts/export.md`.
**Bulk `dry_run`:** the real run's predicate and choice rules, no write of any kind (no idempotency row, no
`bulk_id`, no event), no key / note / count needed; `capped` when more than 200 cards match. **Suggestions:**
on every resolve the server stores `features.suggestion` (what it would suggest, `hidden` on audit-sampled
cards) so `stats/resolve` can report accuracy.

## 7. Ladder (`corpus/identity`, consumes events; writes identity DB)
All consumers are idempotent via `score_events.source_event_id` UNIQUE (insert first; conflict ⇒ skip).
- **Trial**: `GoldScored{passed}`. pass → `trial_passes += 1`; when `trial_passes >= trial_size`
  (100) → status `standard`. fail → status `trial_failed`.
- **Spot checks** (status standard/flagged/reviewer): a *check failure* is a `DisputeResolved` with
  resolution `reject` for a dispute of kind `review_rejected` or `consensus_disagreement` where this
  worker is the labeler (i.e. confirmed by an admin). `ReviewRecorded{approve}` and
  `ConsensusCompared{agreed}` are check passes. On a check failure → status `probation` and start a
  `probation_recheck` saga.
- **Probation saga**: after `not_before`, fan out to EVERY active shard:
  `SELECT label_id, task_id, bucket FROM label_versions WHERE worker_id=$w ORDER BY created_at`,
  paginated, cursor per shard in `sagas.cursor`. For each of their tasks that is `approved`
  (and not already `recheck_pending`), in one shard transaction: task `approved → recheck_pending`,
  create `recheck` task (excluded = {worker}, priority +20). Tasks still in review/consensus/dispute
  are left — their normal path already checks them. Then state `waiting_results`; results arrive as
  `ReviewRecorded{is_recheck}` / `DisputeResolved`. Every NEW label from a probation worker is
  reviewed (§4). When every queued recheck is decided:
  * additional confirmed bad labels = 0 → status `flagged` (`flagged=true`).
  * additional confirmed bad labels ≥ `CUTOFF_MIN_ADDITIONAL_BAD = 1` (i.e. ≥ 2 bad in total,
    "multiple") → status `cut_off` and start `cutoff_recheck`.
  A recheck "bad" = recheck reject confirmed by admin (`DisputeResolved reject` on `recheck_failed`).
- **Cut-off saga**: same fan-out over ALL labels ever submitted (any state) — every approved one
  goes to `recheck_pending` + recheck task; ones in review/consensus/dispute keep their path.
  Bad ones get `export_exclusions` + ledger reversal (§5). Re-scan once more after completing to
  catch labels that slipped in during the cache-staleness window.
- **Both sagas end with a cursorless verification pass**: read `routing_version`, scan every active
  shard for ALL of the worker's labels (no cursor), queue anything missed, and re-read
  `routing_version`; if it changed during the pass (a bucket moved mid-scan), repeat. The saga is
  `done` only after a pass that found nothing new under an unchanged `routing_version`.
- **Rulings (2026-11-30, orchestrator, see docs/decisions.md #9–#13):**
  * Probation rechecks cover labels created up to the saga's `not_before`; later labels from a
    probation worker are all reviewed at submit (§4), so they are covered.
  * "Additional bad" during probation = confirmed recheck failures **plus** confirmed rejections
    (admin `DisputeResolved reject`, kinds review_rejected / consensus_disagreement) of labels the
    worker submitted while on probation. ≥ 1 additional → cut_off (user rule: "multiple bad → cut off").
  * Gold (trial) labels are EXCLUDED from probation and cut-off rechecks — they were already
    100% checked against gold answers.
  * Cut-off rechecks every non-gold label again, even ones probation just rechecked (user: "all of
    their work … rechecked"). Reviewer-load cost noted as a open business question.
  * Late approvals after a cut-off saga finished: when an approval event (`WorkApproved`, or
    `DisputeResolved approve`) arrives for a label of a `cut_off` worker whose cutoff saga is `done`,
    and that task has never been rechecked, queue a recheck for it (same derived recheck id ⇒
    idempotent). This closes the in-review/in-dispute gap.
- **Promotion**: status standard/flagged with `checks_passed + checks_failed >= PROMOTION_MIN_CHECKS
  = 200` and `checks_failed / total <= PROMOTION_MAX_FAIL_RATE = 0.01` and not flagged → `reviewer`.
  (Numbers are config; open business question.)
- **Admin status actions** (decisions.md #68-#71, `PgLadder.admin_set_status`): probation | cut_off |
  reinstate | promote | demote, with `expected_status_version`, a note and an Idempotency-Key, in one
  identity transaction (worker row, then sagas): an `admin_override` fact (admin id, note, action,
  from, to) + the `status_change` (reason `admin_override`), the saga for probation / cut_off (409 if
  one of that kind is active), reinstate of `trial_failed` needing `trial_size` unseen gold assets
  (`NOT_ENOUGH_GOLD`) and starting a new trial (gold facts before `workers.trial_reset_seq` no longer
  count), cut_off → standard and demote → standard come back `flagged` so `_promotable` cannot undo them.
  I8 replays the override.
- Every status change: bump `status_version`, append `score_events(status_change)`, delete the Redis
  cache key, outbox-equivalent publish `WorkerStatusChanged` (identity DB has its own small outbox:
  v0 publishes directly after commit and the consumer side is idempotent — acceptable because the
  status in the DB is the truth and caches expire in 5 s).

## 8. Rebalancer (`corpus/rebalancer`)
- Policy: every 5 s read per-shard pressure (pg_stat_database xact rate, active backends, p95 query
  latency from the API's published Redis stats, DB size). If a shard's pressure > `SPLIT_HIGH` for
  `SPLIT_SUSTAIN_S = 30` s and the shard count < `MAX_SHARDS` (8 locally) → provision a new shard and
  move HALF of the hot shard's buckets (the busiest half by recent write count) to it, a few buckets
  at a time (`MOVE_BATCH = 64`), throttled so moving never doubles latency. Optional merge on low
  pressure is out of scope for v0 (scale-down is shown for API pods only).
- Provisioning: `Provisioner` protocol. `LocalDockerProvisioner` runs `docker run` for
  `cpx-shard-N` (label `com.corpusplat=1`, port 16540+N, same Postgres config), waits healthy,
  applies the shard schema, inserts into identity `shards(state='active')`. `AuroraProvisioner` is a
  stub that documents the AWS calls.
- **Move one bucket** (resumable saga in `bucket_migrations`; every step idempotent). Every copy
  pass reads the source inside ONE `REPEATABLE READ` read-only transaction (one consistent snapshot →
  no FK gaps between tables) and writes the target in one maintenance transaction:
  1. `planned` → on target: insert `owned_buckets(bucket,'incoming',epoch)`.
  2. `copying`: copy all rows of the bucket per table in FK order (assets, tasks, leases,
     label_versions, reviews, consensus_pairs, disputes, work_ledger, export_exclusions,
     idempotency_keys, outbox) with `INSERT ... ON CONFLICT (<natural key>) DO UPDATE`.
     Natural keys = the table PK, EXCEPT `outbox`: upsert ON `event_id` and let the TARGET assign
     `seq` (never copy `seq` — source and target sequences collide). Record
     `watermark = max(mod_seq)` seen in the snapshot.
  3. `catching_up`: repeat with `mod_seq > watermark` until a pass copies < 500 rows. This is only an
     optimisation to shrink the fenced window — `mod_seq` is assigned at write time and transactions
     commit out of order, so these passes CAN miss rows. Correctness comes from step 4.
  4. `fenced`: on source, `UPDATE owned_buckets SET state='fenced' WHERE bucket=$b` — takes the row
     lock and therefore WAITS for every in-flight writer holding FOR SHARE; after it commits no
     writer can touch the bucket on the source. Then a **FULL re-copy of the whole bucket** (all
     tables, one REPEATABLE READ snapshot, upsert), and verify per-table row counts AND a per-table
     checksum (`sum(hashtext(pk::text))`) match between source and target for the bucket; any
     mismatch → abort (unfence) and retry later. Fenced-window budget: abort (unfence) if > 5 s.
  5. `switched`: in ONE identity transaction: `bucket_shard_map` → target, epoch+1, `routing_version+1`.
     Then target `owned_buckets` → `active` with the new epoch. (Order matters: map first, then
     activate; a router that sees the new map before activation gets `WrongShard` and retries.)
  6. `cleaned`: the source's outbox relay must have published every outbox row of the bucket first
     (wait until none has `published_at IS NULL`; copies on the target were upserted with their
     `published_at`, but a row published on the source AFTER the copy still shows NULL on the target
     and will be published again by the target relay — harmless, consumers dedupe on event_id).
     Then delete the bucket's rows on the source (maintenance mode) and its `owned_buckets` row.
- Crash anywhere → restart resumes from `phase`. A `fenced` migration that cannot complete is
  rolled back by setting source `owned_buckets` back to `active` and target row deleted (`aborted`).

## 9. Events and the outbox relay (`corpus/events`)
- One relay task per shard: `SELECT ... FROM outbox WHERE published_at IS NULL ORDER BY seq LIMIT 500
  FOR UPDATE SKIP LOCKED`, publish to Redpanda topic `corpus.events` (key = aggregate_id), on ack set
  `published_at = now()`. At-least-once.
- Consumers (each a consumer group): `identity-ladder` (§7), `worker-task-index`,
  `admin-readmodel` (OpenSearch index `cpx-disputes`, `cpx-tasks`), `audit` (appends JSONL to
  LocalStack S3 `cpx-audit/`), `metrics` (counters for the report). All dedupe on `event_id`.
- Envelope (see events.json): `event_id, event_type, occurred_at, shard_id, bucket, aggregate_id,
  schema_version=1, payload`.

## 10. Ingest (`corpus/ingest`)
LocalStack bucket `cpx-vendor-drop` → S3 event → SQS `cpx-ingest` → worker:
download, verify sha256 (from object metadata `x-amz-meta-sha256`; mismatch → dead-letter `cpx-ingest-dlq`),
probe (ffprobe), thumbnail (ffmpeg, ≤ 320 px, written to `cpx-media/thumbs/{sha}.jpg`), copy
original to `cpx-media/orig/{sha}` (content-addressed: skip if exists), put asset catalog item in
DynamoDB table `cpx-assets` (conditional put on sha256+project), then on the owning shard insert
`assets` (ON CONFLICT (project_id, sha256) DO NOTHING) and one `label` task per asset per project
(only if the asset row was newly inserted — same transaction). Gold assets come from a manifest
(`gold_answer` set). Idempotent end to end: replaying an SQS message is harmless.

## 11. API (`corpus/api`) — see openapi.yaml
Stateless FastAPI. Auth for v0: header `X-Worker-Id: <uuid>` (+ `X-Admin: 1` for admin routes);
real auth is out of scope. Every mutating route requires `Idempotency-Key`. Error body:
`{"error": {"code": "...", "message": "..."}}` with codes from `corpus/common/errors.py`.
`/healthz`, `/readyz`, `/metrics` (Prometheus text: request counts/latency per route, per shard).

## 11a. Shared infrastructure isolation (parallel test runs)
Every Redis key is prefixed with `Settings.redis_prefix` (env `CORPUS_REDIS_PREFIX`, default `cpx:`),
and the event topic is `Settings.events_topic` (env `CORPUS_EVENTS_TOPIC`). `temp_cluster()` returns
a unique `redis_prefix` and `events_topic` per run; tests MUST pass them into every component
(Settings(...) or env) so parallel runs never share keys or topics. OpenSearch indexes and S3 buckets
likewise take the run prefix (`Settings.resource_prefix`, default `cpx`).

## 12. Numbers (config defaults, `corpus/common/config.py`)
`STATUS_CACHE_TTL_S=5`, `MAX_ACTIVE_LEASES=3`, `PROMOTION_MIN_CHECKS=200`,
`PROMOTION_MAX_FAIL_RATE=0.01`, `CUTOFF_MIN_ADDITIONAL_BAD=1`, project defaults
`double_label_rate=0.10`, `spot_check_rate=0.10`, `trial_size=100`, `lease_seconds=600`
(stress tests use shorter leases), comparer defaults `bbox_iou` `{"iou_min":0.9}`,
`classify_exact` `{}`, `segment_overlap` `{"overlap_min":0.8}`, `freeform_exact` `{}`.
