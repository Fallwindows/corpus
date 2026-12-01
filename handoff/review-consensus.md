# Handoff: review-consensus

## Built
- `corpus/core/consensus/comparers.py`: real comparers registered behind the frozen
  `get_comparer(name) -> Comparer` (and `register`). The comparers are `bbox_iou`, `classify_exact`,
  `segment_overlap` and `freeform_exact`. Each also has `version = 1`, so callers can write
  `consensus_pairs.comparer = f"{c.name}@{c.version}"`.
- `corpus/core/review/service.py` (exported from `corpus.core.review`):
  - `PgReviewService(pools, router, status_cache, settings=None)`: `ReviewService.decide` (behavior.md §5).
  - `PgAdminService(pools, router, opensearch=None, settings=None)`: `AdminService.resolve` (§6) and
    `list_open_disputes` (scans the shards).
- Tests: `corpus/core/consensus/tests/`, `corpus/core/review/tests/` (both are packages).
  `tests/helpers.py` holds `FakeRouter` (resolves buckets from `bucket_shard_map` and retries
  `WrongShard`), `FakeStatusCache` and SQL fixture seeders.

## Payload shapes assumed (reconcile with `corpus/core/tasks/schemas.py`)
| schema / comparer | payload |
|---|---|
| bbox → `bbox_iou` | `{"boxes":[{"x":float,"y":float,"w":float,"h":float,"cls":str}]}` (w,h ≥ 0) |
| classify → `classify_exact` | `{"cls":str}` |
| segment → `segment_overlap` | `{"segments":[{"start_ms":int,"end_ms":int,"label":str}]}` (end ≥ start) |
| freeform → `freeform_exact` | `{"text":str}` |

Extra keys are ignored. A malformed payload raises `InvalidPayload` (422), never KeyError or
TypeError. Gold scoring calls `compare(label_payload, assets.gold_answer, params)`, so `gold_answer`
must have the same shape.

## Comparer semantics (decisions)
- **Params:** merged over `DEFAULT_COMPARER_PARAMS[name]`, so `{}` (the projects default) works.
- **Symmetry is structural.** Items are canonicalised (sorted tuples), the pair of payloads is ordered
  by canonical form, and the comparison is computed once. As a result `compare(a,b) == compare(b,a)`
  holds bit for bit, and item order inside a payload does not matter.
- **Identical payloads:** canonical equality short-circuits to `(1.0, True)`. This covers zero-area
  boxes, zero-length segments and empty lists.
- **`bbox_iou`:** greedy one-to-one matching by descending IoU (only pairs with IoU > 0).
  `score = sum(matched IoU) / max(n_a, n_b)`; unmatched boxes count 0. `agreed` is true iff the
  counts are equal, every box is matched, and every pair has IoU ≥ `iou_min` and the same `cls`.
  **`cls` decides `agreed` only, never the score.**
- **`segment_overlap`:** the same structure as `bbox_iou`. The similarity is the temporal IoU
  (|∩| / |∪|), the threshold is `overlap_min`, and the match key is `label`.
- **`classify_exact`:** exact string equality, case-sensitive, scoring 1 or 0.
- **`freeform_exact`:** NFKC normalisation, casefold, whitespace runs collapsed, then trimmed; scores 1 or 0.

## Review / admin decisions
- **Transaction order** (one shard transaction, via `router.with_bucket` + `bucket_tx`, wrapped by
  `idem.run_idempotent`): ownership check → idempotency lookup → `FOR UPDATE` on the review task
  (or dispute) → idempotency lookup **again** → checks → effects → idempotency store.
  The second lookup makes a concurrent same-key request replay instead of returning INVALID_STATE.
  A mutation test confirms this.
- **Status:** read from `StatusCache` before the transaction, but enforced only after the
  idempotency lookups miss, so a replay still works after the reviewer loses `reviewer` status.
  Only `reviewer` may decide (`WORKER_NOT_ALLOWED`).
- **Check order:** status → kind ∈ {review, recheck} (else INVALID_STATE) → `state='leased'` (else
  INVALID_STATE) → `leased_by`/token (LEASE_MISMATCH) → expiry against DB `now()` (LEASE_EXPIRED) →
  `excluded_workers` (WORKER_NOT_ALLOWED) → parent state must be `in_review` (review) or
  `recheck_pending` (recheck), else INVALID_STATE → labeler == reviewer gives WORKER_NOT_ALLOWED
  (the DB CHECK backs this up, and a CheckViolation maps to the same code).
- **Review task transition:** `leased → submitted → approved`, with both `leased_by` and
  `lease_expires_at` nulled (the tasks CHECK requires this).
- **Ledger and exclusion inserts:** all use `ON CONFLICT DO NOTHING RETURNING`.
  `WorkApproved`/`WorkReversed` are emitted only when a row was actually inserted.
