"""Policy: synthetic pressure → split decision → correct bucket halves; plus one DB-backed tick."""
from __future__ import annotations

import asyncio
import json
import os

import asyncpg
import pytest

from corpus.common.db import Pools
from corpus.common.migrate import apply_shard
from corpus.common.testing import DEFAULT_SERVER, _with_db, temp_cluster
from corpus.rebalancer import PgRebalancer, RebalancerConfig
from corpus.rebalancer import policy as P

CFG = RebalancerConfig(split_high=0.8, split_sustain_s=30, xact_capacity_tps=1000,
                       backend_capacity=20, p95_target_ms=200, inflight_capacity=50)


def S(t, x, active=0, size=0, p95=None, inflight=None, sid="shard-0"):
    return P.ShardSample(sid, t, x, active, size, p95, inflight)


def test_pressure_components():
    p, comp = P.pressure(S(0, 0), S(10, 5000), CFG)            # 500 tps / 1000
    assert comp["xact"] == pytest.approx(0.5) and p == pytest.approx(0.5)
    p, comp = P.pressure(S(0, 0), S(10, 5000, active=18), CFG)  # backends dominate
    assert p == pytest.approx(0.9)
    p, comp = P.pressure(S(0, 0), S(10, 0, p95=300), CFG)       # API p95 dominates
    assert p == pytest.approx(1.5) and "inflight" not in comp
    p, _ = P.pressure(None, S(10, 99999), CFG)                  # first sample: no rate yet
    assert p == 0.0
    p, _ = P.pressure(S(0, 100), S(10, 50), CFG)                # stats reset → no negative rate
    assert p == 0.0


def test_sustain_requires_continuous_pressure():
    tr = P.SustainTracker(CFG)
    assert not tr.update("a", 0.9, 0)
    assert not tr.update("a", 0.9, 29)
    assert tr.update("a", 0.9, 30)
    assert not tr.update("a", 0.5, 31)          # dip resets
    assert not tr.update("a", 0.95, 32)
    assert not tr.update("a", 0.95, 61)
    assert tr.update("a", 0.95, 62)


def test_synthetic_load_drives_split_decision_and_halves():
    """Simulate 60 s of samples: shard-0 ramps to 1.5k tps, shard-1 idles."""
    tr = P.SustainTracker(CFG)
    prev: dict = {}
    decided = None
    for t in range(0, 61, 5):
        pressures, sustained = {}, {}
        for sid, tps in (("shard-0", 300 if t < 10 else 1500), ("shard-1", 50)):
            cur = S(t, (prev[sid].xacts if sid in prev else 0) + tps * 5, sid=sid)
            pressures[sid], _ = P.pressure(prev.get(sid), cur, CFG)
            prev[sid] = cur
            sustained[sid] = tr.update(sid, pressures[sid], t)
        hot = P.choose_hot(pressures, sustained)
        if hot and decided is None:
            decided = (t, hot)
    assert decided == (40, "shard-0")           # first 1.5k-tps sample at t=10, + 30 s sustained

    owned = list(range(0, 16))
    counts = {b: float(100 - b) for b in owned}  # bucket 0 busiest
    assert P.choose_buckets(owned, counts, "busiest_half") == list(range(8))
    bal = P.choose_buckets(owned, counts, "balanced")
    assert len(bal) == 8
    moved_load = sum(counts[b] for b in bal)
    assert abs(moved_load - sum(counts.values()) / 2) <= 10
    # no counts at all (fresh shard): deterministic lowest half
    assert P.choose_buckets(owned, {}, "busiest_half") == list(range(8))
    assert P.choose_buckets([5], {}, "busiest_half") == []
    assert P.choose_buckets(list(range(7)), {}, "balanced").__len__() == 3


def test_next_shard_id_and_hot_choice():
    assert P.next_shard_id(["shard-0"]) == "shard-1"
    assert P.next_shard_id(["shard-0", "shard-3", "shard-1"]) == "shard-4"
    assert P.choose_hot({"a": 2.0, "b": 3.0}, {"a": True, "b": False}) == "a"
    assert P.choose_hot({"a": 2.0, "b": 3.0}, {"a": True, "b": True}) == "b"
    assert P.choose_hot({"a": 2.0}, {"a": False}) is None


def test_choose_hot_near_tie_prefers_most_buckets():
    # FINDING-303: router-equalised xact rates; shard-1 holds half of all data.
    pr = {"shard-0": 574.0, "shard-1": 546.0, "shard-2": 606.0}
    ok = dict.fromkeys(pr, True)
    bc = {"shard-0": 1024, "shard-1": 2048, "shard-2": 1024}
    assert P.choose_hot(pr, ok) == "shard-2"                      # legacy behaviour w/o counts
    assert P.choose_hot(pr, ok, bc) == "shard-1"                  # 546 >= 0.9 * 606
    assert P.choose_hot({**pr, "shard-1": 400.0}, ok, bc) == "shard-2"   # outside the band
    eq = dict.fromkeys(pr, 1024)                                  # equal buckets -> size, then pressure
    assert P.choose_hot(pr, ok, eq, {"shard-0": 9, "shard-1": 5, "shard-2": 1}) == "shard-0"
    assert P.choose_hot(pr, ok, eq) == "shard-2"
    assert P.choose_hot(pr, ok, bc, near_tie_band=0.01) == "shard-2"      # band configurable
    assert P.choose_hot(pr, {**ok, "shard-1": False}, bc) == "shard-2"    # only sustained shards; equal buckets -> pressure


