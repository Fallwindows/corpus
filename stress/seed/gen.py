"""Seed generation: server-side INSERT ... SELECT per bucket batch, parallel per shard, resumable.

One transaction = one batch of buckets: rows for all tables + a row in `cpx_seed_progress`, so a
crash/SIGTERM never leaves a half-seeded bucket and `generate` can simply be re-run.

Triggers are NEVER disabled: the mod_seq trigger fires per inserted row (measured cost is small
next to JSON building / index maintenance), so mod_seq is set exactly as in production.
"""
from __future__ import annotations

import asyncio
import json
import re
import signal
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import asyncpg

from corpus.common.ids import bucket_of
from stress.seed import profiles as P

PROGRESS_DDL = """
CREATE TABLE IF NOT EXISTS cpx_seed_progress (
  bucket int PRIMARY KEY, assets bigint NOT NULL, tasks bigint NOT NULL,
  done_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS cpx_seed_meta (k text PRIMARY KEY, v text NOT NULL);
"""

# tables that carry seeded data, in FK order
# (task_skips: no seed profile skips tasks; label_corrections: no seed profile writes fixes yet, so it stays empty; listed so finalize/verify
#  cover it once one does.)
DATA_TABLES = ["assets", "tasks", "leases", "label_versions", "reviews", "label_corrections",
               "task_skips", "consensus_pairs", "disputes", "work_ledger", "export_exclusions"]


_IDX_RE = re.compile(r"CREATE INDEX IF NOT EXISTS (\w+)\s+ON\s+(\w+)[^;]*;", re.S)


def schema_indexes() -> list[tuple[str, str, str]]:
    """(name, table, ddl) of every NON-unique CREATE INDEX in the shard schema (contract text)."""
    from corpus.common.migrate import schema_parts
    return [(m.group(1), m.group(2), m.group(0)) for m in _IDX_RE.finditer(schema_parts()[0])]


async def drop_deferred_indexes(dsn: str) -> int:
    c = await asyncpg.connect(dsn)
    try:
        await c.execute(PROGRESS_DDL)
        n = 0
        for name, _t, _ddl in schema_indexes():
            await c.execute(f"DROP INDEX IF EXISTS {name}")
            n += 1
        await c.execute("INSERT INTO cpx_seed_meta VALUES ('indexes','dropped') "
                        "ON CONFLICT (k) DO UPDATE SET v = 'dropped'")
        return n
    finally:
        await c.close()


async def rebuild_indexes(dsn: str, parallel: int = 4) -> float:
    """Recreate the dropped indexes from the contract DDL (WAL-cheap: one sorted build each)."""
    t0 = time.monotonic()
    by_table: dict[str, list[str]] = {}
    for _n, t, ddl in schema_indexes():
        by_table.setdefault(t, []).append(ddl)
    sem = asyncio.Semaphore(parallel)

    async def one(ddls: list[str]):
        async with sem:
            c = await asyncpg.connect(dsn, timeout=60)
            try:
                await c.execute("SET maintenance_work_mem = '512MB'")
                for d in ddls:
                    await c.execute(d)
            finally:
                await c.close()
    await asyncio.gather(*[one(d) for d in by_table.values()])
    c = await asyncpg.connect(dsn)
    try:
        await c.execute("INSERT INTO cpx_seed_meta VALUES ('indexes','built') "
                        "ON CONFLICT (k) DO UPDATE SET v = 'built'")
    finally:
        await c.close()
    return time.monotonic() - t0


async def set_wal_boost(dsns: list[str], gb: int | None) -> None:
    """Seeding-only: huge checkpoint window => full-page images are written once per page, not once
    per checkpoint (measured: WAL 9.6x data -> 1.9x). gb=None resets to the configured values."""
    for dsn in dsns:
        c = await asyncpg.connect(dsn)
        try:
            if gb:
                await c.execute(f"ALTER SYSTEM SET max_wal_size = '{int(gb)}GB'")
                await c.execute("ALTER SYSTEM SET checkpoint_timeout = '1h'")
            else:
                await c.execute("ALTER SYSTEM RESET max_wal_size")
                await c.execute("ALTER SYSTEM RESET checkpoint_timeout")
            await c.execute("SELECT pg_reload_conf()")
        finally:
            await c.close()


