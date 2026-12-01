"""Fixtures for the ladder tests: a 4-shard temp cluster, a tiny fake router over Pools, and SQL
helpers that seed / move shard rows directly (the real router/task engine are built elsewhere)."""
from __future__ import annotations

import asyncio
import os
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest
import pytest_asyncio
import redis.asyncio as aioredis

from corpus.common.db import Pools, maintenance
from corpus.common.errors import WrongShard
from corpus.common.projects import create_project
from corpus.common.testing import temp_cluster
from corpus.contracts.interfaces import CreateWorker, EventEnvelope, ProjectConfig, WorkerStatus
from corpus.identity import PgLadder


class FakeRouter:
    """Resolves bucket → shard from bucket_shard_map on EVERY call (no caching)."""

    def __init__(self, pools: Pools):
        self.pools = pools

    async def shard_for_bucket(self, bucket: int) -> str:
        return await self.pools.identity.fetchval(
            "SELECT shard_id FROM bucket_shard_map WHERE bucket=$1", bucket)

    async def claim_order(self) -> list[str]:
        return self.pools.shard_ids()

    async def refresh(self, force: bool = False) -> int:
        return await self.pools.identity.fetchval("SELECT version FROM routing_version")

    def record_latency(self, shard_id, seconds, ok) -> None:
        pass

    async def with_bucket(self, bucket, fn):
        for attempt in range(6):
            sid = await self.shard_for_bucket(bucket)
            pool = await self.pools.shard(sid)
            try:
                return await fn(pool, sid)
            except WrongShard:
                if attempt == 5:
                    raise
                await asyncio.sleep(0.02)


