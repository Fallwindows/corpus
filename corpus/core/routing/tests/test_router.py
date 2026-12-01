"""ShardRouter tests: map cache/refresh, WrongShard retry across a simulated bucket move, load
ordering, Redis stats publishing, error mapping."""
from __future__ import annotations

import asyncio
import uuid

import asyncpg
import pytest
import pytest_asyncio

from corpus.common.db import assert_bucket_active
from corpus.common.errors import InvalidState, Unavailable
from corpus.contracts.interfaces import ClaimRequest, Router, SubmitRequest
from corpus.core.routing import ShardRouter, map_db_error
from corpus.core.tasks.tests.helpers import copy_bucket, make_env, new_project, seed

pytestmark = pytest.mark.asyncio(loop_scope="session")


class SpyRouter(ShardRouter):
    forced = 0

    async def refresh(self, force: bool = False) -> int:
        if force:
            self.forced += 1
        return await super().refresh(force)


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def env():
    # No background poll: the cached map stays stale until a WrongShard forces a refresh.
    async with make_env(4, start_poll=False) as e:
        spy = SpyRouter(e.pools, e.redis, e.cfg)
        await spy.refresh(force=True)
        e.router = spy
        e.engine.router = spy
        e.engine.gold.router = spy
        yield e


async def test_protocol_and_map(env):
    assert isinstance(env.router, Router)
    for b in (0, 1, 2, 3, 4095):
        assert await env.router.shard_for_bucket(b) == f"shard-{b % 4}"
    assert sorted(await env.router.claim_order()) == [f"shard-{i}" for i in range(4)]


async def test_wrong_shard_retry_after_move(env):
    p = await new_project(env)
    [(_, b, tid)] = await seed(env, p, 1)
    w = uuid.uuid4()
    lease = await env.engine.claim(w, ClaimRequest(project_id=p.project_id))
    src = await env.router.shard_for_bucket(b)
    dst = f"shard-{(int(src[-1]) + 1) % 4}"
    await copy_bucket(env, b, src, dst)          # router map is now stale (no poller)
    before = env.router.forced
    res, replayed = await env.engine.submit(w, lease.task_ref, "k", SubmitRequest(
        lease_token=lease.lease_token, schema_id="freeform", schema_version=1,
        payload={"text": "x"}))
    assert not replayed and res.next_state == "approved"
    assert env.router.forced > before            # a WrongShard forced at least one refresh
    assert await env.router.shard_for_bucket(b) == dst
    sp, dp = await env.pools.shard(src), await env.pools.shard(dst)
    assert await dp.fetchval("SELECT count(*) FROM label_versions WHERE task_id=$1", tid) == 1
    assert await sp.fetchval("SELECT count(*) FROM label_versions WHERE task_id=$1", tid) == 0


async def test_wrong_shard_retry_during_move(env):
    """Fence first, submit while fenced (retries with backoff), complete the move mid-retry."""
    p = await new_project(env)
    [(_, b, tid)] = await seed(env, p, 1)
    w = uuid.uuid4()
    lease = await env.engine.claim(w, ClaimRequest(project_id=p.project_id))
    src = await env.router.shard_for_bucket(b)
    dst = f"shard-{(int(src[-1]) + 2) % 4}"
    sp = await env.pools.shard(src)
    await sp.execute("UPDATE owned_buckets SET state='fenced' WHERE bucket=$1", b)
    calls = 0

    async def fn(pool, shard_id):
        nonlocal calls
        calls += 1
        async with pool.acquire() as conn, conn.transaction():
            await assert_bucket_active(conn, b)
            return shard_id

    async def fn_moving(pool, shard_id):
        # First attempt hits the fenced source; the move completes while we are "in flight",
        # deterministically, before the retry.
        if calls == 0:
            await copy_bucket(env, b, src, dst)
        return await fn(pool, shard_id)

    got = await env.router.with_bucket(b, fn_moving)
    assert got == dst and calls == 2


async def test_retry_exhaustion_is_unavailable(env):
    p = await new_project(env)
    [(_, b, _)] = await seed(env, p, 1)
    sid = await env.router.shard_for_bucket(b)
    pool = await env.pools.shard(sid)
    await pool.execute("UPDATE owned_buckets SET state='fenced' WHERE bucket=$1", b)
    calls = 0

    async def fn(pool, shard_id):
        nonlocal calls
        calls += 1
        async with pool.acquire() as conn, conn.transaction():
            await assert_bucket_active(conn, b)
    try:
        import time as _t
        from corpus.common.config import WRONG_SHARD_RETRY_BUDGET_S
        t0 = _t.monotonic()
        with pytest.raises(Unavailable):
            await env.router.with_bucket(b, fn)
        # decisions.md #17: retries until the deadline (covers a 5 s fence), min 6 attempts
        assert calls >= 6
        assert WRONG_SHARD_RETRY_BUDGET_S <= _t.monotonic() - t0 < WRONG_SHARD_RETRY_BUDGET_S + 1.5
    finally:
        await pool.execute("UPDATE owned_buckets SET state='active' WHERE bucket=$1", b)


async def test_p0002_maps_to_invalid_state(env):
    p = await new_project(env)
    [(_, b, tid)] = await seed(env, p, 1)

    async def fn(pool, shard_id):
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute("UPDATE tasks SET state='approved' WHERE task_id=$1", tid)
    # decisions.md #14: with_bucket maps P0002 → InvalidState (UniqueViolation stays unchanged).
    with pytest.raises(InvalidState) as ei:
        await env.router.with_bucket(b, fn)
    assert getattr(ei.value.__cause__, "sqlstate", None) == "P0002"


