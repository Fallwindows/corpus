# FINDING-001 — Concurrent claims get 204 ("no work") while claimable tasks exist

**Status: RESOLVED — duplicate of FINDING-101, fixed by decisions.md #20 (claim locks ONE row,
behavior.md §3 now `LIMIT 1`).** Found independently by this suite; the repro is kept as a
regression test (`tests/race/test_findings.py::test_finding_001_concurrent_claim_does_not_get_204_while_work_exists`,
now a plain passing test using the engine's own `_CLAIM_SQL`). Text below describes the state
before the fix.

**Severity:** liveness / throughput (no data corruption). Contract-level: the query is the one
pinned in `docs/contracts/behavior.md` §3, so the fix needs an orchestrator ruling.

**Contract broken:** behavior.md §3 — "No candidate → try the next shard in claim order; none
anywhere → `None` (API 204)". 204 is supposed to mean *there is no claimable work*. No numbered
invariant (I1–I12) covers liveness, so the checker stays green.

## What happens
The claim transaction runs

```sql
SELECT t.* FROM tasks t WHERE ... AND t.state = 'queued' ...
 ORDER BY t.priority DESC, t.created_at
 FOR UPDATE OF t SKIP LOCKED LIMIT 8
```

`FOR UPDATE` applies to **every** returned row, so each in-flight claim row-locks up to 8 queued
tasks but leases only the first (`corpus/core/tasks/engine.py` `_claim_on`, lines ~250–287); the
other 7 locks are held until commit. Every concurrent claimer's `SKIP LOCKED` scan skips those 7,
so with ≤ 8 × (concurrent claims) queued tasks on a shard, claimers see an empty candidate set and
return `None` → HTTP 204, even though most of the skipped tasks will never be leased by the lock
holder.

## Reproduction
Deterministic (claimer A paused mid-transaction after its candidate scan; claimer B claims):

    PYTHONPATH=$PWD .venv/bin/python -m pytest tests/race/test_findings.py::test_finding_001_concurrent_claim_does_not_get_204_while_work_exists -q   # (pre-fix it emulated the LIMIT 8 query)

Observed: B gets `None` with 5 queued tasks of which A will lease only 1.
Expected: B leases one of the 4 tasks A does not take.

Observed under real concurrency (`tests/race/test_submit_races.py::test_submit_races_lease_expiry_and_sweep`,
40 workers claiming 40 tasks spread over 4 shards at once): **23 of 40** claimers got 204 while
tasks were still queued (`holder` outcomes: 17 leases for 40 claims). In production this shows up
as labelers on phones being told "no work" in bursts whenever a shard's queue is short.

## Suspected location / fix options
`corpus/core/tasks/engine.py::_claim_on` (and the §3 query text in behavior.md):
* `LIMIT 1` for the locking scan (the bucket re-check failing is rare: retry the scan, or
  * scan without locks `LIMIT 8`, then `SELECT ... WHERE task_id = $c AND state='queued' FOR UPDATE SKIP LOCKED` one candidate at a time);
* or keep `LIMIT 8` but lock only the chosen row (`FOR UPDATE SKIP LOCKED` in a sub-select with
  `LIMIT 1` per candidate).
