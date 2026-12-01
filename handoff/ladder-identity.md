# Handoff: ladder-identity (`corpus/identity/`)

## Built
- `corpus/identity/cache.py`: `RedisStatusCache(identity_pool, redis, settings=None)` implements `StatusCache`.
  - Key `{redis_prefix}wstatus:{worker_id}`, JSON `{status,status_version,flagged}`, TTL 5 s.
  - A miss reads the identity DB and sets the key. `invalidate` deletes the key.
  - Accepts the bytes the shared `decode_responses=False` client returns.
  - Any Redis error falls back to the DB, so the cache never blocks a read.
- `corpus/identity/ladder.py`: `PgLadder(pools, router, redis, settings=None, *, publisher=None, saga_delay_s=None, page_size=200)` implements `Ladder`.
  - `create_worker` is idempotent. `get_worker` raises `NotFound` for an unknown worker.
  - `handle_event` is the consumer handler; `ladder.handler` is the same callable. Wire it as `ConsumerRunner(group="identity-ladder", handler=ladder.handle_event)`.
  - `run_forever(stop_event)` runs `run_sagas_once` every 1 s.
  - Events handled:
    - `LabelSubmitted`: upsert into `worker_task_index`.
    - `GoldScored`: `gold_pass` / `gold_fail`. Trial goes to standard at `trial_size` passes (read from the project) and to `trial_failed` on any fail.
    - `ConsensusCompared{agreed}`: one `check_pass` per worker, each in its own transaction.
    - `ReviewRecorded{approve}`: `check_pass`, or `recheck_pass` when `is_recheck`. A reject waits for the admin.
    - `DisputeResolved` reject on `review_rejected` / `consensus_disagreement`: `check_fail`. From standard, flagged or reviewer this moves the worker to probation and starts a `probation_recheck` saga.
    - `DisputeResolved` on `recheck_failed`: `recheck_fail` (reject) or `recheck_pass` (approve), counted on the worker's active saga.
  - Every fact runs in one identity transaction: lock the worker row, insert into `score_events` first with `ON CONFLICT DO NOTHING`, and skip the fact if it already exists.
  - Every status change:
    - bumps `status_version` and appends `score_events(status_change)`;
    - after commit, deletes the cache key and publishes `WorkerStatusChanged` with a deterministic `event_id = uuid5(ns, worker:status_version)`. A failed publish is logged, not raised.
  - Promotion is checked on each `check_pass`: standard or flagged, not flagged, at least 200 checks, at most 1% failed.
- `corpus/identity/sagas.py`: the probation and cut-off sagas (lifecycle documented in the module docstring).
  - **Scan.** One page per unfinished shard per step, ordered by `(created_at, label_id)`, with the per-shard cursor in `sagas.cursor`.
  - **Queueing.** Each task is queued in its own single-shard `router.with_bucket` + `bucket_tx` transaction:
    - parent `approved → recheck_pending`;
    - a recheck task with `excluded={worker}`, priority = parent + 20, same bucket, asset and project;
    - outbox `TaskCreated` + `RecheckQueued` through `outbox.emit`.
  - **Verification.** A cursorless pass over every active shard between two reads of `routing_version`, repeated until a pass queues nothing under an unchanged version. Then `waiting_results`.
  - **Probation outcome.** When `passed + failed >= queued` AND (FINDING-200) no probation-time label (non-gold, created ≥ saga `created_at`) is still submitted / in_review / in_consensus / disputed on any shard (fan-out bracketed by `routing_version`), AND every such label that is already `rejected` has its `check_fail`/`recheck_fail` fact in `score_events` (outbox lag): flagged, or cut_off plus a new `cutoff_recheck` saga, in the same transaction.
  - **Ownership-checked reads (FINDING-251).** `_label_created_at` reads through `common.db.bucket_read` (REPEATABLE READ, `owned_buckets` state must be active/fenced, else `WrongShard` → router refresh + retry). After that check `None` is authoritative.
  - **Cut-off end.** After all results are in, one more cursorless pass, then `done`.
  - **Concurrency.** A saga step holds `FOR UPDATE SKIP LOCKED` on its saga row. Lock order is workers → sagas everywhere.

## Decisions (orchestrator rulings 2026-11-30 applied; behavior.md §7 "Rulings", decisions.md #9–#13)
1. **Deterministic recheck ids**: `recheck_task_id = uuid5(saga_id, parent_task_id)`. This gives:
   - exactly-once queuing per (saga, task), guarded by parent `state='approved'`, `kind <> 'gold'` AND that id absent, plus the parent row lock;
   - an exact `queued` count after a crash, because every verification pass recomputes it from the shards.
   - Per ruling #12, the cut-off saga rechecks every non-gold label again, including ones probation just rechecked.
2. **Ruling #9 (accepted): probation scans only labels created at or before `not_before`** (status change + 2×TTL). Cut-off scans have no bound.
3. **Ruling #10: "additional bad" = confirmed recheck failures + confirmed rejections of labels submitted while on probation.**
   - On a `check_fail` (`DisputeResolved reject`, review_rejected / consensus_disagreement) for a probation worker, the ladder looks up the label's `created_at` on its shard (`router.with_bucket(event.bucket)`).
   - If it is at or after the running probation saga's `created_at` (the status-change time), the fact is tagged `score_events.detail.probation_saga = <saga_id>`.
   - Outcome: `sagas.failed + count(check_fail tagged with this saga) >= CUTOFF_MIN_ADDITIONAL_BAD` → cut_off.
   - A shard error during the lookup propagates, so the consumer redelivers the event. A label row that genuinely isn't found is logged and not counted.
   - Rejections of pre-probation labels are recorded as `check_fail` but don't count.
   - The saga still waits for every queued recheck before deciding, as before.