async def test_unique_violation_propagates_unchanged(env):
    async def fn(pool, shard_id):
        raise asyncpg.UniqueViolationError("duplicate key value violates idempotency_keys_pkey")
    with pytest.raises(asyncpg.UniqueViolationError):
        await env.router.with_bucket(5, fn)


async def test_connection_errors_map_to_unavailable():
    assert isinstance(map_db_error(ConnectionRefusedError()), Unavailable)
    assert isinstance(map_db_error(asyncpg.ConnectionDoesNotExistError("x")), Unavailable)
    e = asyncpg.UniqueViolationError("dup")
    assert map_db_error(e) is e
    v = ValueError("x")
    assert map_db_error(v) is v


async def test_claim_order_by_load_and_pressure(env):
    r = SpyRouter(env.pools, env.redis, env.cfg)
    await r.refresh(force=True)
    for _ in range(50):
        r.record_latency("shard-2", 0.5, True)
    order = await r.claim_order()
    assert order[-1] == "shard-2"
    await env.redis.set(f"{env.cfg.redis_prefix}shardload:shard-0", b"1000")
    await r.publish_stats_now()          # also reads shardload
    order = await r.claim_order()
    assert order[-1] == "shard-0" and order[-2] == "shard-2"
    h = await env.redis.hgetall(f"{env.cfg.redis_prefix}apistats:shard-2")
    assert float(h[b"p95_ms"]) == pytest.approx(500.0)
    assert 0 < await env.redis.ttl(f"{env.cfg.redis_prefix}apistats:shard-2") <= 10
    await env.redis.delete(f"{env.cfg.redis_prefix}shardload:shard-0")


async def test_apistats_per_process_keys(env):
    """FINDING-301: each process publishes its own hash; the legacy single key is still written."""
    r1, r2 = ShardRouter(env.pools, env.redis, env.cfg), ShardRouter(env.pools, env.redis, env.cfg)
    for _ in range(30):
        r1.record_latency("shard-1", 0.09, True)
    for _ in range(5):
        r2.record_latency("shard-1", 0.02, False)
    await r1.publish_stats_now()
    await r2.publish_stats_now()
    pre = f"{env.cfg.redis_prefix}apistats:shard-1"
    found = {k.decode() async for k in env.redis.scan_iter(match=f"{pre}:*")}
    keys = [r1.apistats_key("shard-1"), r2.apistats_key("shard-1")]
    assert keys[0] != keys[1] and set(keys) <= found        # other routers of `env` may publish too
    h1 = await env.redis.hgetall(r1.apistats_key("shard-1"))
    h2 = await env.redis.hgetall(r2.apistats_key("shard-1"))
    assert float(h1[b"p95_ms"]) == pytest.approx(90.0) and int(h1[b"count_10s"]) == 30
    assert float(h2[b"p95_ms"]) == pytest.approx(20.0) and int(h2[b"errors_10s"]) == 5
    legacy = await env.redis.hgetall(pre)                 # last writer (r2) wins on the old key
    assert legacy[b"proc"] == h2[b"proc"]
    for k in keys + [pre]:
        assert 0 < await env.redis.ttl(k) <= 10
    await env.redis.delete(*keys, pre)


async def test_inflight_tracking(env):
    r = SpyRouter(env.pools, None, env.cfg)
    await r.refresh(force=True)
    gate, entered = asyncio.Event(), asyncio.Event()

    async def fn(pool, shard_id):
        entered.set()
        await gate.wait()
    bucket0 = 0                           # shard-0
    t = asyncio.create_task(r.with_bucket(bucket0, fn))
    await asyncio.wait_for(entered.wait(), 5)
    assert r._st("shard-0").inflight == 1
    assert (await r.claim_order())[-1] == "shard-0"
    gate.set()
    await t
    assert r._st("shard-0").inflight == 0
    await r.publish_stats_now()          # redis None: no-op


async def test_redis_down_never_fails(env):
    import redis.asyncio as aioredis
    bad = aioredis.Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.05)
    r = ShardRouter(env.pools, bad, env.cfg)
    r.poll_s = 0.05
    await r.start()
    try:
        r.record_latency("shard-1", 0.01, True)
        await asyncio.sleep(0.2)
        assert len(await r.claim_order()) == 4
        assert await r.with_bucket(1, lambda pool, sid: asyncio.sleep(0, result=sid)) == "shard-1"
    finally:
        await r.close()
        await bad.aclose()


async def test_poll_picks_up_routing_change(env):
    r = ShardRouter(env.pools, None, env.cfg)
    r.poll_s = 0.05
    await r.start()
    try:
        b = 4091                                   # shard-3 initially (round robin)
        assert await r.shard_for_bucket(b) == "shard-3"
        v0 = r.version
        async with env.pools.identity.acquire() as c, c.transaction():
            await c.execute("UPDATE bucket_shard_map SET shard_id='shard-0' WHERE bucket=$1", b)
            await c.execute("UPDATE routing_version SET version=version+1 WHERE id=1")
        for _ in range(40):
            await asyncio.sleep(0.05)
            if r.version != v0:
                break
        assert await r.shard_for_bucket(b) == "shard-0"
    finally:
        async with env.pools.identity.acquire() as c, c.transaction():
            await c.execute("UPDATE bucket_shard_map SET shard_id='shard-3' WHERE bucket=$1", b)
            await c.execute("UPDATE routing_version SET version=version+1 WHERE id=1")
        await r.close()