def worker_uuids(p: P.SeedParams) -> list[uuid.UUID]:
    import hashlib
    return [uuid.UUID(hashlib.md5(f"cpx-worker-{i}".encode()).hexdigest()) for i in range(p.workers)]


def project_uuids(p: P.SeedParams) -> list[uuid.UUID]:
    import hashlib
    return [uuid.UUID(hashlib.md5(f"cpx-project-{k}".encode()).hexdigest()) for k in range(p.projects)]


@dataclass
class Stats:
    started: float = field(default_factory=time.monotonic)
    assets: int = 0
    tasks: int = 0
    batches: int = 0
    device_tripped: bool = False

    def rate(self) -> tuple[float, float]:
        dt = max(time.monotonic() - self.started, 1e-9)
        return self.assets / dt, self.tasks / dt


async def seed_identity(identity_dsn: str, p: P.SeedParams) -> None:
    """Deterministic projects + workers in the identity DB (ON CONFLICT DO NOTHING)."""
    c = await asyncpg.connect(identity_dsn)
    try:
        async with c.transaction():
            await c.execute(
                f"""INSERT INTO projects (project_id, name, schema_id, schema_version, comparer, comparer_params)
SELECT {P.project_uuid_sql('k')}, 'seed-project-'||k, 'bbox', 1, 'bbox_iou', '{{"iou_min":0.9}}'::jsonb
FROM generate_series(0, {p.projects - 1}) k ON CONFLICT (project_id) DO NOTHING""")
            nl = p.n_label_workers
            await c.execute(
                f"""INSERT INTO workers (worker_id, display_name, country, status, flagged)
SELECT {P.worker_uuid_sql('i')}, 'seed-worker-'||i,
  (ARRAY['US','MX','CO','OTHER'])[1 + i % 4],
  CASE WHEN i >= {nl} THEN 'reviewer' WHEN i % 33 = 0 THEN 'flagged' ELSE 'standard' END,
  (i < {nl} AND i % 33 = 0)
FROM generate_series(0, {p.workers - 1}) i ON CONFLICT (worker_id) DO NOTHING""")
    finally:
        await c.close()


async def shard_owned(dsn: str) -> list[int]:
    c = await asyncpg.connect(dsn)
    try:
        return [r[0] for r in await c.fetch(
            "SELECT bucket FROM owned_buckets WHERE state='active' ORDER BY bucket")]
    finally:
        await c.close()


async def index_state(dsn: str) -> str | None:
    c = await asyncpg.connect(dsn)
    try:
        await c.execute(PROGRESS_DDL)
        return await c.fetchval("SELECT v FROM cpx_seed_meta WHERE k='indexes'")
    finally:
        await c.close()


async def done_assets(dsns: list[str]) -> int:
    """Assets already seeded (from the bucket checkpoints); 0 for virgin shards."""
    tot = 0
    for d in dsns:
        c = await asyncpg.connect(d)
        try:
            if await c.fetchval("SELECT to_regclass('cpx_seed_progress') IS NOT NULL"):
                tot += int(await c.fetchval("SELECT coalesce(sum(assets),0) FROM cpx_seed_progress"))
        finally:
            await c.close()
    return tot


async def ensure_meta(dsn: str, p: P.SeedParams) -> set[int]:
    """Create progress tables, verify/record params fingerprint, return buckets already done."""
    c = await asyncpg.connect(dsn)
    try:
        await c.execute(PROGRESS_DDL)
        fp = p.fingerprint()
        old = await c.fetchval("SELECT v FROM cpx_seed_meta WHERE k='fingerprint'")
        if old is None:
            await c.execute("INSERT INTO cpx_seed_meta VALUES ('fingerprint',$1) ON CONFLICT DO NOTHING", fp)
        elif old != fp:
            raise SystemExit(f"shard already seeded with different params:\n  have {old}\n  want {fp}")
        return {r[0] for r in await c.fetch("SELECT bucket FROM cpx_seed_progress")}
    finally:
        await c.close()


