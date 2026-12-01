# reviewer-core: correctness review of core/tasks, core/review, core/consensus, identity, common, api

Read-only review of the working tree on 2026-11-30. No code was edited. Repro scripts are in the session scratchpad (paths are in each finding).
The existing in-scope suites pass: `pytest corpus/core corpus/identity corpus/api corpus/common`, 159 passed.

## Findings (ranked)

| # | Severity | Title | Confirmed |
|---|---|---|---|
| [200](../findings/200-probation-outcome-ignores-pending-probation-labels.md) | high | Probation ends (flagged) before probation-time labels' reviews/disputes are confirmed; a later confirmed reject starts a new probation instead of cut_off, so a worker with ≥2 bad labels can avoid cut-off forever (ruling #10) | yes, ran test |
| [201](../findings/201-status-checked-once-before-retry-window.md) | medium | Submit/decide read worker status once, before the up-to-7 s WRONG_SHARD retry loop; a cut-off worker's label is accepted 6.4 s after the change. With cache staleness on top, it can land past not_before (I8, probation review/recheck bypass) | 6.4 s acceptance ran; >10 s consequence derived |
| [204](../findings/204-comparer-greedy-match-ignores-class.md) | low-medium | bbox/segment comparers greedily match by geometry, ignoring class. When different-class items in one label set overlap heavily (IoU ≳0.8), agreeing labelers "disagree", and a trial worker can fail a gold they matched (SPEC: "box overlap ≥ 90% and the correct class") | yes, ran |
| [202](../findings/202-identity-unreachable-returns-500.md) | low-medium | Identity unreachable on a status-cache miss gives 500 INTERNAL instead of 503 UNAVAILABLE | submit/decide ran; claim/workers by code reading |
| [205](../findings/205-review-admin-unvalidated-inputs-500.md) | low | decide/resolve: `lease_token` ≥ 2**64 or NUL in `reason`/`note` gives 500 (the engine guards the same inputs) | yes, ran |
| [203](../findings/203-release-replay-missing-header.md) | low | Release replays never send `Idempotent-Replay: true` (engine returns None; already noted in handoff/api.md, no ruling) | code reading |

## Checked and found correct (against behavior.md/§7 rulings, schema.sql, invariants, decisions.md)

- **Claim:** single-row `FOR UPDATE SKIP LOCKED LIMIT 1` with a FOR SHARE bucket re-check and a fenced-candidate skip (decisions #20). `lease_version` is bumped, the `leases` row and the `TaskLeased` outbox are written in the same tx. The `excluded_workers` filter is applied. The status → pool matrix (`claim_pool`) matches §2. Review/recheck leases expose only the parent payload (no labeler id). Double_label leases never include the first label (blind).
- **Submit fencing:** state / leased_by / lease_version / expiry / excluded checks are all under `FOR UPDATE` after the bucket FOR SHARE. A stale token or an expired-and-reclaimed lease cannot win (I3). Sweep-vs-submit uses SKIP LOCKED.
- **Idempotency:** lookup → lock → second lookup → effect → store, all in one tx. The same-key race goes through `run_idempotent` (retry only on the idempotency_keys PK). Replay bodies are re-validated from the stored JSON and match the first response. The per-bucket key scope follows decisions #16. Different hash gives 409.
- **Follow-ups (§4.6):** label → double (u<rate) / review (probation or u2<spot) / approved + ledger, deterministic from label_id. The double_label comparison locks the parent and writes the pair, the per-task disputes and the ledger rows. Gold is scored, never ledgered, and a failure opens a gold_failed dispute. Every transition used is in `task_transitions` (no runtime P0002). Every outbox emit is in the same tx as its state change.
- **Review decide / admin resolve:** parent state per kind. The `reviews` CHECK backs the explicit labeler≠reviewer check. Recheck reject → exclusion + reversal (decisions #4/#5). Admin approve/reject behaves as §6, with ON CONFLICT ledger inserts, the gold no-ledger rule (decisions #3), and a one-open-dispute-per-task index. P0002 and CHECK violations are mapped to 409/403.
- **Ladder:** score_events dedupe per (event, worker, kind). Trial pass/fail, check pass/fail, and promotion (≥200 checks, ≤1 % fail, not flagged). Status changes bump the version, write score_events, invalidate the cache, and publish (decisions #21). Ruling #11 (gold excluded) and ruling #12 (cut-off rechecks again under a new saga id) are implemented. Ruling #13 (late approval after a done cutoff saga queues a recheck; the saga row lock serialises it with the final pass).
- **Sagas:** deterministic recheck ids (`uuid5(saga, task)`) plus a guarded `UPDATE ... state='approved' AND NOT EXISTS` give exactly-once queueing under concurrent runners and resumes. Crash between the shard write and the cursor save is safe, because verify recomputes the exact `queued`. The cursorless verify pass is bracketed by `routing_version`. The probation scan is bounded by not_before (ruling #9).
- **Routing/errors:** `with_bucket` maps P0002 to InvalidState and connection errors to Unavailable (including `ConnectionDoesNotExistError`, a PostgresConnectionError subclass), and lets UniqueViolation through for idempotency. WrongShard is never shown to clients (503 + Retry-After if it escapes).
- **ids:** strict refs (FINDING-100 fixed). **schemas:** JSON-schema plus storability checks.

## Notes, not filed (contract-conformant or design-level)

- A probation worker's labels that are sampled for double-labeling (and their double_label submissions) are checked by consensus, not by review. This follows the §4 ordering, but ruling #9's premise ("all later labels are reviewed") is only true if you count agreement as a check.
- An admin can resolve a dispute about their own label (no `resolved_by ≠ labeler` check). This comes from v0 header auth.
- A gold_failed dispute approved by the admin leaves the worker `trial_failed` (no ladder path back). The contract says nothing about this, so it is a question for the stakeholder.
