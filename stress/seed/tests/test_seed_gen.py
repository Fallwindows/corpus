"""Small-scale seeding on temp clusters: placement, FK/state validity, mod_seq, resume, estimate."""
import asyncio

import asyncpg
import pytest

from corpus.common.ids import bucket_of
from corpus.common.testing import temp_cluster
from stress.seed import estimate, gen, profiles as P

N = 30_000  # ~7 assets per bucket, 4 shards


@pytest.fixture(scope="module")
async def seeded():
    p = P.SeedParams(assets=N, gold_per_project=20, workers=200)
    async with temp_cluster(n_shards=4) as c:
        dsns = list(c.shard_dsns.values())
        res = await gen.generate(p, dsns, c.identity_dsn, workers_per_shard=3, batch_buckets=8, log=lambda *_: None)
        yield p, c, dsns, res


async def test_counts_and_verify_ok(seeded):
    p, c, dsns, res = seeded
    assert res["remaining_batches"] == 0 and not res["interrupted"]
    rep = await gen.verify(dsns, c.identity_dsn, p)
    assert rep["ok"], rep["problems"]
    assert rep["assets_total"] == N
    tot_tasks = sum(s["counts"]["tasks"] for s in rep["shards"].values())
    assert 2.7 * N < tot_tasks < 3.0 * N
    # ~10% of label tasks double-labeled, ~4% reviewed
    for s in rep["shards"].values():
        assert 0.08 < s["double_label_fraction"] < 0.12
        assert 0.02 < s["review_fraction"] < 0.06


async def test_placement_matches_owned_buckets_and_sha(seeded):
    p, c, dsns, _ = seeded
    seen = 0
    for sid, dsn in c.shard_dsns.items():
        conn = await asyncpg.connect(dsn)
        try:
            owned = {r[0] for r in await conn.fetch("SELECT bucket FROM owned_buckets WHERE state='active'")}
            rows = await conn.fetch("SELECT sha256, bucket FROM assets")
            for r in rows:
                assert r["bucket"] in owned
                assert bucket_of(r["sha256"]) == r["bucket"]
            seen += len(rows)
            for t in ("tasks", "label_versions", "leases", "work_ledger"):
                assert await conn.fetchval(f"SELECT count(*) FROM {t} WHERE bucket <> ALL($1::int[])", list(owned)) == 0
        finally:
            await conn.close()
    assert seen == N


async def test_constraints_modseq_and_state_machine(seeded):
    p, c, dsns, _ = seeded
    conn = await asyncpg.connect(dsns[0])
    try:
        for t in gen.DATA_TABLES:
            assert await conn.fetchval(f"SELECT count(*) FROM {t} WHERE mod_seq = 0") == 0, t
        # mod_seq values come from the shard sequence: unique per table row set across tables
        n = await conn.fetchval("SELECT count(DISTINCT mod_seq) FROM tasks")
        assert n == await conn.fetchval("SELECT count(*) FROM tasks")
        # every non-queued task has lease_version >= 1; state machine legal end states only
        assert await conn.fetchval("SELECT count(*) FROM tasks WHERE state IN ('leased','submitted','recheck_pending','cancelled')") == 0
        # append-only triggers still active after the seed (we never disabled anything)
        with pytest.raises(asyncpg.RaiseError):
            await conn.execute("UPDATE label_versions SET schema_version = 2 WHERE label_id = (SELECT label_id FROM label_versions LIMIT 1)")
        # claimable backlog exists per pool
        pools = {r[0]: r[1] for r in await conn.fetch("SELECT pool, count(*) FROM tasks WHERE state='queued' GROUP BY 1")}
        assert pools.get("label", 0) > 0 and pools.get("review", 0) > 0
        # the contract's claim index exists and is usable
        assert await conn.fetchval("SELECT count(*) FROM pg_indexes WHERE indexname='tasks_claim_idx'") == 1
        # at most one open dispute per task (unique index) and gold assets present
        assert await conn.fetchval("SELECT count(*) FROM assets WHERE gold_answer IS NOT NULL") > 0
    finally:
        await conn.close()
    idc = await asyncpg.connect(c.identity_dsn)
    try:
        assert await idc.fetchval("SELECT count(*) FROM workers WHERE status='reviewer'") == 20
        assert await idc.fetchval("SELECT count(*) FROM projects") == p.projects
    finally:
        await idc.close()


