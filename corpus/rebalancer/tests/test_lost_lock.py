"""Regressions for FINDING-252 (abort after advisory-lock loss must not unfence a switched bucket)
and FINDING-253 (catch-up UniqueViolation from out-of-order commits must fall back, not fail)."""
from __future__ import annotations

import asyncio
import uuid

import asyncpg
import pytest

from corpus.common.db import Pools, _init_conn
from corpus.common.testing import temp_cluster
from corpus.rebalancer import MigrationError, RebalancerConfig
from corpus.rebalancer.saga import AbortMigration, Mover, _LOCK_NS
from corpus.rebalancer.tests.workload import Cluster, FakeRelay, check_i6

B = 2  # even bucket -> shard-0 under round robin over 2 shards


async def _seed_bucket(src: asyncpg.Pool | asyncpg.Connection, *, task_state: str = "queued"):
    asset, task, proj = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await src.execute("INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes) "
                      "VALUES ($1,$2,$3,$4,'k','image',1)", asset, "002" + "0" * 61, B, proj)
    await src.execute("INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state) "
                      "VALUES ($1,$2,$3,$4,'label',$5)", task, B, asset, proj, task_state)
    return asset, task


async def _kill_lock(identity_dsn: str) -> int:
    idc = await asyncpg.connect(identity_dsn)
    try:
        return await idc.fetchval(
            "SELECT count(pg_terminate_backend(pid)) FROM pg_locks WHERE locktype='advisory' "
            "AND classid=$1 AND objid=$2 AND database = (SELECT oid FROM pg_database "
            "WHERE datname = current_database())", _LOCK_NS, B)
    finally:
        await idc.close()


async def _owners(cl: Cluster) -> dict[str, tuple[str, int]]:
    out = {}
    for sid, pool in cl.pools.items():
        r = await pool.fetchrow("SELECT state, epoch FROM owned_buckets WHERE bucket=$1", B)
        if r is not None:
            out[sid] = (r["state"], r["epoch"])
    return out


async def test_abort_after_lock_loss_rolls_forward_when_switched():
    """FINDING-252: A loses its lock under the fence, B switches + activates (cleanup held by an
    undrained outbox row), then A aborts. The abort must see `switched` and roll forward instead of
    unfencing the source → exactly one shard owns the bucket active, matching the map."""
    async with temp_cluster(n_shards=2) as c:
        cl = await Cluster(c.identity_dsn, c.shard_dsns).start()
        pools = await Pools(c.identity_dsn, cfg=c.settings()).start()
        try:
            _, task = await _seed_bucket(cl.pools["shard-0"])
            await cl.pools["shard-0"].execute(
                "INSERT INTO outbox (event_id, bucket, event_type, aggregate_id, payload) "
                "VALUES ($1,$2,'TaskCreated',$3,'{}')", uuid.uuid4(), B, task)
            rc = RebalancerConfig(max_attempts=1, fence_budget_s=120)  # hooks run inside A's fence budget
            mover_b = Mover(pools, rc)
            state: dict = {}

            async def hook_a(point, bucket):
                if point != "fenced:recopied" or state.get("done"):
                    return
                state["done"] = True
                assert await _kill_lock(c.identity_dsn) == 1
                state["b"] = await mover_b.move_bucket(B, "shard-1", drain_wait_s=0.3)
                raise AbortMigration("simulated fence budget overrun in A")

            mover_a = Mover(pools, rc, hook=hook_a)
            out_a = await mover_a.move_bucket(B, "shard-1", drain_wait_s=0.3)
            assert state["b"].status == "switched"
            assert out_a.status == "switched"           # A rolled forward, did not abort

            mp = await pools.identity.fetchrow("SELECT shard_id, epoch FROM bucket_shard_map WHERE bucket=$1", B)
            assert (mp["shard_id"], mp["epoch"]) == ("shard-1", 2)
            owners = await _owners(cl)
            assert owners == {"shard-0": ("fenced", 1), "shard-1": ("active", 2)}
            active = [s for s, (st, _) in owners.items() if st == "active"]
            assert active == [mp["shard_id"]]
            assert await pools.identity.fetchval(
                "SELECT phase FROM bucket_migrations WHERE bucket=$1", B) == "switched"

            # finish: once the source outbox drains, cleanup completes and I6 holds globally
            await FakeRelay(cl).drain_all()
            out = await Mover(pools, rc).move_bucket(B, "shard-1", drain_wait_s=2)
            assert out.status in ("cleaned", "noop")
            assert await pools.identity.fetchval(
                "SELECT phase FROM bucket_migrations WHERE bucket=$1", B) == "cleaned"
            assert not await check_i6(cl)
        finally:
            await cl.close()
            await pools.close()


