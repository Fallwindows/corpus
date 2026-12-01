"""Crash at every step of the saga (after each effect AND between each effect and its phase record),
restart with a fresh rebalancer, resume → same final state, nothing lost or duplicated. Writers keep
running between the crash and the resume, so the post-fence full re-copy is really exercised."""
from __future__ import annotations

import asyncio

import pytest

from corpus.common.db import Pools
from corpus.common.testing import temp_cluster
from corpus.rebalancer import AbortMigration, MigrationError, PgRebalancer, RebalancerConfig
from corpus.rebalancer.tests.workload import Ack, Cluster, FakeRelay, Writer, check_exactly_once

# (injection point, phase expected in bucket_migrations right after the crash)
POINTS = [
    ("planned:target_written", "planned"),       # target incoming row written, phase not yet recorded
    ("phase:copying", "copying"),
    ("copying:target_written", "copying"),       # full copy committed on target, phase not recorded
    ("phase:catching_up", "catching_up"),
    ("catching_up:before_fence", "catching_up"),
    ("catching_up:source_fenced", "catching_up"),  # source fenced, phase not recorded
    ("phase:fenced", "fenced"),
    ("fenced:recopied", "fenced"),               # re-copy committed, not yet verified/switched
    ("phase:switched", "switched"),              # map switched, target NOT active yet
    ("switched:target_active", "switched"),
    ("switched:source_cleaned", "switched"),     # source deleted, phase not recorded
    ("phase:cleaned", None),
]
# abort paths: (crash point during the abort or None, expected phase after crash)
ABORTS = [(None, None), ("abort:source_unfenced", "fenced"), ("abort:target_wiped", "fenced")]


class InjectedCrash(BaseException):
    """BaseException so nothing in the saga can swallow it (like a process kill)."""


def make_hook(bucket: int, point: str | None, mismatch: bool = False):
    fired: set[str] = set()

    def hook(p: str, b: int) -> None:
        if b != bucket:
            return
        if mismatch and p == "fenced:verify" and "mm" not in fired:
            fired.add("mm")
            raise AbortMigration("injected verify mismatch")
        if p == point and p not in fired:
            fired.add(p)
            raise InjectedCrash(p)
    return hook


async def test_crash_at_every_phase_then_resume():
    n = len(POINTS) + len(ABORTS) + 1
    buckets = [2 * i for i in range(n)]
    async with temp_cluster(n_shards=2) as c:
        cl = await Cluster(c.identity_dsn, c.shard_dsns, pool_max=16).start()
        pools = await Pools(c.identity_dsn, cfg=c.settings(pool_max=16)).start()
        cfg = RebalancerConfig(drain_timeout_s=20, catchup_min_rows=1)
        ack = Ack()
        stop = asyncio.Event()
        relay = FakeRelay(cl)
        writers = [Writer(cl, buckets, ack, seed=100 + i) for i in range(8)]
        tasks = [asyncio.create_task(w.run(stop)) for w in writers] + [asyncio.create_task(relay.run(stop))]
        try:
            await asyncio.sleep(2.0)
            idx = iter(buckets)

            async def phase_of(b):
                return await pools.identity.fetchval(
                    "SELECT phase FROM bucket_migrations WHERE bucket=$1 AND phase NOT IN ('cleaned','aborted')", b)

            for point, expect in POINTS:
                b = next(idx)
                crashing = PgRebalancer(pools, None, None, c.settings(), config=cfg, hook=make_hook(b, point))
                with pytest.raises(InjectedCrash):
                    await crashing.move_bucket_outcome(b, "shard-1")
                assert await phase_of(b) == expect, point
                await asyncio.sleep(0.3)        # writes continue (blocked ones spin on WrongShard)
                fresh = PgRebalancer(pools, None, None, c.settings(), config=cfg)
                out = await fresh.move_bucket_outcome(b, "shard-1")
                assert out.status in ("cleaned", "noop"), (point, out)
                assert await cl.identity.fetchval("SELECT shard_id FROM bucket_shard_map WHERE bucket=$1", b) == "shard-1"

            for point, expect in ABORTS:
                b = next(idx)
                rb = PgRebalancer(pools, None, None, c.settings(), config=cfg,
                                  hook=make_hook(b, point, mismatch=True))
                if point is None:            # abort + automatic retry inside move_bucket
                    out = await rb.move_bucket_outcome(b, "shard-1")
                    assert out.status == "cleaned" and out.attempts == 2
                    continue
                with pytest.raises(InjectedCrash):
                    await rb.move_bucket_outcome(b, "shard-1")
                assert await phase_of(b) == expect, point
                await asyncio.sleep(0.3)
                out = await PgRebalancer(pools, None, None, c.settings(), config=cfg).move_bucket_outcome(b, "shard-1")
                assert out.status == "cleaned", (point, out)

            # fenced window over budget → every attempt is rolled back; bucket stays on A, intact
            b = next(idx)
            tight = PgRebalancer(pools, None, None, c.settings(), config=cfg.with_(fence_budget_s=0.0))
            with pytest.raises(MigrationError):
                await tight.move_bucket_outcome(b, "shard-1")
            phases = [r["phase"] for r in await pools.identity.fetch(
                "SELECT phase FROM bucket_migrations WHERE bucket=$1", b)]
            assert phases == ["aborted"] * cfg.max_attempts
            assert await cl.pools["shard-0"].fetchval("SELECT state FROM owned_buckets WHERE bucket=$1", b) == "active"
            assert await cl.pools["shard-1"].fetchval("SELECT count(*) FROM assets WHERE bucket=$1", b) == 0

            await asyncio.sleep(0.5)
            stop.set()
            await asyncio.gather(*tasks)
            await relay.drain_all()
            res = await check_exactly_once(cl, ack, buckets)
            assert not res["errors"], "\n".join(res["errors"][:40])
            print("\nCRASH/RESUME rows acked:", res["rows"], "wrong-shard retries:", cl.wrong_shard_retries)
        finally:
            stop.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            await cl.close()
            await pools.close()
