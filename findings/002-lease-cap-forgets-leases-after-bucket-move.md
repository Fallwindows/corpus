# FINDING-002 — MAX_ACTIVE_LEASES "self-healing" drops live leases after a bucket move

**Related:** same root-cause class as FINDING-251 (plain reads through a stale route see "not
found" after a moved bucket is cleaned), which mentions this instance in one line; this file is
the independent, deterministic reproduction of the lease-cap instance.

**Severity:** low. MAX_ACTIVE_LEASES is best-effort by ruling (decisions.md #7), so no numbered
invariant breaks — but the self-healing logic draws a wrong conclusion from a non-authoritative
read, and the error is permanent for those leases (they are removed from the ZSET), so the cap is
silently off for that worker until the leases end. Found by the Hypothesis state machine
(`claim` after `move_bucket`), then reduced to a deterministic repro.

**Contract:** behavior.md §3 "A worker may hold at most MAX_ACTIVE_LEASES = 3 leases at once
(self-healing Redis ZSET ... decisions.md #7)"; §1 / buckets.md: a shard's `owned_buckets` is the
truth for whether it owns a bucket; a router's cached map may be stale for ≤ 1 s and must be
corrected via WRONG_SHARD.

## What happens
At the cap, `PgTaskEngine._check_lease_slots` verifies each ZSET member with `_lease_is_live`
(`corpus/core/tasks/engine.py`), which does

```python
pool = await self.pools.shard(await self.router.shard_for_bucket(bucket))
return bool(await pool.fetchval("SELECT 1 FROM tasks WHERE task_id=$1 AND state='leased' ..."))
```

— a plain read on the shard the router's CACHED map names, with no `owned_buckets` check and no
`with_bucket` / WRONG_SHARD refresh. After a bucket move (within the ≤ 1 s routing-poll window)
the cached shard is the old source, whose rows were deleted at `cleaned`, so every lease in the
moved bucket reads as "not live", is `ZREM`-ed, and the claim is granted. The leases are still
live on the target, so the worker now holds 4+ leases and the ZSET no longer knows about 3 of them.

## Reproduction (deterministic)

    PYTHONPATH=$PWD .venv/bin/python -m pytest tests/race/test_findings.py::test_finding_002_lease_cap_forgets_live_leases_after_bucket_move --runxfail -q

Steps: 2 shards; worker claims 3 tasks in bucket 10 (shard-0); 4th claim → TOO_MANY_LEASES (ok);
router poll stopped to freeze the refresh window; real `PgRebalancer` moves bucket 10 to shard-1
(cleaned); shard-1 shows the worker's 3 live leases; 4th claim.

**Observed:** 4th claim succeeds (no TOO_MANY_LEASES); the 3 refs are gone from the ZSET.
**Expected:** TOO_MANY_LEASES (3 live leases), ZSET unchanged.

Natural occurrence: Hypothesis found it with the router poll running (claim within the ≤ 1 s
window after `move_bucket`); falsifying example in the test log, reproduce blob
`@reproduce_failure('6.170.25', b'AXicXYxBCgAgEALHtluvsv/3p7YIFkJBQUZMKqybcnMwWYbnoPpnyUOHPGgByrs8RMK9lg11nQrj')`.

## Suspected location / fix
`corpus/core/tasks/engine.py::_lease_is_live`: verify through `router.with_bucket` with an
ownership check (`assert_bucket_active`, FOR SHARE not needed — `SELECT state FROM owned_buckets`
is enough for a read), so a stale route raises WrongShard → refresh → retry on the owner; or treat
"row absent" as *unknown* (count it as live, like the exception path already does) rather than
"not live".


## Fixed
Merged from branch worktree-agent-a1090d8b2ea9ba8c7; see decisions.md #30/#31.
