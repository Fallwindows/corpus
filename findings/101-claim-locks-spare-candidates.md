# FINDING-101 (CONTRACT DEFECT - code matches behavior.md; needs an orchestrator ruling, not a builder fix): claim locks up to 8 candidate rows but leases one, so concurrent claimers get 204 while queued tasks exist

**Severity:** low (availability/fairness, no correctness loss; clients poll).
**Nature:** the implementation follows behavior.md section 3 exactly; the defect is in the frozen query text. Builders must not deviate until the orchestrator amends the contract.

**Contract:** behavior.md section 3: query is `... FOR UPDATE OF t SKIP LOCKED LIMIT 8`, "Take the first candidate"; "none anywhere -> None (API 204)".
The query as specified locks every returned row until the transaction ends, though only the first is leased.

**Reproduction** (deterministic; `tests/integration/test_it_misc.py::test_claim_not_starved_by_inflight_claimer_locking_spare_candidates`)
1. Project with 3 queued label tasks, all on shard-0.
2. Open a transaction on shard-0 and run `corpus.core.tasks.engine._CLAIM_SQL` (what an in-flight claimer does): it locks all 3 rows.
3. Another worker calls `POST /v1/tasks/claim`.

**Observed:** `204` although 2 of the 3 tasks would remain unleased once the in-flight claimer commits.
Natural reproduction: 12 workers claim concurrently against 12 tasks across 4 shards; typically 1+ get 204
(`test_concurrent_claims_never_hand_out_a_task_twice` retries those and then passes, proving the tasks were still queued).
**Expected:** a worker gets a task whenever an unleased queued task is claimable (or the spec accepts spurious 204s explicitly).

**Suggested fix:** lock only what is leased: `LIMIT 1` with SKIP LOCKED in the claim query (still index ordered),
or select candidates without locks and lock/skip the single chosen row. If the bucket-ownership recheck needs spares, loop with `LIMIT 1` + `OFFSET`-free retry.
