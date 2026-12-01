# FINDING-251: reads through `router.with_bucket` silently return "not found" after a moved bucket is cleaned (no WrongShard for reads) → ladder miscounts probation rejections

**Severity:** medium (wrong ladder outcome; I8). Window ≤ ROUTING_POLL_S (1 s) per moved bucket, per process.
**Clause:** behavior.md §0 (router refresh "immediately on any WRONG_SHARD"), §7 ruling #10
(rejections of labels submitted during probation count as "additional bad"); invariants.md I8.

## Code
- `corpus/core/routing/router.py` `with_bucket` only retries on `WrongShard`; `WrongShard` is only raised by
  `assert_bucket_active` (`corpus/common/db.py:80`), which plain reads never call.
- `corpus/identity/ladder.py:168-177` `_label_created_at` = `with_bucket(bucket, pool.fetchval("SELECT created_at
  FROM label_versions WHERE task_id=$1"))` – no ownership check.
- `corpus/identity/ladder.py:200-224`: when it returns `None` the check_fail is logged "not found; not counted as a
  probation-time label" and is NOT tagged `probation_saga`; `sagas.py _probation_outcome` counts only tagged
  facts → `additional_bad` too low.
- `corpus/rebalancer/saga.py:249-268`: cleanup on the source runs right after activation + drain (drain is
  usually instant), i.e. well inside the 1 s router poll interval.

## Interleaving → wrong outcome
1. Worker W is on probation; one of the labels W submitted during probation is rejected and an admin confirms
   (`DisputeResolved reject`, kind review_rejected) – bucket b, label on shard-0.
2. Rebalancer moves b shard-0 → shard-1: switch (map + routing_version), activate, drain, **clean** shard-0.
3. Within the ladder process's router staleness window (map still says shard-0) the consumer handles the
   event: `_label_created_at` reads shard-0 → `None` (rows deleted) → not tagged.
4. Probation saga finishes with `additional_bad = 0` → W becomes `flagged` instead of `cut_off`, and the
   cut-off recheck of all W's work never starts.
(Same class: `TaskEngine._lease_is_live` (engine.py:179) drops a live lease slot → MAX_ACTIVE_LEASES under-count.)

## Reproduction (ran)
`<scratch>`
(temp_cluster on 16531; router poll frozen to stand for the ≤1 s window; real `PgRebalancer.move_bucket_outcome`). Output:
```
before move: ('shard-0', 2026-11-30 10:05:47...)
move: cleaned
stale router read: ('shard-0', None)        <- label exists on shard-1
after refresh: ('shard-1', 2026-11-30 10:05:47...)
```

## Fix direction
Give bucket-scoped reads an ownership check: e.g. a `bucket_read(pool, bucket)` helper that runs the read in a
transaction after `SELECT state FROM owned_buckets WHERE bucket=$1` (no lock needed; `active` or `fenced` are
fine for reads, missing/`incoming` → `WrongShard`), so `with_bucket` refreshes and retries. In the ladder,
treat `None` as retryable (raise) rather than "not a probation label".

## Repro script (copy; run with `PYTHONPATH=$PWD .venv/bin/python <file>`)
```python
"""Repro: a read routed through router.with_bucket inside the router's map-staleness window after a
move is CLEANED returns "not found" (no WrongShard, no retry) -> PgLadder._label_created_at -> None."""
import asyncio
import uuid

import asyncpg

from corpus.common.db import Pools
from corpus.common.testing import temp_cluster
from corpus.core.routing import ShardRouter
from corpus.rebalancer import PgRebalancer, RebalancerConfig

B = 2


async def main():
    async with temp_cluster(n_shards=2) as c:
        cfg = c.settings()
        pools = await Pools(c.identity_dsn, cfg=cfg).start()
        router = ShardRouter(pools, None, cfg)
        router.poll_s = 3600          # freeze the poll: we are inside the <=1 s staleness window
        await router.start()
        src = await pools.shard("shard-0")
        asset, task, label, proj, w = (uuid.uuid4() for _ in range(5))
        await src.execute("INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes) "
                          "VALUES ($1,$2,$3,$4,'k','image',1)", asset, "002" + "0" * 61, B, proj)
        await src.execute("INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state) "
                          "VALUES ($1,$2,$3,$4,'label','approved')", task, B, asset, proj)
        await src.execute("INSERT INTO label_versions (label_id, task_id, bucket, asset_id, project_id, "
                          "worker_id, lease_version, payload, schema_id, schema_version, idempotency_key) "
                          "VALUES ($1,$2,$3,$4,$5,$6,1,'{}','bbox',1,'k')", label, task, B, asset, proj, w)

        async def read(pool, sid):
            return sid, await pool.fetchval("SELECT created_at FROM label_versions WHERE task_id=$1", task)

        print("before move:", await router.with_bucket(B, read))
        rb = PgRebalancer(pools, None, None, cfg, config=RebalancerConfig())
        out = await rb.move_bucket_outcome(B, "shard-1", drain_wait_s=5)
        print("move:", out.status)
        print("stale router read:", await router.with_bucket(B, read))
        await router.refresh(force=True)
        print("after refresh:", await router.with_bucket(B, read))
        await router.close()
        await pools.close()


asyncio.run(main())
```


## Fixed
Merged from branch worktree-agent-a1090d8b2ea9ba8c7; see decisions.md #30/#31.