async def run_batch(conn: asyncpg.Connection, p: P.SeedParams, buckets: list[int],
                    workers: list[uuid.UUID], projects: list[uuid.UUID], stmts: list[str]) -> tuple[int, int]:
    async with conn.transaction():
        # Seeding durability is irrelevant (the batch and its checkpoint commit atomically).
        await conn.execute("SET LOCAL synchronous_commit = off; SET LOCAL jit = off; "
                           "SET LOCAL work_mem = '128MB'")
        await conn.execute(stmts[0], buckets, p.assets, workers, projects)
        for st in stmts[1:]:
            await conn.execute(st)
        n_a, n_t = await conn.fetchrow("SELECT sum(assets), sum(tasks) FROM cpx_seed_progress "
                                       "WHERE bucket = ANY($1::int[])", buckets)
    return int(n_a), int(n_t)


class Stop(Exception):
    pass


async def generate(p: P.SeedParams, shard_dsns: list[str], identity_dsn: str, *,
                   workers_per_shard: int = 4, batch_buckets: int = 4, vacuum: bool = True,
                   max_buckets: int | None = None, log: Callable[[str], None] = print,
                   defer_indexes: bool = True, wal_boost_gb: int | None = None,
                   wal_guard_per_asset: float | None = None, device_guard=None,
                   stop: asyncio.Event | None = None, only_buckets: list[int] | None = None) -> dict:
    stop = stop or asyncio.Event()
    stmts = P.batch_sql(p)
    await seed_identity(identity_dsn, p)
    owned = [await shard_owned(d) for d in shard_dsns]
    flat = [b for o in owned for b in o]
    if only_buckets is None:
        if sorted(flat) != list(range(4096)):
            raise SystemExit(f"shards own {len(set(flat))} distinct buckets ({len(flat)} total); expected every "
                             f"bucket 0..4095 exactly once. Initialise routing first "
                             f"(python -m corpus.common.migrate init-routing ...).")
    wl, pl = worker_uuids(p), project_uuids(p)
    stats = Stats()
    queues: list[asyncio.Queue] = []
    todo_total = 0
    for dsn, ob in zip(shard_dsns, owned):
        done = await ensure_meta(dsn, p)
        todo = [b for b in ob if b not in done and (only_buckets is None or b in only_buckets)]
        if max_buckets is not None:
            todo = todo[:max_buckets]
        q: asyncio.Queue = asyncio.Queue()
        for i in range(0, len(todo), batch_buckets):
            q.put_nowait(todo[i:i + batch_buckets])
        queues.append(q)
        todo_total += len(todo)
        log(f"  {dsn.rsplit('/', 1)[-1]}: owns {len(ob)} buckets, {len(done)} done, {len(todo)} to do")

    built = all([await index_state(d) == "built" for d in shard_dsns])
    if todo_total == 0 and (built or not defer_indexes):
        log("  nothing to do (all buckets seeded, indexes built): no index rebuild / VACUUM")
        return {"assets": 0, "tasks": 0, "seconds": 0.0, "batches": 0, "remaining_batches": 0,
                "interrupted": False, "noop": True}

    async def wal_total() -> int:
        tot = 0
        for d in shard_dsns:
            c = await asyncpg.connect(d)
            try:
                tot += int(await c.fetchval("SELECT wal_bytes FROM pg_stat_wal"))
            finally:
                await c.close()
        return tot
    wal0 = await wal_total() if wal_guard_per_asset else 0

    async def worker(dsn: str, q: asyncio.Queue):
        conn = await asyncpg.connect(dsn)
        try:
            while not stop.is_set():
                try:
                    bs = q.get_nowait()
                except asyncio.QueueEmpty:
                    return
                a, t = await run_batch(conn, p, bs, wl, pl, stmts)
                stats.assets += a
                stats.tasks += t
                stats.batches += 1
        finally:
            await conn.close()

    async def reporter():
        while True:
            await asyncio.sleep(10)
            ra, rt = stats.rate()
            msg = (f"  progress: {stats.assets:,} assets / {stats.tasks:,} tasks in "
                   f"{time.monotonic() - stats.started:.0f}s ({ra:,.0f} assets/s, {rt:,.0f} tasks/s)")
            if wal_guard_per_asset and stats.assets >= 20000:
                per = (await wal_total() - wal0) / stats.assets
                msg += f"; WAL {per:,.0f} B/asset (guard {wal_guard_per_asset:,.0f})"
                if per > wal_guard_per_asset:
                    log(msg)
                    log("  WAL TRIPWIRE: WAL/asset exceeds the estimate guard; stopping (resumable) so the "
                        "SSD budget is not blown. Re-estimate before continuing.")
                    stop.set()
                    continue
            if device_guard is not None:
                tripped, dmsg = device_guard.check(stats.assets)
                msg += "; " + dmsg
                if tripped:
                    log(msg)
                    log("  DEVICE TRIPWIRE: device-bytes/asset exceeds the estimate x factor (or counter "
                        f"unreadable); stopping (resumable): {dmsg}")
                    stats.device_tripped = True
                    stop.set()
                    continue
            log(msg)

    rep = asyncio.create_task(reporter())
    result: dict = {}
    try:
        if wal_boost_gb:
            await set_wal_boost(shard_dsns, wal_boost_gb)
            log(f"  WAL boost: max_wal_size={wal_boost_gb}GB checkpoint_timeout=1h (reset at the end)")
        if defer_indexes and todo_total > 0:
            await asyncio.gather(*[drop_deferred_indexes(d) for d in shard_dsns])
            log("  secondary indexes dropped for the load (rebuilt from schema.sql at the end)")
        await asyncio.gather(*[worker(d, q) for d, q in zip(shard_dsns, queues) for _ in range(workers_per_shard)])
        remaining = sum(q.qsize() for q in queues)
        result = {"assets": stats.assets, "tasks": stats.tasks, "seconds": time.monotonic() - stats.started,
                  "batches": stats.batches, "remaining_batches": remaining, "interrupted": stop.is_set(),
                  "device_tripwire": getattr(stats, "device_tripped", False)}
        if remaining == 0 and not stop.is_set():
            result["tripwire_ok"] = True
            await finalize(shard_dsns, vacuum=vacuum, log=log, rebuild=defer_indexes)
    finally:
        rep.cancel()
        if wal_boost_gb:
            await set_wal_boost(shard_dsns, None)
            for d in shard_dsns:
                c = await asyncpg.connect(d)
                try:
                    await c.execute("CHECKPOINT")
                finally:
                    await c.close()
    return result