- **Recheck reject:**
  - Always writes `export_exclusions(label,'recheck_failed')`.
  - Writes a reversal (plus `WorkReversed`) only if an `approved` ledger row exists.
  - If the admin later rejects, the exclusion row is kept (it is keyed on `label_id`, so reason
    stays `recheck_failed`) and no second reversal is written.
  - If the admin later approves, the reversal stays (v0, per §5) and no new `approved` row is written.
- **Admin approve of gold work** (`gold_failed` dispute) writes **no** ledger row (I11). §6 says
  "work_ledger(approved) if none exists" without excluding gold, which conflicts with I11; I
  followed I11. **The orchestrator should confirm.**
- **Events emitted:**
  - `ReviewRecorded`, `WorkApproved`, `DisputeOpened`, `WorkReversed`, `DisputeResolved`.
  - Every payload's key set is asserted equal to `events.json`.
  - Aggregates: `ReviewRecorded` uses the reviewed task, the `Work*` events use the task, and the
    `Dispute*` events use the dispute.
- **Labeler identity:** never in `ReviewResult` or in any error message (both asserted). It is
  present in internal events and in admin `DisputeView.labeler_id`.
- **Bad refs:** an unparseable `task_ref`/`dispute_ref` gives `NOT_FOUND`.
- **`list_open_disputes` with `opensearch=None`:**
  - Scans every shard (`pools.reload_shards()` + `shard_ids()`) for `state='open'`, with an
    optional `kind` filter.
  - Restricted to buckets that are **active** in that shard's `owned_buckets`, so there are no
    duplicates or ghosts mid-migration.
  - Each shard query is limited; results are merged by `(created_at, dispute_id)` and cut to `limit`.
  - `labeler_id` comes from a `LEFT JOIN label_versions`.

## Deviations (small; for the orchestrator to rule on)
1. **Gold approve:** when an admin approves gold work, no ledger row is written. I followed I11 over
   the letter of §6.
2. **Unpaid recheck reject:** a recheck reject writes `export_exclusions` even for work that was
   never paid. §5 words it for "already-paid work"; a bad label should leave exports regardless.
3. **`WorkReversed` events:** emitted when a reversal row is appended. The event is defined in
   `events.json`, but the §5 and §6 outbox lists do not name it.
4. **`opensearch` argument:** a non-None value is accepted and ignored (see Gaps 1).

## Gaps and coordination needed
1. **OpenSearch path of `list_open_disputes`:** the read-model document shape (`cpx-disputes`,
   owned by events) is not visible from this worktree. When `opensearch` is passed it is currently
   **ignored**, and the shard scan is used. Once events publishes the document schema, add the query
   (or tell me the shape).
2. **Payload shapes:** reconcile the table above with router-tasks' `schemas.py`.
3. **Gold ledger:** the §6 vs I11 question above.
4. **Real router:** the tests use `FakeRouter`. `run_idempotent` wraps `router.with_bucket(...)`,
   so the same-key race retry works only if `ShardRouter.with_bucket` lets
   `asyncpg.UniqueViolationError` through unchanged (`FakeRouter` does). Once `ShardRouter` merges,
   run a smoke test with it.
5. **Lease counter (`MAX_ACTIVE_LEASES`, Redis `leases:{worker}`, §3):** `decide` completes a
   review/recheck lease, but `PgReviewService` has no Redis handle under the frozen wiring, so it
   does not decrement the counter. If the task engine decrements only on its own
   submit/release/expiry paths, reviewers could hit TOO_MANY_LEASES after three decisions.
   Check this against router-tasks (for example, the engine could recount from the DB, or the
   wiring could pass Redis in).

## Tests
```
PYTHONPATH=$PWD <repo>/.venv/bin/python -m pytest corpus/core/consensus corpus/core/review -q
```
50 passed (about 6 s).
- **Consensus (21 tests):** Hypothesis properties per comparer (400 examples each, on integer
  grids so ties, duplicates and zero sizes occur): symmetry, range, determinism, purity, and
  identical ⇒ (1.0, True). Plus worked examples and invalid payloads.
- **Review (29 tests, on `temp_cluster(4)`, plus one 4-shard and one 2-shard dedicated cluster):**
  - approve and reject (never reassigned)
  - recheck approve, and recheck reject with reversal + exclusion, followed by admin reject or
    admin approve
  - reviewer == labeler (app check and DB CHECK); excluded worker; five non-reviewer statuses
  - lease mismatch, expiry and invalid state; not found; parent not `in_review`
  - idempotent replay (including after a status change) and conflict
  - concurrent double decide with different keys (exactly one review row) and with the same key
    (one effect, three replays)
  - admin approve and reject; reject of paid work; resolve twice (second → INVALID_STATE) and replay
  - concurrent resolve; gold dispute not ledgered; task not in `disputed`
  - every outbox payload matches `events.json`
  - `list_open_disputes` across 4 shards (order, limit, kind filter, resolved excluded, non-active
    bucket excluded)
  - a `WrongShard` retry through a stale route
