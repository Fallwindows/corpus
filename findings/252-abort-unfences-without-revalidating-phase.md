# FINDING-252: `_abort` unfences the source before (and without) re-checking that the migration is still pre-switch; after advisory-lock loss a second driver + the first driver's abort leave the bucket ACTIVE on two shards

**Severity:** medium (consequence is critical — I6 double ownership, I1 acked writes stranded on a non-owner —
but the precondition is two drivers of one bucket, which needs the per-bucket advisory lock to be lost:
its identity connection is terminated, e.g. identity restart/failover/network reset, while the CLI
`python -m corpus.rebalancer move` and `run` both exist (`corpus/rebalancer/__main__.py`)).
**Clause:** behavior.md §8 (abort only before `switched`; single owner), invariants.md I6, I1.

## Code
- `corpus/rebalancer/saga.py:107-123` `bucket_lock`: session `pg_try_advisory_lock` on one pooled identity
  connection, never re-validated; if that backend dies the lock is gone and the driver keeps going.
- `saga.py:224-244`: any exception/abort during the fenced re-copy/verify → `_abort`.
- `saga.py:413-425` `_abort`: FIRST runs `UPDATE owned_buckets SET state='active' WHERE bucket=$1 AND state='fenced'`
  on the source — no check of `bucket_migrations.phase`, `bucket_shard_map`, or target state; only afterwards
  does it see "target ACTIVE during abort; refusing to wipe" and raise, leaving the source active.
- `saga.py:130` `_set_phase` has no expected-phase guard either.

## Interleaving → wrong outcome (reproduced)
1. Driver A is in `fenced`, re-copying bucket b.
2. A's lock backend is terminated → lock released (A does not notice).
3. Driver B acquires the lock, resumes `fenced`: re-fence (no-op), re-copy, verify, `_switch` (map → target,
   epoch 2, rv+1), `_activate` (target active). Cleanup is pending (source outbox not yet drained — the
   normal state for up to `drain_timeout_s`, and `tick` uses a 0.5 s drain wait).
4. A's re-copy overruns its budget (or hits any error) → `_abort` → source `fenced → active`.
5. Result: source `active`(epoch 1) AND target `active`(epoch 2), map → target, phase `switched`. Routers with a
   pre-switch map, plus claims and sweeps on the source (they filter on local `owned_buckets.state='active'`),
   commit writes on the source; B's `_cleanup` then refuses forever ("source still ACTIVE"), and those acked
   rows are not on the owning shard.