async def finalize(shard_dsns: list[str], vacuum: bool = True, log: Callable[[str], None] = print,
                   rebuild: bool = True) -> None:
    """Rebuild deferred indexes, then ANALYZE (and VACUUM so hint bits/visibility map are set once,
    not during the experiment)."""
    if rebuild:
        t0 = time.monotonic()
        await asyncio.gather(*[rebuild_indexes(d) for d in shard_dsns])
        log(f"  index rebuild: {time.monotonic() - t0:.0f}s")

    async def one(dsn: str):
        c = await asyncpg.connect(dsn, timeout=60)
        try:
            await c.execute("SET maintenance_work_mem = '512MB'")
            for t in DATA_TABLES:
                await c.execute(f"VACUUM (ANALYZE) {t}" if vacuum else f"ANALYZE {t}")
            await c.execute("CHECKPOINT")
        finally:
            await c.close()
    t0 = time.monotonic()
    await asyncio.gather(*[one(d) for d in shard_dsns])
    log(f"  finalize ({'VACUUM+' if vacuum else ''}ANALYZE+CHECKPOINT): {time.monotonic() - t0:.0f}s")


# ---------------------------------------------------------------- verification

async def verify(shard_dsns: list[str], identity_dsn: str, p: P.SeedParams, *,
                 sample_buckets: int | None = None) -> dict:
    """Checks placement, FK/state-machine/constraint validity and counts. Returns a report dict;
    report['ok'] is True iff every check passed. `sample_buckets` limits per-bucket content checks."""
    sample = None
    problems: list[str] = []
    rep: dict = {"shards": {}, "problems": problems}
    idc = await asyncpg.connect(identity_dsn)
    try:
        bmap = {r[0]: r[1] for r in await idc.fetch("SELECT bucket, shard_id FROM bucket_shard_map")}
        shard_rows = {r[0]: r[1] for r in await idc.fetch("SELECT shard_id, dsn FROM shards")}
        nproj = await idc.fetchval("SELECT count(*) FROM projects WHERE name LIKE 'seed-project-%'")
        nwork = await idc.fetchval("SELECT count(*) FROM workers WHERE display_name LIKE 'seed-worker-%'")
    finally:
        await idc.close()
    if nproj < p.projects:
        problems.append(f"identity has {nproj} seed projects, expected {p.projects}")
    if nwork < p.workers:
        problems.append(f"identity has {nwork} seed workers, expected {p.workers}")
    tot_assets = 0
    for i, dsn in enumerate(shard_dsns):
        sid = next((s for s, d in shard_rows.items() if d == dsn), f"shard-{i}")
        c = await asyncpg.connect(dsn)
        try:
            owned = {r[0] for r in await c.fetch("SELECT bucket FROM owned_buckets WHERE state='active'")}
            if sample_buckets is not None:
                import random
                sample = sorted(random.Random(7).sample(sorted(owned), min(sample_buckets, len(owned))))
            for b in owned:
                if bmap.get(b) != sid:
                    problems.append(f"{sid}: owns bucket {b} but bucket_shard_map says {bmap.get(b)}")
                    break
            q = (lambda sql: c.fetchval(sql))
            bf = (f" AND {{al}}.bucket = ANY(ARRAY{sample}::int[])" if sample is not None else "")
            checks = [
                ("a", "SELECT count(*) FROM assets a WHERE NOT EXISTS (SELECT 1 FROM owned_buckets o WHERE o.bucket = a.bucket AND o.state = 'active')", "assets in buckets not owned here"),
                ("a", "SELECT count(*) FROM assets a WHERE a.bucket <> ('x'||substr(a.sha256,1,3))::bit(12)::int", "assets whose bucket != bucket_of(sha256)"),
                ("t", "SELECT count(*) FROM tasks t JOIN assets a USING (asset_id) WHERE t.bucket <> a.bucket", "tasks.bucket != asset.bucket"),
                ("l", "SELECT count(*) FROM label_versions l JOIN tasks t USING (task_id) WHERE l.bucket <> t.bucket OR l.asset_id <> t.asset_id", "label bucket/asset mismatch"),
                ("c", "SELECT count(*) FROM tasks c JOIN tasks p ON p.task_id = c.parent_task_id WHERE c.bucket <> p.bucket OR c.asset_id <> p.asset_id", "child task bucket/asset mismatch"),
                ("a", "SELECT count(*) FROM assets a WHERE a.mod_seq = 0", "assets mod_seq unset"),
                ("t", "SELECT count(*) FROM tasks t WHERE t.mod_seq = 0", "tasks mod_seq unset"),
                ("l", "SELECT count(*) FROM label_versions l WHERE l.mod_seq = 0", "labels mod_seq unset"),
                ("w", "SELECT count(*) FROM work_ledger w WHERE w.mod_seq = 0", "ledger mod_seq unset"),
                ("t", "SELECT count(*) FROM tasks t WHERE t.state IN ('leased','submitted')", "non-quiescent task state"),
                ("t", "SELECT count(*) FROM tasks t WHERE t.state <> 'queued' AND NOT EXISTS (SELECT 1 FROM leases l WHERE l.task_id = t.task_id AND l.lease_version = t.lease_version)", "non-queued task without lease row"),
                ("t", "SELECT count(*) FROM tasks t WHERE t.state IN ('approved','disputed','rejected','in_review','in_consensus') AND t.kind IN ('label','double_label') AND NOT EXISTS (SELECT 1 FROM label_versions l WHERE l.task_id = t.task_id)", "submitted label task without label"),
                ("t", "SELECT count(*) FROM tasks t WHERE t.state = 'in_review' AND (SELECT count(*) FROM tasks c WHERE c.parent_task_id = t.task_id AND c.kind='review' AND c.state NOT IN ('approved','rejected','cancelled')) <> 1", "in_review without exactly one open review child"),
                ("t", "SELECT count(*) FROM tasks t WHERE t.state = 'in_consensus' AND (SELECT count(*) FROM tasks c WHERE c.parent_task_id = t.task_id AND c.kind='double_label') <> 1", "in_consensus without exactly one D child"),
                ("t", "SELECT count(*) FROM tasks t WHERE t.state = 'disputed' AND (SELECT count(*) FROM disputes d WHERE d.task_id = t.task_id AND d.state='open') <> 1", "disputed task without exactly one open dispute"),
                ("w", "SELECT count(*) FROM work_ledger w JOIN tasks t USING (task_id) WHERE t.state <> 'approved'", "ledger row for a non-approved task"),
                ("t", "SELECT count(*) FROM tasks t WHERE t.state = 'approved' AND t.kind IN ('label','double_label') AND NOT EXISTS (SELECT 1 FROM work_ledger w WHERE w.task_id = t.task_id AND w.entry_type='approved')", "approved work task without ledger row"),
                ("p", "SELECT count(*) FROM consensus_pairs p WHERE p.agreed = false AND (SELECT count(*) FROM disputes d WHERE d.task_id IN (p.first_task_id, p.second_task_id)) <> 2", "disagreement without two disputes"),
                ("r", "SELECT count(*) FROM reviews r WHERE r.decision='reject' AND NOT EXISTS (SELECT 1 FROM disputes d WHERE d.ref_id = r.review_id)", "rejected review without dispute"),
                ("c", "SELECT count(*) FROM tasks c JOIN label_versions l ON l.task_id = c.parent_task_id WHERE c.kind IN ('double_label','review') AND NOT (l.worker_id = ANY(c.excluded_workers))", "child excluded_workers missing the parent labeler"),
            ]
            for al, sql, what in checks:
                if sample is not None:
                    # add the bucket filter to the WHERE clause of the primary alias
                    sql = sql + bf.format(al=al) if " WHERE " in sql else sql
                n = await q(sql)
                if n:
                    problems.append(f"{sid}: {n} x {what}")
            nlab = await q("SELECT count(*) FROM tasks WHERE kind='label'")
            ndbl = await q("SELECT count(*) FROM tasks WHERE kind='double_label'")
            nrev = await q("SELECT count(*) FROM tasks WHERE kind='review'")
            ratio = {"label_tasks": nlab, "double_label_tasks": ndbl, "review_tasks": nrev,
                     "double_label_fraction": round(ndbl / max(nlab, 1), 4),
                     "review_fraction": round(nrev / max(nlab, 1), 4)}
            have = {r[0] for r in await c.fetch("SELECT indexname FROM pg_indexes WHERE schemaname='public'")}
            missing = [n for n, _t, _d in schema_indexes() if n not in have]
            if missing:
                problems.append(f"{sid}: missing indexes {missing[:5]}{'...' if len(missing) > 5 else ''}")
            counts = {t: await q(f"SELECT count(*) FROM {t}") for t in DATA_TABLES}
            states = {r[0]: r[1] for r in await c.fetch("SELECT kind||'/'||state, count(*) FROM tasks GROUP BY 1 ORDER BY 1")}
            done_buckets = await q("SELECT count(*) FROM cpx_seed_progress")
            if done_buckets != len(owned):
                problems.append(f"{sid}: {done_buckets} buckets seeded of {len(owned)} owned")
            tot_assets += counts["assets"]
            rep["shards"][sid] = {"owned_buckets": len(owned), "counts": counts, "task_kind_state": states, **ratio}
            # dispute/pair/label cross-checks that need DB-side CHECK/FK are enforced by the schema itself.
        finally:
            await c.close()
    rep["assets_total"] = tot_assets
    rep["assets_expected"] = p.assets - 0  # gold assets are included in assets
    if tot_assets != p.assets:
        problems.append(f"assets total {tot_assets} != expected {p.assets}")
    rep["ok"] = not problems
    return rep


# ---------------------------------------------------------------- CLI helpers

def install_signal_handlers(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for s in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(s, stop.set)


def write_manifest(path: Path, p: P.SeedParams, result: dict, rep: dict | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "fingerprint": p.fingerprint(), "assets": p.assets, "tasks_per_asset": p.tasks_per_asset,
        "projects": [str(u) for u in project_uuids(p)],
        "worker_id_scheme": "md5('cpx-worker-'||i)::uuid, i in [0,%d); labelers i<%d, reviewers i>=%d"
                            % (p.workers, p.n_label_workers, p.n_label_workers),
        "admin_id": str(uuid.UUID(__import__("hashlib").md5(b"cpx-admin").hexdigest())),
        "result": result, "verify": rep,
    }, indent=2, default=str))
