# FINDING-253: catch-up pass fails with `disputes_one_open_per_task` UniqueViolation on out-of-order commits; only FK violations fall back to a full pass → move stuck, then aborted

**Severity:** low (liveness: the bucket move fails repeatedly and is aborted; no data loss — the source stays
authoritative). Relevant to SPEC "shards adjust themselves dynamically".
**Clause:** behavior.md §8 step 3 ("`mod_seq` passes CAN miss rows … correctness comes from step 4").

## Code
- `corpus/rebalancer/saga.py:205-216`: `except asyncpg.ForeignKeyViolationError:` → full pass. Any other
  integrity error propagates out of `_drive`.
- `corpus/rebalancer/copy.py:72` orders disputes resolved-before-open only *within* the rows of one pass; a
  since-pass doesn't contain the missed resolution.
- schema: `disputes_one_open_per_task` UNIQUE (task_id) WHERE state='open'.

## Interleaving
1. Full copy: dispute D1 (task T) is `open` on target.
2. Tx X resolves D1 (gets mod_seq m1) but commits after another write to the bucket with mod_seq m2 > m1
   was included in catch-up pass 1 → watermark ≥ m2; D1's resolution is never selected by `mod_seq > watermark`.
3. A new open dispute D2 on T is committed (mod_seq > watermark). Reachable application flow: D1 =
   `review_rejected` on label task T (review/service.py:203-206 uses `task_id = parent_id`), admin approves → T
   approved; a probation/cut-off recheck of T is rejected → D2 = `recheck_failed`, also with `task_id = parent_id` = T.
   (Needs both within one catch-up window, hence low likelihood.)
4. Next catch-up pass upserts D2 open while target D1 is still open → UniqueViolationError. The persisted
   watermark is unchanged, so every resume fails identically; `tick` aborts after `max_drive_failures`
   (CLI `move` raises straight away). The split leaves the bucket on the hot shard.

## Reproduction (ran)
`<scratch>`
(direct `copy_pass` calls, two source connections to interleave X). Output:
```
full pass rows 3 watermark 3
catch-up 1 rows 1 watermark 5
CATCH-UP FAILED with UniqueViolationError -> duplicate key value violates unique constraint "disputes_one_open_per_task"
is ForeignKeyViolationError? False
full pass OK rows 5
```

## Fix direction
Catch `asyncpg.IntegrityConstraintViolationError` (FK and unique) in the catch-up loop and fall back to a
full pass (which orders resolved-before-open and succeeds), or simply proceed to the fence: the fenced full
re-copy is the correctness step anyway.

## Repro script (copy; run with `PYTHONPATH=$PWD .venv/bin/python <file>`)
```python
"""Repro: catch-up pass (mod_seq > watermark) hits disputes_one_open_per_task UniqueViolation when a
dispute resolution committed out of order (mod_seq <= watermark, invisible to the earlier snapshot)
and a newer open dispute on the same task arrives in a later pass. Saga only falls back to a full
pass on ForeignKeyViolationError."""
import asyncio
import uuid

import asyncpg

from corpus.common.db import maintenance
from corpus.common.testing import temp_cluster
from corpus.rebalancer import copy as cp

B = 2  # even bucket -> shard-0 under round robin over 2 shards


async def main():
    async with temp_cluster(n_shards=2) as c:
        src = await asyncpg.connect(c.shard_dsns["shard-0"])
        src2 = await asyncpg.connect(c.shard_dsns["shard-0"])
        dst = await asyncpg.connect(c.shard_dsns["shard-1"])
        for conn in (src, src2, dst):
            from corpus.common.db import _init_conn
            await _init_conn(conn)
        await dst.execute("INSERT INTO owned_buckets (bucket,state,epoch) VALUES ($1,'incoming',1)", B)
        asset, task, d1, d2 = (uuid.uuid4() for _ in range(4))
        proj = uuid.uuid4()
        await src.execute(
            "INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes) "
            "VALUES ($1, $2, $3, $4, 'k', 'image', 1)", asset, "002" + "0" * 61, B, proj)
        await src.execute(
            "INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state) "
            "VALUES ($1,$2,$3,$4,'label','disputed')", task, B, asset, proj)
        await src.execute(
            "INSERT INTO disputes (dispute_id, bucket, asset_id, task_id, kind) "
            "VALUES ($1,$2,$3,$4,'review_rejected')", d1, B, asset, task)
        # 1. copying: full pass
        r0 = await cp.copy_pass(src, dst, B, None)
        print("full pass rows", r0.rows, "watermark", r0.max_mod_seq)
        # 2. tx X resolves D1 (takes a mod_seq now) but commits later
        tx = src2.transaction()
        await tx.start()
        await src2.execute("UPDATE disputes SET state='resolved', resolution='approve', "
                           "resolved_by=$2 WHERE dispute_id=$1", d1, uuid.uuid4())
        # 3. another write to the bucket commits with a HIGHER mod_seq
        await src.execute("INSERT INTO outbox (event_id, bucket, event_type, aggregate_id, payload) "
                          "VALUES ($1,$2,'X',$3,'{}')", uuid.uuid4(), B, task)
        r1 = await cp.copy_pass(src, dst, B, r0.max_mod_seq)
        print("catch-up 1 rows", r1.rows, "watermark", r1.max_mod_seq)
        await tx.commit()      # D1 resolution: mod_seq < r1 watermark, missed forever by since-passes
        # 4. new open dispute on the same task (e.g. recheck_failed after approval)
        await src.execute(
            "INSERT INTO disputes (dispute_id, bucket, asset_id, task_id, kind) "
            "VALUES ($1,$2,$3,$4,'recheck_failed')", d2, B, asset, task)
        try:
            r2 = await cp.copy_pass(src, dst, B, r1.max_mod_seq)
            print("catch-up 2 OK rows", r2.rows)
        except asyncpg.ForeignKeyViolationError as e:
            print("FK violation (saga would fall back):", e)
        except Exception as e:
            print("CATCH-UP FAILED with", type(e).__name__, "->", e)
            print("is ForeignKeyViolationError?", isinstance(e, asyncpg.ForeignKeyViolationError))
        # full pass succeeds (ordering resolved-first)
        r3 = await cp.copy_pass(src, dst, B, None)
        print("full pass OK rows", r3.rows)
        for conn in (src, src2, dst):
            await conn.close()


asyncio.run(main())
```

## Fixed in 1f87015 (branch `worktree-agent-a0db5cf070386bea5`)
The catch-up loop in `saga.py` now catches `asyncpg.IntegrityConstraintViolationError` (the parent of
FK and unique violations) and falls back to a full pass (orders resolved-before-open). The failed pass
rolls back as one maintenance tx. The fenced full re-copy + verify is unchanged and remains the
correctness step. Regression: `corpus/rebalancer/tests/test_lost_lock.py::test_catchup_unique_violation_falls_back_to_full_pass`
drives the real `Mover` through this interleaving. It asserts that the UniqueViolation occurred and the
move reached `cleaned`, with D1 resolved and D2 open on the target and `check_i6` clean.