(Not tested: the variant where A aborts BEFORE B's `_switch` — A wipes the target incl. its `incoming` row; if
B's switch then commits, the map points at a shard with no rows/owned row.)

## Reproduction (ran, temp_cluster on 16531)
Output:
```
A: lock connection terminated: 1
B: finished with status switched
A raised: InterfaceError cannot call Connection.execute(): connection has been released back to the pool
source owned_buckets: {'state': 'active', 'epoch': 1}
target owned_buckets: {'state': 'active', 'epoch': 2}
map: {'shard_id': 'shard-1', 'epoch': 2} phases: ['switched']
```
Script (`PYTHONPATH=$PWD .venv/bin/python <file>`):
```python
"""Repro: driver A loses its advisory lock (identity backend terminated) during the fenced re-copy;
driver B takes over and switches+activates (cleanup held by an undrained source outbox row); A then
aborts -> source unfenced while map -> target and target active => bucket ACTIVE on two shards."""
import asyncio
import uuid

import asyncpg

from corpus.common.db import Pools
from corpus.common.testing import temp_cluster
from corpus.rebalancer import RebalancerConfig
from corpus.rebalancer.saga import AbortMigration, Mover, _LOCK_NS

B = 2


async def main():
    async with temp_cluster(n_shards=2) as c:
        cfg = c.settings()
        pools = await Pools(c.identity_dsn, cfg=cfg).start()
        src = await pools.shard("shard-0")
        asset, task, proj = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        await src.execute("INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes) "
                          "VALUES ($1,$2,$3,$4,'k','image',1)", asset, "002" + "0" * 61, B, proj)
        await src.execute("INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state) "
                          "VALUES ($1,$2,$3,$4,'label','queued')", task, B, asset, proj)
        # unpublished event (no relay running) -> B's drain waits -> cleanup not yet done
        await src.execute("INSERT INTO outbox (event_id, bucket, event_type, aggregate_id, payload) "
                          "VALUES ($1,$2,'TaskCreated',$3,'{}')", uuid.uuid4(), B, task)
        rc = RebalancerConfig()
        mover_b = Mover(pools, rc)
        state = {}

        async def hook_a(point, bucket):
            if point != "fenced:recopied" or state.get("done"):
                return
            state["done"] = True
            idc = await asyncpg.connect(c.identity_dsn)
            n = await idc.fetchval(
                "SELECT count(pg_terminate_backend(pid)) FROM pg_locks WHERE locktype='advisory' "
                "AND classid=$1 AND objid=$2", _LOCK_NS, B)
            await idc.close()
            print("A: lock connection terminated:", n)
            out = await mover_b.move_bucket(B, "shard-1", drain_wait_s=0.3)
            print("B: finished with status", out.status)
            raise AbortMigration("simulated fence budget overrun in A")

        mover_a = Mover(pools, rc, hook=hook_a)
        try:
            await mover_a.move_bucket(B, "shard-1", drain_wait_s=0.3)
        except Exception as e:
            print("A raised:", type(e).__name__, str(e)[:150])
        dst = await pools.shard("shard-1")
        s = await src.fetchrow("SELECT state, epoch FROM owned_buckets WHERE bucket=$1", B)
        d = await dst.fetchrow("SELECT state, epoch FROM owned_buckets WHERE bucket=$1", B)
        m = await pools.identity.fetchrow("SELECT shard_id, epoch FROM bucket_shard_map WHERE bucket=$1", B)
        ph = await pools.identity.fetch("SELECT phase FROM bucket_migrations WHERE bucket=$1 ORDER BY started_at", B)
        print("source owned_buckets:", dict(s) if s else None)
        print("target owned_buckets:", dict(d) if d else None)
        print("map:", dict(m), "phases:", [r["phase"] for r in ph])
        await pools.close()


asyncio.run(main())
```

## Fix direction
Make every irreversible step re-assert ownership of the saga in identity: in `_abort`, lock the migration
row (`SELECT phase … FOR UPDATE`) and require phase ∈ pre-switch AND map → source AND target not active
BEFORE unfencing (keep that identity tx open across the unfence, or mark an `aborting` intent first);
`_switch` already locks the row and requires `fenced`, so the two then serialise. Alternatively check the
advisory lock is still held (pg_locks for the lock connection's pid) before each step, and guard
`_set_phase` with `WHERE phase = <expected>`.

## Fixed in 1f87015 (branch `worktree-agent-a0db5cf070386bea5`)
`saga.py` `_abort` now opens one identity transaction, locks the migration row (`FOR UPDATE`) and the
`bucket_shard_map` row, and holds that lock across unfence → target wipe → `phase='aborted'`. It unfences
only if the phase is pre-switch (or `aborted` with no other live migration) AND the map still points to
the source. If the phase is `switched`/`cleaned` it touches nothing and returns `'switched'`, and `_drive`
rolls forward (activate → drain → cleanup) instead of raising. `_switch` locks the same row and requires
`fenced`, so abort and switch serialise. `_set_phase` now requires the expected predecessor phase (a stale
driver cannot rewrite `aborted`/`switched`); a stale fence whose `fenced` record fails is undone through
the same guarded abort. The advisory unlock on a dead lock connection is tolerated (logged).
Regression: `corpus/rebalancer/tests/test_lost_lock.py::test_abort_after_lock_loss_rolls_forward_when_switched`
(this finding's interleaving → source `fenced`, target `active`(2), map → target; after drain → `cleaned`,
`check_i6` clean) and `::test_abort_after_lock_loss_serialises_with_switch` (the untested variant: A aborts
while B is about to switch → B's switch sees `aborted` and fails; source active, map → source, target empty).
