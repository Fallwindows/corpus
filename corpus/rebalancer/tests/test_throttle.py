"""Move throttle (behavior.md §8 "throttled so moving never doubles latency"; FINDING-301).

Pure: per-process API stats aggregation, MoveThrottle under (a) several processes with very
different p95s, (b) rising load, (c) a genuine latency doubling.
DB + real Redis (own temp prefix): the router's per-process keys feed PgRebalancer.tick(), which
does not stall; a doubled p95 slows a split down to the minimum-progress rate but completes it.
"""
from __future__ import annotations

import math
import random

import pytest
import redis.asyncio as aioredis

from corpus.common.db import Pools
from corpus.common.testing import temp_cluster
from corpus.core.routing import ShardRouter
from corpus.rebalancer import PgRebalancer, RebalancerConfig
from corpus.rebalancer import policy as P

TICK = 5.0
CFG = RebalancerConfig(move_batch=64, throttle_factor=2.0, throttle_min_p95_ms=250.0,
                       baseline_window_s=300.0, baseline_percentile=0.2,
                       min_progress_interval_s=10.0, min_progress_batch=8, apistats_min_count=20)


def proc(p95, count, inflight=0, raw=False):
    h = {"p95_ms": p95, "count_10s": count, "inflight": inflight}
    if raw:   # as redis-py returns it
        return {k.encode(): str(v).encode() for k, v in h.items()}
    return h


# ----------------------------------------------------------------------------- aggregation
def test_aggregate_ignores_low_traffic_processes_and_sums_inflight():
    procs = [proc(90, 300, 3, raw=True), proc(80, 100, 1), proc(24, 10, 0, raw=True),   # sweeper
             proc(0.0, 0, 0)]                                                          # idle
    p95, inflight = P.aggregate_apistats(procs, CFG)
    assert p95 == pytest.approx((90 * 300 + 80 * 100) / 400)
    assert inflight == 4
    p95, _ = P.aggregate_apistats(procs, CFG.with_(apistats_merge="max"))
    assert p95 == 90
    assert P.aggregate_apistats([proc(24, 10, 2)], CFG) == (None, 2)   # too little traffic
    assert P.aggregate_apistats([], CFG) == (None, None)


# ----------------------------------------------------------------------------- MoveThrottle
def _run(thr: P.MoveThrottle, p95_at, planned: int, t0: float, max_ticks: int = 10_000):
    """Simulate ticks every TICK s: allowance consumed from `planned`, then the post-tick sample
    is observed (the same order as PgRebalancer.tick). Returns (ticks, allowances)."""
    allow_log, t, cur = [], t0, p95_at(t0)
    for k in range(max_ticks):
        if planned <= 0:
            return k, allow_log
        a = thr.planned_allowance(["shard-0", "shard-1"], {"shard-0": cur}, t)
        if a:
            thr.started(t)
        planned -= min(a, planned)
        allow_log.append(a)
        t += TICK
        cur = p95_at(t)
        thr.observe("shard-0", cur, t)
    raise AssertionError("split did not complete")


def _warm(thr, p95_at, until):
    t = 0.0
    while t < until:
        thr.observe("shard-0", p95_at(t), t)
        t += TICK
    return t


def test_processes_with_very_different_p95s_do_not_stall():
    """The FINDING-301 shape: pods at ~90 ms (300 req/10 s) and a sweeper at ~24 ms (10 req/10 s)
    publish concurrently. The old last-writer-wins hash flipped between them (base 24, current 90
    → permanently throttled); the aggregate is stable and the split runs at full speed."""
    rng = random.Random(7)

    def agg(_t):
        procs = [proc(rng.uniform(80, 100), rng.randint(250, 320)) for _ in range(8)]
        procs.append(proc(rng.uniform(20, 26), 10))
        return P.aggregate_apistats(procs, CFG)[0]

    thr = P.MoveThrottle(CFG)
    t = _warm(thr, agg, 120)
    ticks, allows = _run(thr, agg, 2048, t)
    assert set(allows) == {CFG.move_batch} and ticks == 2048 // CFG.move_batch
    # the old algorithm on the same data: baseline = sweeper sample, current = a pod sample
    assert 90 > CFG.throttle_factor * 24