@dataclass
class Env:
    cluster: object
    pools: Pools
    redis: object
    router: FakeRouter
    ladder: PgLadder
    project: UUID
    published: list = field(default_factory=list)

    def new_ladder(self, pools: Pools | None = None, **kw) -> PgLadder:
        pools = pools or self.pools
        return PgLadder(pools, FakeRouter(pools), self.redis, self.cluster.settings(),
                        publisher=self._publish, saga_delay_s=kw.pop("saga_delay_s", 0), **kw)

    async def _publish(self, ev: EventEnvelope) -> None:
        self.published.append(ev)

    async def worker(self, status=WorkerStatus.STANDARD) -> UUID:
        wid = uuid.uuid4()
        await self.ladder.create_worker(CreateWorker(worker_id=wid, display_name="w", status=status))
        return wid

    async def shard_of(self, bucket: int) -> str:
        return await self.router.shard_for_bucket(bucket)

    async def seed_labels(self, worker: UUID, buckets: list[int], state: str = "approved",
                          start: datetime | None = None, kind: str = "label") -> list[tuple[UUID, int]]:
        """One asset + label task + label_versions row per bucket entry. created_at increasing."""
        start = start or datetime(2026, 1, 1, tzinfo=timezone.utc)
        out = []
        by_shard: dict[str, list] = {}
        for i, b in enumerate(buckets):
            by_shard.setdefault(await self.shard_of(b), []).append((i, b))
        for sid, items in by_shard.items():
            pool = await self.pools.shard(sid)
            async with pool.acquire() as c, c.transaction():
                for i, b in items:
                    aid, tid, lid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
                    sha = f"{b:03x}" + secrets.token_hex(31) + "0"
                    ts = start + timedelta(seconds=i)
                    await c.execute(
                        "INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type,"
                        " bytes) VALUES ($1,$2,$3,$4,$5,'image',10)", aid, sha, b, self.project, sha)
                    await c.execute(
                        "INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, priority,"
                        " assigned_worker) VALUES ($1,$2,$3,$4,$6,$5,1,$7)", tid, b, aid, self.project,
                        state, kind, worker if kind == "gold" else None)
                    await c.execute(
                        "INSERT INTO label_versions (label_id, task_id, bucket, asset_id, project_id,"
                        " worker_id, lease_version, schema_id, schema_version, payload,"
                        " idempotency_key, created_at) VALUES ($1,$2,$3,$4,$5,$6,1,'freeform',1,$7,$8,$9)",
                        lid, tid, b, aid, self.project, worker, {"v": i}, f"k{lid}", ts)
                    out.append((tid, b))
        return out

    async def tasks_of(self, where: str = "TRUE", *args) -> list:
        rows = []
        for sid in self.pools.shard_ids():
            pool = await self.pools.shard(sid)
            rows += [dict(r, shard=sid) for r in await pool.fetch(
                f"SELECT * FROM tasks WHERE {where}", *args)]
        return rows

    async def set_task_state(self, task_id: UUID, bucket: int, *states: str) -> None:
        pool = await self.pools.shard(await self.shard_of(bucket))
        async with pool.acquire() as c, c.transaction():
            for st in states:
                await c.execute("UPDATE tasks SET state=$2 WHERE task_id=$1", task_id, st)

    async def decide_recheck(self, rc: dict, approve: bool, admin_confirms: bool = True) -> list:
        """Act as review service (+admin) for one recheck task. Returns the events to feed."""
        pool = await self.pools.shard(await self.shard_of(rc["bucket"]))
        reviewer = uuid.uuid4()
        async with pool.acquire() as c, c.transaction():
            await c.execute(
                "UPDATE tasks SET state='leased', lease_version=lease_version+1, leased_by=$2,"
                " lease_expires_at=now()+interval '1 minute' WHERE task_id=$1", rc["task_id"], reviewer)
            await c.execute("UPDATE tasks SET state='submitted', leased_by=NULL, lease_expires_at=NULL"
                            " WHERE task_id=$1", rc["task_id"])
            await c.execute("UPDATE tasks SET state='approved' WHERE task_id=$1", rc["task_id"])
            await c.execute("UPDATE tasks SET state=$2 WHERE task_id=$1", rc["parent_task_id"],
                            "approved" if approve else "disputed")
            if not approve and admin_confirms:
                await c.execute("UPDATE tasks SET state='rejected' WHERE task_id=$1",
                                rc["parent_task_id"])
        labeler = rc["excluded_workers"][0]
        evs = [ev("ReviewRecorded", rc["bucket"], review_id=uuid.uuid4(),
                  review_task_id=rc["task_id"], reviewed_task_id=rc["parent_task_id"],
                  label_id=uuid.uuid4(), reviewer_id=reviewer, labeler_id=labeler,
                  decision="approve" if approve else "reject", is_recheck=True)]
        if not approve and admin_confirms:
            evs.append(ev("DisputeResolved", rc["bucket"], dispute_id=uuid.uuid4(), dispute_ref="x",
                          task_id=rc["parent_task_id"], kind="recheck_failed", resolution="reject",
                          resolved_by=uuid.uuid4(), labeler_id=labeler, label_id=None))
        return evs

    async def move_bucket(self, bucket: int, target: str) -> None:
        """Simulated rebalancer move: copy rows, switch map + routing_version, delete on source."""
        source = await self.shard_of(bucket)
        sp, tp = await self.pools.shard(source), await self.pools.shard(target)
        tables = ["assets", "tasks", "label_versions"]
        async with sp.acquire() as s, tp.acquire() as t:
            async with t.transaction():
                await t.execute("INSERT INTO owned_buckets VALUES ($1,'incoming',2)", bucket)
            async with s.transaction():
                await s.execute("UPDATE owned_buckets SET state='fenced' WHERE bucket=$1", bucket)
            async with maintenance(t):
                for tb in tables:
                    cols = [r["attname"] for r in await s.fetch(
                        "SELECT attname FROM pg_attribute WHERE attrelid=$1::regclass AND attnum>0 "
                        "AND NOT attisdropped AND attgenerated=''", tb)]
                    rows = await s.fetch(f"SELECT {','.join(cols)} FROM {tb} WHERE bucket=$1 "
                                         f"ORDER BY created_at", bucket)
                    if tb == "tasks":  # parents first
                        rows.sort(key=lambda r: r["parent_task_id"] is not None)
                    ph = ",".join(f"${i+1}" for i in range(len(cols)))
                    await t.executemany(f"INSERT INTO {tb} ({','.join(cols)}) VALUES ({ph})",
                                        [tuple(r) for r in rows])
            async with self.pools.identity.acquire() as i, i.transaction():
                await i.execute("UPDATE bucket_shard_map SET shard_id=$2, epoch=epoch+1 WHERE bucket=$1",
                                bucket, target)
                await i.execute("UPDATE routing_version SET version=version+1 WHERE id=1")
            async with t.transaction():
                await t.execute("UPDATE owned_buckets SET state='active' WHERE bucket=$1", bucket)
            async with maintenance(s):
                for tb in ["outbox", "label_versions", "tasks", "assets"]:
                    if tb == "tasks":
                        await s.execute("DELETE FROM tasks WHERE bucket=$1 AND parent_task_id IS NOT NULL",
                                        bucket)
                    await s.execute(f"DELETE FROM {tb} WHERE bucket=$1", bucket)
                await s.execute("DELETE FROM owned_buckets WHERE bucket=$1", bucket)


def ev(event_type: str, bucket: int = 0, **payload) -> EventEnvelope:
    agg = payload.get("task_id") or payload.get("worker_id") or uuid.uuid4()
    return EventEnvelope(event_id=uuid.uuid4(), event_type=event_type,
                         occurred_at=datetime.now(timezone.utc), shard_id="shard-x", bucket=bucket,
                         aggregate_id=agg,
                         payload={k: (str(v) if isinstance(v, UUID) else v) for k, v in payload.items()})


@pytest_asyncio.fixture(loop_scope="session")
async def env():
    async with temp_cluster(n_shards=4) as cluster:
        cfg = cluster.settings()
        pools = await Pools(cluster.identity_dsn, cfg).start()
        r = aioredis.from_url(os.environ.get("CORPUS_REDIS_URL", cfg.redis_url),
                              decode_responses=False)
        project = uuid.uuid4()
        await create_project(pools.identity, ProjectConfig(
            project_id=project, name="p", schema_id="freeform", schema_version=1,
            comparer="freeform_exact"))
        e = Env(cluster=cluster, pools=pools, redis=r, router=None, ladder=None, project=project)
        e.router = FakeRouter(pools)
        e.ladder = e.new_ladder()
        try:
            yield e
        finally:
            keys = [k async for k in r.scan_iter(match=f"{cluster.redis_prefix}*")]
            if keys:
                await r.delete(*keys)
            await r.aclose()
            await pools.close()