async def test_abort_after_lock_loss_serialises_with_switch():
    """FINDING-252 (the untested variant): A aborts while B is about to switch. A's abort holds the
    migration row lock; B's switch must then see `aborted` and fail instead of switching the map to
    a wiped target."""
    async with temp_cluster(n_shards=2) as c:
        cl = await Cluster(c.identity_dsn, c.shard_dsns).start()
        pools = await Pools(c.identity_dsn, cfg=c.settings()).start()
        try:
            await _seed_bucket(cl.pools["shard-0"])
            rc = RebalancerConfig(max_attempts=1, fence_budget_s=120)  # hooks run inside A's fence budget
            b_ready, a_locked = asyncio.Event(), asyncio.Event()
            state: dict = {}

            async def hook_b(point, bucket):
                if point == "fenced:verify" and not state.get("b_waited"):
                    state["b_waited"] = True
                    b_ready.set()
                    await asyncio.wait_for(a_locked.wait(), 60)  # then B proceeds to _switch → blocks on A

            mover_b = Mover(pools, rc, hook=hook_b)

            async def run_b():
                try:
                    return await mover_b.move_bucket(B, "shard-1", drain_wait_s=0.3)
                except Exception as e:
                    return e

            async def hook_a(point, bucket):
                if point == "fenced:recopied" and "b" not in state:
                    assert await _kill_lock(c.identity_dsn) == 1
                    state["b"] = asyncio.create_task(run_b())
                    await asyncio.wait_for(b_ready.wait(), 60)
                    raise AbortMigration("simulated fence budget overrun in A")
                if point == "abort:source_unfenced":
                    a_locked.set()
                    await asyncio.sleep(0.5)       # B's _switch is now waiting on the row lock

            mover_a = Mover(pools, rc, hook=hook_a)
            with pytest.raises(MigrationError):
                await mover_a.move_bucket(B, "shard-1", drain_wait_s=0.3)
            res_b = await state["b"]
            assert isinstance(res_b, MigrationError), res_b

            mp = await pools.identity.fetchrow("SELECT shard_id, epoch FROM bucket_shard_map WHERE bucket=$1", B)
            assert (mp["shard_id"], mp["epoch"]) == ("shard-0", 1)
            assert await _owners(cl) == {"shard-0": ("active", 1)}
            assert await cl.pools["shard-1"].fetchval("SELECT count(*) FROM tasks WHERE bucket=$1", B) == 0
            assert not await check_i6(cl)
        finally:
            await cl.close()
            await pools.close()


async def test_catchup_unique_violation_falls_back_to_full_pass():
    """FINDING-253: D1's resolution commits out of order (mod_seq below the watermark) and a new open
    dispute D2 on the same task arrives → the catch-up upsert of D2 violates
    disputes_one_open_per_task. The saga must fall back to a full pass and finish the move."""
    async with temp_cluster(n_shards=2) as c:
        cl = await Cluster(c.identity_dsn, c.shard_dsns).start()
        pools = await Pools(c.identity_dsn, cfg=c.settings()).start()
        x = await asyncpg.connect(c.shard_dsns["shard-0"])
        await _init_conn(x)
        try:
            src = cl.pools["shard-0"]
            asset, task = await _seed_bucket(src, task_state="disputed")
            d1, d2 = uuid.uuid4(), uuid.uuid4()
            await src.execute("INSERT INTO disputes (dispute_id, bucket, asset_id, task_id, kind) "
                              "VALUES ($1,$2,$3,$4,'review_rejected')", d1, B, asset, task)
            # tx X resolves D1 (takes its mod_seq now) but commits only after the full pass
            tx = x.transaction()
            await tx.start()
            await x.execute("UPDATE disputes SET state='resolved', resolution='approve', resolved_by=$2 "
                            "WHERE dispute_id=$1", d1, uuid.uuid4())
            # a later write commits with a HIGHER mod_seq → full-pass watermark passes D1's resolution
            await src.execute("INSERT INTO outbox (event_id, bucket, event_type, aggregate_id, payload, "
                              "published_at) VALUES ($1,$2,'X',$3,'{}',now())", uuid.uuid4(), B, task)

            async def hook(point, bucket):
                if point == "copying:target_written":
                    await tx.commit()          # D1 resolution: invisible to every since-pass
                    await src.execute("INSERT INTO disputes (dispute_id, bucket, asset_id, task_id, kind) "
                                      "VALUES ($1,$2,$3,$4,'recheck_failed')", d2, B, asset, task)

            mover = Mover(pools, RebalancerConfig(max_attempts=1), hook=hook)
            calls: list[str] = []
            orig = mover._pass

            async def traced(s, d, b, since):
                try:
                    r = await orig(s, d, b, since)
                    calls.append("full" if since is None else "since")
                    return r
                except Exception as e:
                    calls.append(type(e).__name__)
                    raise

            mover._pass = traced
            out = await mover.move_bucket(B, "shard-1", drain_wait_s=1)
            assert "UniqueViolationError" in calls, calls     # the finding's failure did occur
            assert out.status == "cleaned"
            dst = cl.pools["shard-1"]
            got = {r["dispute_id"]: r["state"] for r in
                   await dst.fetch("SELECT dispute_id, state FROM disputes WHERE bucket=$1", B)}
            assert got == {d1: "resolved", d2: "open"}
            assert not await check_i6(cl)
        finally:
            await x.close()
            await cl.close()
            await pools.close()