def test_rising_load_split_completes_within_bound():
    """p95 rises 3%/tick from 120 ms (it is why we split), well past 2x any baseline and the
    floor: the split still completes, at no less than the minimum-progress rate."""
    def p95_at(t):
        return min(120 * 1.03 ** (t / TICK), 5000)

    thr = P.MoveThrottle(CFG)
    t = _warm(thr, p95_at, 60)
    planned = 2048
    ticks, allows = _run(thr, p95_at, planned, t)
    assert 0 in allows and CFG.min_progress_batch in allows        # it did throttle
    assert CFG.move_batch in allows                                # ...not from the start
    # bound: never slower than min_progress_batch per min_progress_interval_s (+1 tick rounding)
    bound_ticks = math.ceil(planned / CFG.min_progress_batch) * math.ceil(
        CFG.min_progress_interval_s / TICK) + 1
    assert ticks <= bound_ticks
    # every window of min_progress_interval_s started at least min_progress_batch moves
    per = int(CFG.min_progress_interval_s / TICK)
    for i in range(0, len(allows) - per):
        assert sum(allows[i:i + per]) >= CFG.min_progress_batch


def test_genuine_latency_doubling_slows_moves_but_does_not_stop_them():
    state = {"p95": 100.0}
    thr = P.MoveThrottle(CFG)
    t = _warm(thr, lambda _t: state["p95"], 120)
    assert thr.baseline("shard-0", t) == 100.0
    assert thr.planned_allowance(["shard-0"], {"shard-0": 100.0}, t) == CFG.move_batch
    thr.started(t)
    # latency triples while moving: throttled to min_progress_batch every 10 s (every other tick)
    state["p95"] = 300.0
    allows = []
    for _ in range(12):
        t += TICK
        a = thr.planned_allowance(["shard-0"], {"shard-0": state["p95"]}, t)
        if a:
            thr.started(t)
        allows.append(a)
        thr.observe("shard-0", state["p95"], t)
    assert thr.throttled
    assert allows == [0, CFG.min_progress_batch] * 6
    assert thr.baseline("shard-0", t) == 100.0       # throttled samples never become the baseline
    # latency recovers → full speed again
    t += TICK
    assert thr.planned_allowance(["shard-0"], {"shard-0": 110.0}, t) == CFG.move_batch
    assert not thr.throttled


def test_absolute_floor_and_missing_data_never_throttle():
    thr = P.MoveThrottle(CFG)
    t = _warm(thr, lambda _t: 30.0, 60)
    # 70 ms is > 2x 30 ms but below the 250 ms floor: not worth slowing a split for
    assert thr.planned_allowance(["shard-0"], {"shard-0": 70.0}, t) == CFG.move_batch
    assert thr.planned_allowance(["shard-0"], {"shard-0": None}, t) == CFG.move_batch
    # no baseline at all (fresh process mid-split): not throttled
    assert P.MoveThrottle(CFG).planned_allowance(["x"], {"x": 9999.0}, t) == CFG.move_batch
    # a throttled period longer than the window ages the old baseline out → the new level
    # becomes the baseline after at most baseline_window_s
    assert thr.planned_allowance(["shard-0"], {"shard-0": 400.0}, t) == CFG.min_progress_batch
    for k in range(int(CFG.baseline_window_s / TICK) + 2):
        thr.observe("shard-0", 400.0, t + k * TICK)
    t2 = t + (int(CFG.baseline_window_s / TICK) + 2) * TICK
    assert thr.planned_allowance(["shard-0"], {"shard-0": 400.0}, t2) == CFG.move_batch


# ----------------------------------------------------------------------------- DB + Redis wiring
async def _plan(pools, buckets, src="shard-0", dst="shard-1"):
    await pools.identity.execute(
        "INSERT INTO bucket_migrations (migration_id, bucket, source_shard, target_shard, phase, started_at) "
        "SELECT gen_random_uuid(), u.b, $2, $3, 'planned', now() + u.ord * interval '1 microsecond' "
        "FROM unnest($1::int[]) WITH ORDINALITY AS u(b, ord)", buckets, src, dst)


async def _phases(pools):
    return {r["phase"]: r["n"] for r in await pools.identity.fetch(
        "SELECT phase, count(*) AS n FROM bucket_migrations GROUP BY phase")}


async def _cleanup_redis(r, prefix):
    keys = [k async for k in r.scan_iter(match=f"{prefix}*")]
    if keys:
        await r.delete(*keys)


