# Invariants (what `tests/invariants` checks after every race, chaos and stress run)

The checker (`python -m tests.invariants.check --run <run_dir>`) reads every shard + the identity DB
+ the client-side acknowledgement log the load harness writes, and reports each violation with ids.
A run "passes" only with ZERO violations. "Quiescent" = load stopped, all leases expired or completed,
outbox drained (`published_at` set everywhere), consumers caught up (lag 0), no migration in flight.

| ID | Invariant | How it is checked |
|---|---|---|
| I1 | **No lost acknowledged write.** Every submit/review/resolve that returned 2xx exists afterwards. | Harness appends each 2xx response (`label_id` / `review_id` / `dispute_id`, task_ref, worker, idempotency key) to `acks.jsonl` *after* receiving it. Checker: every acked id exists on exactly the shard that owns its bucket. |
| I2 | **No duplicate effects.** | `label_versions` ≤ 1 per task (UNIQUE); `work_ledger` ≤ 1 `approved` and ≤ 1 `reversal` per task; every idempotency replay in `acks.jsonl` returned the same body as the first ack; `score_events` unique on (source_event_id, worker_id, kind); no event consumer effect applied twice (OpenSearch doc version = 1 per event id; audit lines unique by event_id). |
| I3 | **Single winner per lease.** | For each task: the accepted label's `lease_version` equals a `leases` row whose `worker_id` = label's worker; `lease_version` strictly increases across `leases` rows; no 2xx submit in `acks.jsonl` for a (task, token) other than the accepted one. |
| I4 | **Nobody checks their own work.** | `reviews.reviewer_id <> labeler_id` (also a DB CHECK); `consensus_pairs` workers differ; for every review/recheck/double_label task, the parent labeler ∈ `excluded_workers`. |
| I5 | **Every task reaches a final or properly-waiting state.** | At quiescence no task is `submitted` or `leased` (all leases expired + swept or completed); every `in_review`/`recheck_pending` task has exactly one non-terminal review/recheck child; every `in_consensus` task has exactly one double_label child; every `disputed` task has exactly one OPEN dispute. |
| I6 | **Single bucket ownership.** | Each of 4096 buckets is `active` on exactly one shard, and that shard = `bucket_shard_map`; no other shard has rows with that bucket (after `cleaned`); `owned_buckets.epoch` = map epoch. |
| I7 | **Outbox completeness.** | At quiescence `outbox.published_at IS NULL` count = 0 on every shard; every outbox event_id is present in the Redpanda topic (checked by the `metrics` consumer's id set). |
| I8 | **Ladder correctness.** | Every worker's status is the one implied by replaying their `score_events` through the §7 rules; every `cut_off` worker: every NON-GOLD label they ever submitted is either rechecked (a `reviews.is_recheck` row exists), still in review/consensus/dispute, or rejected; no label of theirs was *created* later than status-change time + 2×TTL. |
| I9 | **Double-label rate.** | Fraction of `label` tasks with a `double_label` child is within 3σ of `double_label_rate` (binomial). |
| I10 | **Every disagreement / rejection reaches an admin.** | Every `consensus_pairs.agreed=false` → both tasks have a dispute; every `reviews.decision='reject'` → a dispute with `ref_id = review_id`. |
| I11 | **Ledger matches state.** | For `label`/`double_label` tasks: `approved` ledger row exists ⇔ task was ever approved (state `approved`/`recheck_pending`, or later disputed/rejected with a reversal); `rejected` tasks that had an approved row have a reversal; gold tasks have no ledger rows. |
| I12 | **Append-only really is.** | Trigger test: UPDATE/DELETE on each append-only table outside maintenance mode raises P0001. Row counts never decrease between snapshots during a run except on a source shard during `cleaned` of a migrated bucket. |
