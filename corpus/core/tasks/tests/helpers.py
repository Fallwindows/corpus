"""Test helpers shared by routing and tasks tests: temp cluster env, fakes, seeding."""
from __future__ import annotations

import os
import random
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator
from uuid import UUID

import redis.asyncio as aioredis

from corpus.common.config import Settings
from corpus.common.db import Pools
from corpus.common.ids import N_BUCKETS
from corpus.common.projects import create_project
from corpus.common.testing import TempCluster, temp_cluster
from corpus.contracts.interfaces import CachedStatus, ProjectConfig, WorkerStatus
from corpus.core.routing import ShardRouter
from corpus.core.tasks import PgTaskEngine


class FakeStatusCache:
    """In-memory StatusCache. Unknown workers are `standard`."""

    def __init__(self) -> None:
        self.status: dict[UUID, WorkerStatus] = {}

    def set(self, worker_id: UUID, status: WorkerStatus) -> None:
        self.status[worker_id] = status

    async def get(self, worker_id: UUID) -> CachedStatus:
        return CachedStatus(status=self.status.get(worker_id, WorkerStatus.STANDARD),
                            status_version=1)

    async def invalidate(self, worker_id: UUID) -> None:
        pass


@dataclass
class Env:
    cluster: TempCluster
    cfg: Settings
    pools: Pools
    redis: Any
    router: ShardRouter
    engine: PgTaskEngine
    status: FakeStatusCache


@asynccontextmanager
async def make_env(n_shards: int = 4, start_poll: bool = True) -> AsyncIterator[Env]:
    async with temp_cluster(n_shards=n_shards) as c:
        cfg = c.settings()
        pools = await Pools(c.identity_dsn, cfg).start()
        r = aioredis.Redis.from_url(cfg.redis_url, decode_responses=False)
        router = ShardRouter(pools, r, cfg)
        if start_poll:
            await router.start()
        else:
            await router.refresh(force=True)
        status = FakeStatusCache()
        engine = PgTaskEngine(pools, router, status, cfg)
        try:
            yield Env(c, cfg, pools, r, router, engine, status)
        finally:
            await router.close()
            keys = [k async for k in r.scan_iter(match=f"{cfg.redis_prefix}*")]
            if keys:
                await r.delete(*keys)
            await r.aclose()
            await pools.close()


async def new_project(env: Env, **kw: Any) -> ProjectConfig:
    base = dict(project_id=uuid.uuid4(), name="t", schema_id="freeform", schema_version=1,
                double_label_rate=0.0, spot_check_rate=0.0, trial_size=100,
                comparer="freeform_exact", comparer_params={}, lease_seconds=600)
    base.update(kw)
    p = ProjectConfig(**base)
    await create_project(env.pools.identity, p)
    return p


def sha_in_bucket(bucket: int | None = None) -> str:
    b = random.randrange(N_BUCKETS) if bucket is None else bucket
    return f"{b:03x}" + os.urandom(32).hex()[:61]


async def seed(env: Env, project: ProjectConfig, n: int, *, gold_answer: dict | None = None,
               with_task: bool = True, bucket: int | None = None) -> list[tuple[UUID, int, UUID | None]]:
    """Insert n assets (+ one queued `label` task each) directly on their owning shards
    (stand-in for ingest). Returns [(asset_id, bucket, task_id|None)]."""
    by_shard: dict[str, list[tuple]] = {}
    out = []
    for _ in range(n):
        sha = sha_in_bucket(bucket)
        b = int(sha[:3], 16)
        aid, tid = uuid.uuid4(), (uuid.uuid4() if with_task else None)
        by_shard.setdefault(await env.router.shard_for_bucket(b), []).append((aid, sha, b, tid))
        out.append((aid, b, tid))
    for sid, rows in by_shard.items():
        pool = await env.pools.shard(sid)
        async with pool.acquire() as conn, conn.transaction():
            await conn.executemany(
                "INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, "
                "bytes, renditions, gold_answer) VALUES ($1,$2,$3,$4,$5,'image',100,$6,$7)",
                [(aid, sha, b, project.project_id, f"orig/{sha}", {"thumb": f"thumbs/{sha}.jpg"},
                  gold_answer) for aid, sha, b, _ in rows])
            await conn.executemany(
                "INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state) "
                "VALUES ($1,$2,$3,$4,'label','queued')",
                [(tid, b, aid, project.project_id) for aid, _, b, tid in rows if tid])
    return out


async def fetch_all(env: Env, sql: str, *args: Any) -> list:
    out = []
    for sid in env.pools.shard_ids():
        out.extend(await (await env.pools.shard(sid)).fetch(sql, *args))
    return out


async def copy_bucket(env: Env, bucket: int, src: str, dst: str) -> None:
    """Simulated bucket move (test stand-in for the rebalancer): fence on src, copy rows, switch
    identity map + routing_version, activate on dst."""
    sp, dp = await env.pools.shard(src), await env.pools.shard(dst)
    await sp.execute("UPDATE owned_buckets SET state='fenced' WHERE bucket=$1", bucket)
    await dp.execute("INSERT INTO owned_buckets (bucket, state, epoch) VALUES ($1,'incoming',2)",
                     bucket)
    for table in ("assets", "tasks", "leases", "label_versions", "outbox"):
        cols = [r["column_name"] for r in await sp.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_name=$1 "
            "AND is_generated='NEVER' AND column_name NOT IN ('seq','mod_seq') "
            "ORDER BY ordinal_position", table)]
        clist = ",".join(cols)
        rows = await sp.fetch(f"SELECT {clist} FROM {table} WHERE bucket=$1", bucket)
        if rows:
            ph = ",".join(f"${i + 1}" for i in range(len(cols)))
            await dp.executemany(f"INSERT INTO {table} ({clist}) VALUES ({ph})",
                                 [tuple(r) for r in rows])
    async with env.pools.identity.acquire() as c, c.transaction():
        await c.execute("UPDATE bucket_shard_map SET shard_id=$2, epoch=epoch+1 WHERE bucket=$1",
                        bucket, dst)
        await c.execute("UPDATE routing_version SET version=version+1 WHERE id=1")
    await dp.execute("UPDATE owned_buckets SET state='active' WHERE bucket=$1", bucket)


async def age_lease(env: Env, bucket: int, task_id: UUID, seconds_ago: float) -> None:
    """Simulated clock: the task's CURRENT lease ended `seconds_ago` ago (tasks.lease_expires_at while it
    is leased, and the append-only leases row, in maintenance mode like the harness does)."""
    from corpus.common.db import maintenance
    pool = await env.pools.shard(await env.router.shard_for_bucket(bucket))
    async with pool.acquire() as conn, maintenance(conn):
        v = await conn.fetchval("UPDATE tasks SET lease_expires_at = CASE WHEN state='leased' THEN "
                                "now() - make_interval(secs => $2) ELSE lease_expires_at END "
                                "WHERE task_id=$1 RETURNING lease_version", task_id, seconds_ago)
        await conn.execute("UPDATE leases SET expires_at = now() - make_interval(secs => $3) "
                           "WHERE task_id=$1 AND lease_version=$2", task_id, v, seconds_ago)