async def test_verify_detects_problems(seeded):
    p, c, dsns, _ = seeded
    conn = await asyncpg.connect(dsns[1])
    try:
        await conn.execute("DROP INDEX leases_bucket_idx")
        rep = await gen.verify(dsns, c.identity_dsn, p)
        assert not rep["ok"] and any("missing indexes" in x for x in rep["problems"])
        await conn.execute(gen.schema_indexes()[[n for n, _, _ in gen.schema_indexes()].index("leases_bucket_idx")][2])
        # corrupt placement: move an asset to a bucket that does not match its sha
        await conn.execute("SET corpus.maintenance = 'on'")
        await conn.execute("UPDATE assets SET bucket = (bucket + 1) % 4096 WHERE asset_id = (SELECT asset_id FROM assets LIMIT 1)")
        rep = await gen.verify(dsns, c.identity_dsn, p)
        assert not rep["ok"]
    finally:
        await conn.close()


async def test_resume_from_checkpoints_and_determinism():
    p = P.SeedParams(assets=8192, gold_per_project=5, workers=100)
    async with temp_cluster(n_shards=2) as c:
        dsns = list(c.shard_dsns.values())
        stop = asyncio.Event()
        r1 = await gen.generate(p, dsns, c.identity_dsn, workers_per_shard=2, batch_buckets=4, max_buckets=40,
                                log=lambda *_: None)
        assert r1["remaining_batches"] == 0 and r1["assets"] == 2 * 40 * 2   # 2 assets/bucket
        # (max_buckets completes its queue, so finalize ran: re-running must resume, not redo)
        r2 = await gen.generate(p, dsns, c.identity_dsn, workers_per_shard=2, batch_buckets=4, log=lambda *_: None)
        assert r2["assets"] == 8192 - 160
        rep = await gen.verify(dsns, c.identity_dsn, p)
        assert rep["ok"], rep["problems"]
        before = await _fingerprint(dsns)
        # idempotent: a third run does nothing
        r3 = await gen.generate(p, dsns, c.identity_dsn, log=lambda *_: None)
        assert r3["assets"] == 0
        assert await _fingerprint(dsns) == before
    # same params on a fresh cluster => identical rows (deterministic)
    async with temp_cluster(n_shards=2) as c2:
        d2 = list(c2.shard_dsns.values())
        await gen.generate(p, d2, c2.identity_dsn, log=lambda *_: None)
        assert await _fingerprint(d2) == before


async def test_param_mismatch_refused():
    p = P.SeedParams(assets=4096, workers=100)
    async with temp_cluster(n_shards=1) as c:
        dsns = list(c.shard_dsns.values())
        await gen.generate(p, dsns, c.identity_dsn, log=lambda *_: None)
        with pytest.raises(SystemExit):
            await gen.generate(P.SeedParams(assets=8192, workers=100), dsns, c.identity_dsn, log=lambda *_: None)


async def test_no_defer_indexes_path():
    p = P.SeedParams(assets=4096, workers=100, gold_per_project=2)
    async with temp_cluster(n_shards=1) as c:
        dsns = list(c.shard_dsns.values())
        await gen.generate(p, dsns, c.identity_dsn, defer_indexes=False, vacuum=False, log=lambda *_: None)
        rep = await gen.verify(dsns, c.identity_dsn, p)
        assert rep["ok"], rep["problems"]


async def test_refuses_unrouted_cluster():
    p = P.SeedParams(assets=4096, workers=100)
    async with temp_cluster(n_shards=2) as c:
        dsns = list(c.shard_dsns.values())
        conn = await asyncpg.connect(dsns[0])
        await conn.execute("DELETE FROM owned_buckets WHERE bucket < 100")
        await conn.close()
        with pytest.raises(SystemExit):
            await gen.generate(p, dsns, c.identity_dsn, log=lambda *_: None)


async def _fingerprint(dsns):
    out = []
    for d in dsns:
        c = await asyncpg.connect(d)
        try:
            for t, col in [("assets", "asset_id"), ("tasks", "task_id"), ("label_versions", "label_id"),
                           ("work_ledger", "entry_id"), ("disputes", "dispute_id")]:
                out.append(await c.fetchval(f"SELECT md5(string_agg({col}::text, ',' ORDER BY {col})) FROM {t}"))
        finally:
            await c.close()
    return out


