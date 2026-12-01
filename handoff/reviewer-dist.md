# Handoff: reviewer-dist (distributed / online-scaling correctness review)

Scope: corpus/rebalancer, corpus/core/routing, corpus/events, identity saga fan-out, common/db.py, ingest.
Read-only review; no code changed. Repro scripts live in the session scratchpad (paths in each finding).

## Findings (ranked)
1. **250 high** — `findings/250-consumer-dlq-drops-ladder-facts.md`: ConsumerRunner dead-letters after 5 tries
   (~3 s of backoff) and commits the offset; the ladder runs on it with defaults and there is no replay →
   any >3 s identity/shard outage (or a >7 s fence) permanently loses ladder facts (I8).
2. **251 medium** — `findings/251-stale-router-reads-return-not-found.md`: reads via `with_bucket` have no
   ownership check, so inside the ≤1 s router staleness window after a move is cleaned they read the old
   shard and get "not found" without retry. Ladder `_label_created_at` → probation rejection not counted →
   `flagged` instead of `cut_off`. Reproduced.
3. **252 medium** — `findings/252-abort-unfences-without-revalidating-phase.md`: `_abort` unfences the source
   before checking the migration is still pre-switch; after advisory-lock loss (identity backend terminated)
   a second driver (`rebalancer move` vs `run`) switches+activates and the first driver's abort re-activates
   the source → bucket active on two shards (I6/I1). Reproduced (terminate lock backend + second Mover).
4. **253 low** — `findings/253-catchup-unique-violation-not-handled.md`: catch-up pass hits
   `disputes_one_open_per_task` on out-of-order commits; only FK errors fall back to a full pass → move
   fails repeatedly and is aborted. Reproduced.

## Verified correct (traced)
- Ownership check (sites read): engine claim (`_claim_on`), submit (`_submit_tx` and the helpers it calls:
  `_set_state`, child-task/ledger/dispute/consensus inserts), release, sweeper; review `decide`/`resolve`
  (all writes on the `bucket_tx` connection); gold allocation; saga `queue_recheck`; ingest `_insert_shard`
  — each runs `assert_bucket_active`/`bucket_tx` FOR SHARE first in the same tx. Greps for multi-line SQL,
  f-string table names, executemany/copy_records found no other shard writes outside the rebalancer and
  migrate.py; `maintenance(` is used only by the rebalancer. Only unchecked write: relay
  `UPDATE outbox SET published_at` (harmless: excluded from verify; duplicates deduped downstream).
- Fence: `UPDATE owned_buckets` (FOR NO KEY UPDATE) conflicts with FOR SHARE, so it waits for in-flight
  writers; the fenced re-copy's REPEATABLE READ snapshot starts after the fence commit and therefore sees
  every writer that passed the check. Re-copy is a full upsert, independent of mod_seq; verify compares
  count + pk checksum + row checksum (excluding mod_seq/seq/published_at). Writers that queue behind the
  fence re-read `fenced` → WrongShard → retried by the router.
- Switch: map + epoch + routing_version + phase in ONE identity tx; then activate; cleanup refuses unless
  map → target and target active and source not active. Crash at any point resumes from `phase`;
  `switched` only rolls forward; resume in `fenced` re-asserts the fence.
- Outbox: copies upsert on event_id, target assigns seq, `published_at` never reset; cleanup waits for the
  source drain; relay marks published in the same tx after broker ack (at-least-once); two relays are
  safe w.r.t. completeness (SKIP LOCKED) — but see note below on ordering.
- Saga fan-out: deterministic recheck ids + `state='approved'` guard under the row lock make queuing
  exactly-once; verify pass brackets the scan with routing_version reads, and since cleanup always follows
  a routing_version bump, a scan can only miss a moved bucket when rv changes → pass repeats. New shards
  get a fresh cursor entry.
- Ingest: deterministic asset_id, `ON CONFLICT (project_id, sha256) DO NOTHING` + label task in the same
  ownership-checked tx; replay harmless.
- Provisioner: resumable (label-checked container reuse, empty-shard check before adopting, empty active
  shard reused by `_maybe_split`).

- Tests: `pytest corpus/rebalancer -q --ignore=…/test_provisioner.py` → 15 passed (crash-resume, failures,
  outbox, concurrent move); `pytest corpus/events/tests/test_consumers.py -k dlq_after` → passed.
- Fence starvation checked: 8 overlapping FOR SHARE holders (50 ms each) did NOT starve the fence UPDATE
  (acquired after 1.3 s, then ~0.06 s) — no finding.

## Observations NOT filed (availability only / not confirmed)
- Fenced window vs router deadline: the 5 s budget wraps only `_recopy_verify`. If `_switch` (identity) or
  `_set_phase('fenced')` fails, the exception escapes the fenced try-block and the source stays fenced
  until the next `tick` (5 s) resumes and aborts — writers see > 7 s of WrongShard → 503. Also writers that
  queued behind the fence's lock wait (≤2 s) count against the same 7 s.
- Per-aggregate event ordering is not preserved across a move (source relay drains old events while the
  target relay publishes new ones) or with two relays per shard; the read model is order-independent,
  the ladder was not audited for order sensitivity beyond this.
- `_count_writes` counts copied outbox rows on the target as new writes (inflates write counts of
  freshly moved buckets; policy-only).