def test_split_sequence_1_2_4_ends_at_1024_each():
    # Router equalises load (pressures within a few %); the newest shard is marginally hottest,
    # as in the finding. Only the bucket-count tie-break keeps the layout even.
    owned = {"shard-0": 4096}
    for _ in range(3):
        pr = {s: 600.0 for s in owned}
        newest = max(owned, key=lambda s: int(s.rsplit("-", 1)[1]))
        pr[newest] = 620.0
        hot = P.choose_hot(pr, dict.fromkeys(pr, True), owned)
        moved = len(P.choose_buckets(list(range(owned[hot])), {}, "busiest_half"))
        owned[hot] -= moved
        owned[P.next_shard_id(list(owned))] = moved
    assert owned == {"shard-0": 1024, "shard-1": 1024, "shard-2": 1024, "shard-3": 1024}


class FakeProvisioner:
    """Creates a throw-away database as the 'new shard' (no docker)."""

    def __init__(self, prefix: str):
        self.prefix = prefix
        self.server = os.environ.get("CORPUS_TEST_PG", DEFAULT_SERVER)
        self.created: list[str] = []

    async def provision(self, shard_id: str) -> str:
        db = f"{self.prefix}_{shard_id.replace('-', '')}_new"
        c = await asyncpg.connect(self.server)
        try:
            await c.execute(f'CREATE DATABASE "{db}"')
        finally:
            await c.close()
        self.created.append(db)
        dsn = _with_db(self.server, db)
        await apply_shard(dsn)
        return dsn

    async def drop(self) -> None:
        for db in self.created:
            c = await asyncpg.connect(self.server)
            try:
                await c.execute(f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
            finally:
                await c.close()


class FakeRedis:
    def __init__(self, apistats: dict):
        self.apistats = apistats
        self.kv: dict = {}

    async def hgetall(self, k):
        return self.apistats.get(k, {})

    async def set(self, k, v, ex=None):
        self.kv[k] = v

    async def get(self, k):
        return self.kv.get(k)

    async def hset(self, k, mapping):
        self.kv[k] = mapping

    async def expire(self, k, s):
        pass


async def test_tick_splits_hot_shard_and_moves_busiest_half(tmp_path):
    async with temp_cluster(n_shards=1) as c:
        prov = FakeProvisioner(c.prefix)
        pools = await Pools(c.identity_dsn, cfg=c.settings()).start()
        redis = FakeRedis({})                    # no API stats yet → shard not hot
        log_path = tmp_path / "ev.jsonl"
        cfg = RebalancerConfig(split_sustain_s=0, split_high=0.8, p95_target_ms=300, move_batch=4,
                               move_concurrency=2, tick_drain_wait_s=2, events_log_path=str(log_path),
                               throttle_factor=1000)
        clock = [0.0]
        published = []

        async def pub(env):
            published.append(env)

        rb = PgRebalancer(pools, prov, redis, c.settings(), config=cfg, publisher=pub,
                          clock=lambda: clock[0])
        try:
            s0 = await pools.shard("shard-0")
            await rb.tick()                      # baseline outbox seq; pressure ~0
            assert await pools.identity.fetchval("SELECT count(*) FROM bucket_migrations") == 0
            redis.apistats[f"{c.redis_prefix}apistats:shard-0"] = {b"p95_ms": b"900", b"inflight": b"3"}
            # writes concentrated on buckets 4000..4095 (busiest) after the baseline
            async with s0.acquire() as conn:
                await conn.executemany(
                    "INSERT INTO outbox (event_id, bucket, event_type, aggregate_id, payload, published_at) "
                    "VALUES (gen_random_uuid(), $1, 'X', gen_random_uuid(), '{}'::jsonb, now())",
                    [(b,) for b in range(4000, 4096) for _ in range(3)])
            clock[0] = 5.0
            await rb.tick()                      # p95 900/300 = 3.0, sustain 0 → provision + plan
            assert redis.kv[f"{c.redis_prefix}shardload:shard-0"] == "3.0000"
            planned = await pools.identity.fetch(
                "SELECT bucket, source_shard, target_shard FROM bucket_migrations ORDER BY bucket")
            assert len(planned) == 2048
            assert {r["target_shard"] for r in planned} == {"shard-1"}
            buckets = [r["bucket"] for r in planned]
            assert set(range(4000, 4096)) <= set(buckets)        # busiest included
            assert buckets[:10] == list(range(10))               # rest: deterministic lowest numbers
            assert [e.event_type for e in published] == ["ShardProvisioned"]
            clock[0] = 10.0
            await rb.tick()                      # moves one batch (4 buckets, busiest-first order)
            moved = await pools.identity.fetch(
                "SELECT bucket FROM bucket_migrations WHERE phase='cleaned' ORDER BY bucket")
            assert len(moved) == 4
            assert all(4000 <= r["bucket"] < 4096 for r in moved)  # busiest moved first
            assert sum(1 for e in published if e.event_type == "BucketMoved") == 4
            lines = [json.loads(x) for x in log_path.read_text().splitlines()]
            assert lines[0]["event_type"] == "ShardProvisioned" and lines[0]["shard_id"] == "shard-1"
            # while migrations are live, no further split is decided even if still hot
            clock[0] = 15.0
            await rb.tick()
            assert await pools.identity.fetchval("SELECT count(*) FROM shards") == 2
            st = await rb.status()
            assert st["migrations"]["cleaned"] == 8
        finally:
            await pools.close()
            await prov.drop()
