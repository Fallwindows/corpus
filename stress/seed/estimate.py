"""Disk estimate from a real sample + SSD budget guard (ssd-budget.md).

`sample()` creates a throw-away database on the first shard's server, runs the SAME generation SQL
for a handful of buckets (about `sample_assets` assets / 3x that many tasks), measures relation
sizes and WAL bytes, and drops the database. Extrapolation is linear in assets.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg

from corpus.common.migrate import apply_shard
from stress.seed import gen, profiles as P

GB = 1e9
REPO = Path(__file__).resolve().parents[2]
RESULTS = REPO / "stress" / "results"
BUDGET_TARGET_GB = 300.0
# Measured (FINDING-307): 1,863.7 GB of device writes for 16.95M assets under Docker Desktop = ~110 KB/asset,
# ~8x the old WAL+data estimate. A small sample fits in shared_buffers and cannot see this, so the
# projection never goes below this floor unless the user lowers it explicitly.
MEASURED_DEVICE_B_PER_ASSET = 110_000
EXIT_TRIPWIRE = 3   # same as diskguard.EXIT_PAUSED: resumable stop


def _with_db(dsn: str, db: str) -> str:
    u = urlsplit(dsn)
    return urlunsplit((u.scheme, u.netloc, "/" + db, u.query, u.fragment))


@dataclass
class Sample:
    assets: int
    tasks: int
    seconds: float
    data_bytes: int          # heap + indexes + toast of the seed tables
    wal_bytes: int
    per_table: dict
    heap_bytes: int = 0
    rebuild_seconds: float = 0.0
    device_bytes: int | None = None   # device-wide "Bytes (Write)" delta over the sample (None: unreadable)
    device_floor_per_asset: float = 0.0

    @property
    def device_measured_per_asset(self) -> float | None:
        return None if self.device_bytes is None else self.device_bytes / max(self.assets, 1)

    @property
    def device_per_asset(self) -> float:
        """Device bytes/asset used for projection and tripwire: max(sample, known-measured floor)."""
        m = self.device_measured_per_asset
        return max(m or 0.0, self.device_floor_per_asset)

    @property
    def bytes_per_asset(self) -> float:
        return self.data_bytes / self.assets

    @property
    def wal_ratio(self) -> float:
        return self.wal_bytes / max(self.data_bytes, 1)

    @property
    def assets_per_s(self) -> float:
        return self.assets / max(self.seconds, 1e-9)


async def sample(server_dsn: str, p: P.SeedParams, sample_assets: int = 34000,
                 batch_buckets: int = 1, concurrency: int = 4,
                 device_counter=None, device_floor_per_asset: float = MEASURED_DEVICE_B_PER_ASSET) -> Sample:
    import asyncio
    per_bucket = max(1, p.assets // 4096)
    nb = max(1, min(4096, round(sample_assets / per_bucket)))
    db = f"cpx_seedsample_{uuid.uuid4().hex[:8]}"
    admin = await asyncpg.connect(server_dsn)
    try:
        await admin.execute(f'CREATE DATABASE "{db}"')
    finally:
        await admin.close()
    dsn = _with_db(server_dsn, db)
    try:
        await apply_shard(dsn)
        # sampling uses the real total so per-bucket counts match the full run
        sp = p
        stmts = P.batch_sql(sp)
        wl, pl = gen.worker_uuids(sp), gen.project_uuids(sp)
        c0 = await asyncpg.connect(dsn)
        await c0.execute(gen.PROGRESS_DDL)
        await gen.drop_deferred_indexes(dsn)
        wal0 = await c0.fetchval("SELECT wal_bytes FROM pg_stat_wal")
        counter = device_counter or ssd_bytes_written
        dev0 = counter()
        t0 = time.monotonic()
        buckets = list(range(nb))
        chunks = [buckets[i::concurrency] for i in range(concurrency)]

        async def run(chs):
            c = await asyncpg.connect(dsn)
            try:
                tot = [0, 0]
                for i in range(0, len(chs), batch_buckets):
                    a, t = await gen.run_batch(c, sp, chs[i:i + batch_buckets], wl, pl, stmts)
                    tot[0] += a
                    tot[1] += t
                return tot
            finally:
                await c.close()
        res = await asyncio.gather(*[run(ch) for ch in chunks if ch])
        secs = time.monotonic() - t0
        n_a = sum(r[0] for r in res)
        n_t = sum(r[1] for r in res)
        rebuild_s = await gen.rebuild_indexes(dsn)
        await c0.execute("CHECKPOINT")
        wal1 = await c0.fetchval("SELECT wal_bytes FROM pg_stat_wal")
        dev1 = counter()
        dev = None if dev0 is None or dev1 is None else max(0, dev1 - dev0)
        per_table = {}
        total = heap = 0
        for t in gen.DATA_TABLES:
            heap += await c0.fetchval(f"SELECT pg_relation_size('{t}')")
            sz = await c0.fetchval(f"SELECT pg_total_relation_size('{t}')")
            per_table[t] = {"bytes": sz, "rows": await c0.fetchval(f"SELECT count(*) FROM {t}")}
            total += sz
        await c0.close()
        return Sample(assets=n_a, tasks=n_t, seconds=secs, data_bytes=total,
                      wal_bytes=int(wal1 - wal0), per_table=per_table,
                      heap_bytes=int(heap), rebuild_seconds=rebuild_s, device_bytes=dev,
                      device_floor_per_asset=device_floor_per_asset)
    finally:
        admin = await asyncpg.connect(server_dsn)
        try:
            await admin.execute(f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
        finally:
            await admin.close()


def ssd_bytes_written() -> int | None:
    """Device "Bytes (Write)" counter: the SAME reader diskguard uses (ssd-budget.md). None if unreadable."""
    from stress import diskguard
    try:
        return diskguard.read_bytes_written()
    except Exception:
        return None


class DeviceTripwire:
    """Abort when observed device-bytes/asset exceeds `est_per_asset * factor` after a warm-up.

    `counter` is injectable (tests). The counter is device-wide, so concurrent writers inflate it; that
    errs on the safe side. An unreadable counter fails closed after `max_failures` consecutive misses.
    """

    def __init__(self, est_per_asset: float, factor: float = 1.5, warmup_assets: int = 20000,
                 counter=None, max_failures: int = 3):
        self.est, self.factor, self.warmup = est_per_asset, factor, warmup_assets
        self.counter = counter or ssd_bytes_written
        self.max_failures = max_failures
        self.fails = 0
        self.base = self.counter()
        self.limit = est_per_asset * factor
        self.last_per_asset: float | None = None

    def check(self, assets_done: int) -> tuple[bool, str]:
        """-> (tripped, message). Call periodically with assets seeded so far in THIS run."""
        now = self.counter()
        if now is None or self.base is None:
            self.fails += 1
            if self.fails >= self.max_failures:
                return True, f"device byte counter unreadable x{self.fails}"
            return False, "device counter unreadable"
        self.fails = 0
        if assets_done < self.warmup:
            return False, f"device warm-up ({assets_done:,}/{self.warmup:,} assets)"
        per = max(0, now - self.base) / assets_done
        self.last_per_asset = per
        msg = f"device {per:,.0f} B/asset (est {self.est:,.0f}, abort above {self.limit:,.0f})"
        return per > self.limit, msg


def budget_used_bytes() -> int | None:
    """Bytes written since the budget baseline (stress/results/disk_baseline.json)."""
    try:
        base = json.loads((RESULTS / "disk_baseline.json").read_text())["ssd_bytes_written"]
    except Exception:
        return None
    now = ssd_bytes_written()
    return None if now is None else max(0, now - base)


def free_bytes() -> int:
    import shutil
    return shutil.disk_usage("/").free


@dataclass
class Plan:
    assets: int
    tasks_est: int
    data_gb: float
    wal_gb: float
    vacuum_gb: float
    snapshot_gb: float
    generate_writes_gb: float
    total_writes_gb: float
    used_gb: float | None
    budget_gb: float
    free_gb: float
    est_seconds: float
    ok: bool
    reasons: list
    device_per_asset: float = 0.0
    device_measured_per_asset: float | None = None
    device_generate_gb: float = 0.0

    def text(self) -> str:
        return (f"assets={self.assets:,} tasks~{self.tasks_est:,}\n"
                f"  on-disk data (heap+indexes): {self.data_gb:,.1f} GB\n"
                f"  + WAL written:               {self.wal_gb:,.1f} GB\n"
                f"  + VACUUM hint-bit rewrite:   {self.vacuum_gb:,.1f} GB\n"
                f"  = generate SSD writes:       {self.generate_writes_gb:,.1f} GB\n"
                f"  device bytes/asset:          {self.device_per_asset:,.0f} B (sample "
                f"{'unreadable' if self.device_measured_per_asset is None else f'{self.device_measured_per_asset:,.0f} B'}"
                f", floor-applied) -> device projection {self.device_generate_gb:,.1f} GB\n"
                f"  + one-time snapshot copy:    {self.snapshot_gb:,.1f} GB\n"
                f"  = total SSD writes:          {self.total_writes_gb:,.1f} GB\n"
                f"  budget used so far:          {'unknown' if self.used_gb is None else f'{self.used_gb:,.1f} GB'}"
                f" (limit {self.budget_gb:,.0f} GB)\n"
                f"  free disk:                   {self.free_gb:,.0f} GB (floor 100 GB)\n"
                f"  projected generation time:   {self.est_seconds / 3600:,.1f} h\n"
                f"  verdict: {'OK' if self.ok else 'REFUSE - ' + '; '.join(self.reasons)}")


def plan(s: Sample, p: P.SeedParams, *, vacuum: bool = True, budget_gb: float = BUDGET_TARGET_GB,
         used_bytes: int | None = ..., free: int | None = None, rate_scale: float = 1.0) -> Plan:
    scale = p.assets / s.assets
    data = s.data_bytes * scale
    wal = s.wal_bytes * scale
    vac = s.heap_bytes * scale if vacuum else 0.0   # VACUUM re-dirties every heap page once (hint bits/VM)
    gen_w = data + wal + vac
    dev_gen = s.device_per_asset * p.assets
    gen_w = max(gen_w, dev_gen)   # device bytes include everything below Postgres; never project less
    snap = data
    used = budget_used_bytes() if used_bytes is ... else used_bytes
    fr = free_bytes() if free is None else free
    reasons = []
    total = gen_w + snap
    if used is None:
        reasons.append("cannot read the SSD write counter / baseline (ioreg or disk_baseline.json)")
    elif (total + used) / GB > budget_gb:
        reasons.append(f"estimate {total / GB:,.0f} GB + used {used / GB:,.0f} GB > {budget_gb:,.0f} GB budget")
    if (fr - data * 1.15) / GB < 100:
        reasons.append(f"free space {fr / GB:,.0f} GB - {data * 1.15 / GB:,.0f} GB would drop below the 100 GB floor")
    return Plan(assets=p.assets, tasks_est=int(s.tasks * scale), data_gb=data / GB, wal_gb=wal / GB,
                vacuum_gb=vac / GB, snapshot_gb=snap / GB, generate_writes_gb=gen_w / GB,
                total_writes_gb=total / GB, used_gb=None if used is None else used / GB, budget_gb=budget_gb,
                device_per_asset=s.device_per_asset, device_measured_per_asset=s.device_measured_per_asset,
                device_generate_gb=dev_gen / GB, free_gb=fr / GB, est_seconds=s.seconds * scale / rate_scale + s.rebuild_seconds * scale,
                ok=not reasons, reasons=reasons)
