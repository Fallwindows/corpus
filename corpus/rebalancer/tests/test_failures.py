"""Failure paths: ordinary errors under the fence roll back immediately; a persistently failing
migration is aborted by tick() instead of stalling the split; a big bucket's fence time; the CLI."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from corpus.common.db import Pools
from corpus.common.testing import temp_cluster
from corpus.rebalancer import MigrationError, PgRebalancer, RebalancerConfig
from corpus.rebalancer.tests.workload import Ack, Cluster, FakeRelay, Writer, check_i6

ROOT = Path(__file__).resolve().parents[3]


async def _seed(cl: Cluster, buckets: list[int], ops: int = 150) -> Ack:
    ack = Ack()
    w = Writer(cl, buckets, ack, seed=7)
    for _ in range(ops):
        await w.step()
    return ack


async def test_plain_error_under_fence_unfences_immediately():
    async with temp_cluster(n_shards=2) as c:
        cl = await Cluster(c.identity_dsn, c.shard_dsns).start()
        pools = await Pools(c.identity_dsn, cfg=c.settings()).start()
        try:
            await _seed(cl, [0])

            def hook(p, b):
                if p == "fenced:recopied":
                    raise RuntimeError("connection dropped (simulated)")

            rb = PgRebalancer(pools, None, None, c.settings(), hook=hook,
                              config=RebalancerConfig(max_attempts=1))
            with pytest.raises(MigrationError):
                await rb.move_bucket_outcome(0, "shard-1")
            # no resume needed: the abort already ran
            assert await cl.pools["shard-0"].fetchval("SELECT state FROM owned_buckets WHERE bucket=0") == "active"
            assert await cl.pools["shard-1"].fetchval("SELECT count(*) FROM owned_buckets WHERE bucket=0") == 0
            assert await cl.pools["shard-1"].fetchval("SELECT count(*) FROM tasks WHERE bucket=0") == 0
            assert await pools.identity.fetchval("SELECT phase FROM bucket_migrations WHERE bucket=0") == "aborted"
            assert not await check_i6(cl)
        finally:
            await cl.close()
            await pools.close()


async def test_tick_aborts_persistently_failing_migration():
    async with temp_cluster(n_shards=2) as c:
        cl = await Cluster(c.identity_dsn, c.shard_dsns).start()
        pools = await Pools(c.identity_dsn, cfg=c.settings()).start()
        try:
            await _seed(cl, [0, 2])
            await FakeRelay(cl).drain_all()       # source outbox drained → cleanup can finish

            def hook(p, b):
                if b == 0 and p == "copying:target_written":
                    raise RuntimeError("persistent failure")

            rb = PgRebalancer(pools, None, None, c.settings(), hook=hook,
                              config=RebalancerConfig(max_drive_failures=3, move_pause_s=0))
            for b in (0, 2):
                await rb.mover.plan(b, "shard-1")
            for _ in range(3):
                await rb.tick()                   # bucket 2 completes; bucket 0 fails 3x → aborted
            phases = {r["bucket"]: r["phase"] for r in await pools.identity.fetch(
                "SELECT bucket, phase FROM bucket_migrations")}
            assert phases == {0: "aborted", 2: "cleaned"}
            assert not await check_i6(cl)
        finally:
            await cl.close()
            await pools.close()


@pytest.mark.parametrize("mode", ["full", "diff"])
async def test_large_bucket_fence_time(mode):
    """~48k rows in one bucket (incl. outbox history): how the fenced window scales per mode."""
    async with temp_cluster(n_shards=2) as c:
        cl = await Cluster(c.identity_dsn, c.shard_dsns).start()
        pools = await Pools(c.identity_dsn, cfg=c.settings()).start()
        try:
            s0 = cl.pools["shard-0"]
            async with s0.acquire() as conn:
                await conn.execute("""
                  INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes)
                  SELECT gen_random_uuid(), '004' || lpad(to_hex(g), 61, '0'), 4,
                         '00000000-0000-4000-8000-00000000c0de', 'k' || g, 'image', 1
                  FROM generate_series(1, 12000) g;
                  INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state)
                  SELECT gen_random_uuid(), 4, asset_id, project_id, 'label', 'queued' FROM assets WHERE bucket = 4;
                  INSERT INTO outbox (event_id, bucket, event_type, aggregate_id, payload, published_at)
                  SELECT gen_random_uuid(), 4, 'TaskCreated', task_id, '{"k": 1}'::jsonb, now()
                  FROM tasks t CROSS JOIN generate_series(1, 2) WHERE bucket = 4;""")
            rows = sum([await s0.fetchval(f"SELECT count(*) FROM {t} WHERE bucket=4")
                        for t in ("assets", "tasks", "outbox")])
            rb = PgRebalancer(pools, None, None, c.settings(),
                              config=RebalancerConfig(fenced_recopy=mode, fence_budget_s=60))
            t0 = time.monotonic()
            out = await rb.move_bucket_outcome(4, "shard-1")
            total = time.monotonic() - t0
            assert out.status == "cleaned"
            print(f"\nLARGE BUCKET mode={mode} rows={rows} fence_ms={out.fence_ms:.0f} "
                  f"total_move_s={total:.2f} loadavg1={os.getloadavg()[0]:.1f}")
            assert not await check_i6(cl)
        finally:
            await cl.close()
            await pools.close()


def _cli(env, *args) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "corpus.rebalancer", *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=120)


async def test_cli_status_and_move():
    async with temp_cluster(n_shards=2) as c:
        env = {**os.environ, "PYTHONPATH": str(ROOT), "CORPUS_IDENTITY_DSN": c.identity_dsn,
               "CORPUS_REDIS_URL": "redis://127.0.0.1:1/0",   # unreachable → runs without Redis
               "CORPUS_REDIS_PREFIX": c.redis_prefix}
        r = await asyncio.to_thread(_cli, env, "move", "6", "shard-1")
        assert r.returncode == 0, r.stderr
        out = json.loads(r.stdout.strip().splitlines()[-1])
        assert out["status"] == "cleaned" and out["to"] == "shard-1" and out["epoch"] == 2
        r = await asyncio.to_thread(_cli, env, "status")
        assert r.returncode == 0, r.stderr
        st = json.loads(r.stdout)
        assert {s["shard_id"]: s["buckets"] for s in st["shards"]} == {"shard-0": 2047, "shard-1": 2049}
        assert st["migrations"] == {"cleaned": 1}
        assert all("corpus:corpus" not in s["dsn"] for s in st["shards"])
