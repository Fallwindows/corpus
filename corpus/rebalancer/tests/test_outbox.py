"""Outbox rows of a moved bucket: not lost, not duplicated by `seq` collision, published state kept."""
from __future__ import annotations

import uuid

from corpus.common.db import Pools
from corpus.common.testing import temp_cluster
from corpus.rebalancer import PgRebalancer, RebalancerConfig
from corpus.rebalancer import copy as cp
from corpus.rebalancer.tests.workload import Cluster, FakeRelay, check_i6


async def _events(cl: Cluster, b: int, n: int, published_every: int = 0) -> list[uuid.UUID]:
    ids = [uuid.uuid4() for _ in range(n)]

    async def fn(c):
        for i, e in enumerate(ids):
            await c.execute(
                "INSERT INTO outbox (event_id, bucket, event_type, aggregate_id, payload, published_at) "
                "VALUES ($1,$2,'TaskCreated',$1,'{}'::jsonb, CASE WHEN $3 THEN now() END)",
                e, b, bool(published_every and i % published_every == 0))
    await cl.tx(b, fn)
    return ids


async def test_outbox_moves_without_loss_or_seq_collision():
    async with temp_cluster(n_shards=2) as c:
        cl = await Cluster(c.identity_dsn, c.shard_dsns).start()
        pools = await Pools(c.identity_dsn, cfg=c.settings()).start()
        try:
            src, dst = cl.pools["shard-0"], cl.pools["shard-1"]
            own = await _events(cl, 1, 40, published_every=2)        # target's own rows: seq 1..40
            moved = await _events(cl, 0, 30, published_every=3)      # source rows: seq 1..30 (collide)
            before = {r["event_id"]: (r["seq"], r["published_at"]) for r in
                      await dst.fetch("SELECT event_id, seq, published_at FROM outbox")}
            src_pub = {r["event_id"]: r["published_at"] for r in
                       await src.fetch("SELECT event_id, published_at FROM outbox WHERE bucket=0")}
            assert set(r for r in (await src.fetch("SELECT seq FROM outbox"))) & \
                set(r for r in (await dst.fetch("SELECT seq FROM outbox")))   # seqs really collide

            rb = PgRebalancer(pools, None, None, c.settings(), config=RebalancerConfig(drain_timeout_s=0.3))
            out = await rb.move_bucket_outcome(0, "shard-1")
            assert out.status == "switched"     # source still has unpublished rows → cleanup deferred

            rows = await dst.fetch("SELECT event_id, seq, published_at, bucket FROM outbox")
            by_id: dict = {}
            for r in rows:
                by_id.setdefault(r["event_id"], []).append(r)
            assert all(len(v) == 1 for v in by_id.values())
            assert set(by_id) == set(own) | set(moved)
            for e, (seq, pub) in before.items():                       # target's own rows untouched
                assert (by_id[e][0]["seq"], by_id[e][0]["published_at"]) == (seq, pub)
            for e in moved:                                             # publish state carried over
                assert (by_id[e][0]["published_at"] is None) == (src_pub[e] is None)
                assert by_id[e][0]["seq"] > max(s for s, _ in before.values())

            # source relay drains (publishing its copies), then the deferred cleanup completes
            relay = FakeRelay(cl)
            await relay.drain_once("shard-0")
            rb2 = PgRebalancer(pools, None, None, c.settings(), config=RebalancerConfig())
            await rb2.tick()                                            # resumes the 'switched' move
            assert await src.fetchval("SELECT count(*) FROM outbox WHERE bucket=0") == 0
            # target relay re-publishes copies that were unpublished at copy time: duplicates by
            # event_id (consumers dedupe), never a loss.
            await relay.drain_all()
            assert {str(e) for e in moved if src_pub[e] is None} <= set(relay.published)
            assert await dst.fetchval("SELECT count(*) FROM outbox WHERE published_at IS NULL") == 0
            assert not await check_i6(cl)
        finally:
            await cl.close()
            await pools.close()


async def test_recopy_never_unpublishes():
    async with temp_cluster(n_shards=2) as c:
        cl = await Cluster(c.identity_dsn, c.shard_dsns).start()
        try:
            src, dst = cl.pools["shard-0"], cl.pools["shard-1"]
            ids = await _events(cl, 0, 5)
            async with src.acquire() as s, dst.acquire() as d:
                await cp.copy_pass(s, d, 0)
                await dst.execute("UPDATE outbox SET published_at = now() WHERE event_id = $1", ids[0])
                await src.execute("UPDATE outbox SET published_at = now() WHERE event_id = $1", ids[1])
                await cp.copy_pass(s, d, 0)
                pub = {r["event_id"]: r["published_at"] for r in await dst.fetch("SELECT * FROM outbox")}
                assert pub[ids[0]] is not None and pub[ids[1]] is not None
                assert all(pub[e] is None for e in ids[2:])
                assert len(pub) == 5
                await cp.delete_bucket_rows(d, 0, owned_row=False)
        finally:
            await cl.close()