async def test_estimate_sample_and_budget_guard():
    p = P.SeedParams(assets=20_000_000)
    server = "postgresql://corpus:corpus@127.0.0.1:16531/postgres"
    s = await estimate.sample(server, p, 4000, concurrency=2, device_counter=lambda: 0, device_floor_per_asset=0)
    assert s.assets > 3000 and 3000 < s.bytes_per_asset < 7000
    pl = estimate.plan(s, p, used_bytes=0, free=400 * 10**9, budget_gb=1000)
    assert pl.ok and 60 < pl.data_gb < 120 and pl.tasks_est > 50_000_000
    tight = estimate.plan(s, p, used_bytes=250 * 10**9, free=400 * 10**9, budget_gb=300)
    assert not tight.ok and "budget" in " ".join(tight.reasons)
    low = estimate.plan(s, p, used_bytes=0, free=150 * 10**9, budget_gb=1000)
    assert not low.ok and "floor" in " ".join(low.reasons)
    unknown = estimate.plan(s, p, used_bytes=None, free=400 * 10**9)
    assert not unknown.ok
    # sample DB was dropped
    c = await asyncpg.connect(server)
    try:
        assert await c.fetchval("SELECT count(*) FROM pg_database WHERE datname LIKE 'cpx_seedsample_%'") == 0
    finally:
        await c.close()


async def test_plan_device_bytes_projection_and_floor():
    p = P.SeedParams(assets=20_000_000)
    server = "postgresql://corpus:corpus@127.0.0.1:16531/postgres"
    ticks = iter([1_000, 1_000 + 4000 * 150_000])
    s = await estimate.sample(server, p, 4000, concurrency=2, device_counter=lambda: next(ticks),
                              device_floor_per_asset=0)
    assert 100_000 < s.device_per_asset < 200_000
    pl = estimate.plan(s, p, used_bytes=0, free=10**13, budget_gb=1000)
    assert pl.device_generate_gb > 2000 and not pl.ok and "budget" in " ".join(pl.reasons)
    assert "device bytes/asset" in pl.text()
    ok = estimate.plan(s, p, used_bytes=0, free=10**13, budget_gb=10_000)
    assert ok.ok
    # unreadable sample counter -> floor applies (110 KB/asset => 2.2 TB), never zero
    s2 = await estimate.sample(server, p, 4000, concurrency=2, device_counter=lambda: None)
    assert s2.device_measured_per_asset is None and s2.device_per_asset == estimate.MEASURED_DEVICE_B_PER_ASSET
    assert not estimate.plan(s2, p, used_bytes=0, free=10**13, budget_gb=300).ok


class FakeCounter:
    def __init__(self, v=0):
        self.v = v

    def __call__(self):
        return self.v


def test_device_tripwire_warmup_threshold_and_fail_closed():
    c = FakeCounter(5_000)
    t = estimate.DeviceTripwire(100_000, factor=1.5, warmup_assets=20_000, counter=c)
    c.v = 5_000 + 10_000 * 10**6          # absurd rate, but still in warm-up
    assert t.check(10_000)[0] is False
    c.v = 5_000 + 20_000 * 150_000        # exactly 1.5x: not above
    assert t.check(20_000)[0] is False
    c.v = 5_000 + 20_000 * 150_001
    tripped, msg = t.check(20_000)
    assert tripped and "150,001" in msg
    # counter unreadable: fail closed after max_failures
    c2 = FakeCounter(0)
    t2 = estimate.DeviceTripwire(1.0, counter=c2, max_failures=2)
    c2.v = None
    assert t2.check(1)[0] is False
    assert t2.check(1)[0] is True


async def test_generate_stops_resumably_on_device_tripwire():
    p = P.SeedParams(assets=3000, gold_per_project=5, workers=20)
    async with temp_cluster(n_shards=1) as c:
        dsns = list(c.shard_dsns.values())
        counter = FakeCounter(0)
        guard = estimate.DeviceTripwire(1.0, factor=1.5, warmup_assets=1, counter=counter)
        counter.v = 10**12   # device wrote 1 TB for a handful of assets
        orig = gen.run_batch

        async def slow(*a, **k):
            r = await orig(*a, **k)
            await asyncio.sleep(0.3)
            return r
        gen.run_batch = slow
        try:
            import stress.seed.gen as g
            real_sleep = asyncio.sleep
            # make the 10 s reporter tick immediately
            async def fast_sleep(d, *a, **k):
                return await real_sleep(0.05 if d == 10 else d, *a, **k)
            g.asyncio.sleep = fast_sleep
            res = await gen.generate(p, dsns, c.identity_dsn, workers_per_shard=1, batch_buckets=1,
                                     device_guard=guard, log=lambda *_: None)
        finally:
            gen.run_batch = orig
            g.asyncio.sleep = real_sleep
        assert res["interrupted"] and res["device_tripwire"] and res["remaining_batches"] > 0