async def test_tick_aggregates_router_per_process_keys_and_does_not_stall():
    async with temp_cluster(n_shards=2) as c:
        s = c.settings()
        pools = await Pools(c.identity_dsn, cfg=s).start()
        r = aioredis.Redis.from_url(s.redis_url, decode_responses=False)
        clock = [0.0]
        cfg = CFG.with_(move_batch=16, move_concurrency=4, tick_drain_wait_s=2, split_high=100.0)
        rb = PgRebalancer(pools, None, r, s, config=cfg, clock=lambda: clock[0])
        routers = []
        try:
            # 3 API "pods" (~90 ms, 300 req) + a sweeper (24 ms, 10 req), each its own process key
            for p95_s, n in ((0.085, 300), (0.090, 300), (0.095, 300), (0.024, 10)):
                rt = ShardRouter(pools, r, s)
                for _ in range(n):
                    rt.record_latency("shard-0", p95_s, True)
                routers.append(rt)

            async def publish():
                for rt in routers:
                    await rt.publish_stats_now()
                # the legacy single key ends up holding the sweeper's view (last writer)
                await routers[-1].publish_stats_now()

            for _ in range(4):                       # baseline history
                await publish()
                await rb.tick()
                clock[0] += TICK
            assert rb._prev["shard-0"].p95_ms == pytest.approx(90.0, abs=0.5)
            buckets = list(range(0, 32, 2))          # 16 buckets owned by shard-0
            await _plan(pools, buckets)
            await publish()
            await rb.tick()
            assert not rb.throttle.throttled
            assert (await _phases(pools)).get("cleaned") == len(buckets)   # one tick, no stall
            st = await rb.status()
            assert st["throttle"]["baseline_p95_ms"]["shard-0"] == pytest.approx(90.0, abs=0.5)
        finally:
            await _cleanup_redis(r, c.redis_prefix)
            await r.aclose()
            await pools.close()


async def test_tick_throttles_doubled_latency_but_split_completes():
    async with temp_cluster(n_shards=2) as c:
        s = c.settings()
        pools = await Pools(c.identity_dsn, cfg=s).start()
        r = aioredis.Redis.from_url(s.redis_url, decode_responses=False)
        clock = [0.0]
        cfg = CFG.with_(move_batch=64, move_concurrency=4, tick_drain_wait_s=2, split_high=100.0,
                        min_progress_batch=4, min_progress_interval_s=10.0)
        rb = PgRebalancer(pools, None, r, s, config=cfg, clock=lambda: clock[0])
        pre = f"{c.redis_prefix}apistats:shard-0:"

        async def publish(p95):
            for i in range(4):
                await r.hset(f"{pre}pod-{i}", mapping={"p95_ms": p95, "inflight": 2, "count_10s": 300,
                                                       "errors_10s": 0, "ts": 0, "proc": f"pod-{i}"})
                await r.expire(f"{pre}pod-{i}", 10)
            # a low-traffic process with a tiny p95 (ignored) and the stale legacy key (ignored
            # because per-process keys exist)
            await r.hset(f"{pre}sweeper", mapping={"p95_ms": 5, "count_10s": 3})
            await r.hset(f"{c.redis_prefix}apistats:shard-0", mapping={"p95_ms": 5})
            await r.expire(f"{pre}sweeper", 10)

        try:
            for _ in range(6):
                await publish(100)
                await rb.tick()
                clock[0] += TICK
            assert rb._prev["shard-0"].inflight == 8
            await publish(400)                       # latency quadruples (above the 250 ms floor)
            await rb.tick()                          # sampled before the split's first move tick
            clock[0] += TICK
            buckets = list(range(0, 24, 2))          # 12 buckets
            await _plan(pools, buckets)
            cleaned, ticks = [], 0
            while (await _phases(pools)).get("cleaned", 0) < len(buckets):
                await publish(400)
                await rb.tick()
                ticks += 1
                cleaned.append((await _phases(pools)).get("cleaned", 0))
                clock[0] += TICK
                assert ticks <= 6, cleaned           # bounded: 12 / 4 per 10 s
            assert rb.throttle.throttled
            steps = [b - a for a, b in zip([0] + cleaned, cleaned)]
            assert steps == [4, 0, 4, 0, 4], steps   # slowed to the minimum-progress rate, never 0 for long
            assert rb.throttle.baseline("shard-0", clock[0]) == 100
        finally:
            await _cleanup_redis(r, c.redis_prefix)
            await r.aclose()
            await pools.close()