4. **An admin approving a `review_rejected` or `consensus_disagreement` dispute is not a check pass**, read literally from §7.
5. **Ruling #11: gold labels are excluded** from probation and cut-off rechecks, both in the scan SQL (`t.kind <> 'gold'`) and in the queue transaction guard.
6. **Ruling #13: late approvals.**
   - Trigger: a `WorkApproved` or `DisputeResolved approve` for a `cut_off` worker whose latest cutoff saga is `done`.
   - Effect: `queue_recheck(cutoff_saga_id, …)` runs under that saga's row lock and bumps its `queued`. The derived id makes this idempotent, and the guard skips tasks already rechecked by that saga and gold tasks.
   - The row lock serialises this with the saga's final pass, so an approval is caught either by the pass or by the event.
   - While the saga is still active, its final pass covers the task.
7. **Recheck results are attributed to a saga.** For `ReviewRecorded`, the exact saga is found by matching the derived id. Otherwise the active saga is used, and for a cut_off worker with no active saga, the latest saga (late rechecks).
8. **Saga-triggered status changes** use `source_event_id = uuid5(saga_id, "outcome")`.
9. **Unknown worker** in an event: logged and skipped (the `score_events` foreign key would otherwise poison the consumer).
10. **`run_sagas_once`** logs a failing saga and moves on to the others. It re-raises the first error only if no step succeeded.

## Deviations
None from the frozen contracts. The constructor adds keyword-only extras after `settings`: `publisher`, `saga_delay_s` (tests use 0) and `page_size`.

## Gaps / coordination
- **Approval events that bypass the late-approval hook.** A recheck approve (`ReviewRecorded`) of an older saga's recheck doesn't trigger it; that task was already rechecked. Every other path to `approved` emits `WorkApproved` or `DisputeResolved approve`, which covers it.
- **Extra identity read.** The ladder now consumes `WorkApproved`, doing one identity status read per event for any worker (cheap).
- **Status cache race.** A `get` that read the DB before a status change can write the stale value back after the ladder's delete. It is bounded by the 5 s TTL, which §2 accepts.
- **Lost `WorkerStatusChanged` on crash.** A crash after commit but before publish loses the event. §7 accepts this for v0.
- **The real `ShardRouter` is untested with this module.** It only needs `with_bucket`. Tests use a fake that reads `bucket_shard_map` on every call.
- **I8 checker.** To replay ruling #10, the checker must count `check_fail` facts whose `detail.probation_saga` is set (they are tagged at consume time).
- **Saga lock held across shard I/O.** A saga step keeps its saga row locked (`FOR UPDATE`) while it pages the shards. A recheck-result event for that worker waits on the row while holding the worker lock. For huge pages this could hit the 30 s `command_timeout`; the event is then redelivered, which is correct but noisy. Keep `page_size` modest (default 200).
- **Throughput.** A saga advances one page per shard per `run_sagas_once` (1 s loop), about 200 labels per shard per second. A worker with 1M labels needs about 20 min per shard scan.
- **Review and admin services** must emit `ReviewRecorded.labeler_id`, `DisputeResolved.kind`, `.labeler_id` and `.task_id` (the parent task for `recheck_failed`) exactly as in `events.json`.

## Tests
```
PYTHONPATH=$PWD <repo>/.venv/bin/python -m pytest corpus/identity -q
```
**16 passed** (~65 s), using `temp_cluster(n_shards=4)` on 16530 and Redis on 16379 with the run prefix. Coverage:
- Trial: 100 passes → standard; a fail → trial_failed. Replaying every event twice changes nothing and publishes exactly one change per status change.
- `worker_task_index`; cache TTL ≤ 5 s, invalidate, and invalidation on status change.
- Promotion at 200 checks, with the 1% boundary; flagged workers are not promoted.
- Nothing runs before `not_before`.
- **Probation:** 300 labels across all 4 shards; every recheck queued exactly once with correct fields and outbox rows; replay → flagged.
- **Probation → cut-off:**
  - 2 confirmed-bad rechecks.
  - The outcome waits for an undecided reject.
  - The cut-off saga covers labels that left in_review afterwards.
  - A bucket moved into an already-finished shard cursor is shown to be missed by the scan and caught by the verification pass.
  - A bucket move during a verification pass forces a repeat.
  - Final state: every label is rechecked or rejected.
- **Exactly one** confirmed-bad recheck → cut_off. The cut-off final pass queues a label that left in_review after the scan, and the saga stays waiting until that recheck is decided, then `done`.
- **Crash mid-page.** Shard commits land but the cursor rolls back; a rerun produces no duplicates and an exact `queued` count. Fresh instances resume from the stored per-shard cursor.
- **Rulings:**
  - A probation-time label confirmed bad cuts the worker off even with all rechecks passing; a pre-probation label confirmed bad doesn't count (flagged).
  - Gold labels are never rechecked by either saga (and the queue guard refuses them).
  - Late `WorkApproved` and `DisputeResolved approve` after cut-off `done` queue a recheck under the cutoff saga's id, idempotently on replay. Its results are attributed to that saga, and approvals for non-cut-off workers do nothing.
- Two processes running `run_sagas_once` concurrently produce no duplicates, and 10 concurrent `queue_recheck` calls on one task give exactly 1 recheck.
