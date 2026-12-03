"""Test doubles and SQL fixtures for the review/admin integration tests.

FakeRouter is a minimal stand-in for corpus.core.routing.ShardRouter (built in parallel): it resolves
buckets from identity.bucket_shard_map and retries on WrongShard. Fixtures insert rows directly so
these tests never depend on the task engine.
"""
from __future__ import annotations

import json
import secrets
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable, TypeVar
from uuid import UUID

import asyncpg

from corpus.common.config import WRONG_SHARD_MAX_RETRIES
from corpus.common.db import Pools
from corpus.common.errors import WrongShard
from corpus.common.ids import task_ref
from corpus.contracts.interfaces import CachedStatus, WorkerStatus

T = TypeVar("T")
EVENTS = json.loads((Path(__file__).resolve().parents[4] / "docs" / "contracts" / "events.json").read_text())


class FakeRouter:
    def __init__(self, pools: Pools):
        self.pools = pools
        self._map: dict[int, str] = {}
        self.calls = 0

    async def refresh(self, force: bool = False) -> int:
        assert self.pools.identity is not None
        rows = await self.pools.identity.fetch("SELECT bucket, shard_id FROM bucket_shard_map")
        self._map = {r["bucket"]: r["shard_id"] for r in rows}
        return await self.pools.identity.fetchval("SELECT version FROM routing_version WHERE id=1")

    async def shard_for_bucket(self, bucket: int) -> str:
        if not self._map:
            await self.refresh()
        return self._map[bucket]

    async def claim_order(self) -> list[str]:
        return self.pools.shard_ids()

    def record_latency(self, shard_id: str, seconds: float, ok: bool) -> None:
        pass

    async def with_bucket(self, bucket: int, fn: Callable[[asyncpg.Pool, str], Awaitable[T]]) -> T:
        self.calls += 1
        last: Exception | None = None
        for _ in range(WRONG_SHARD_MAX_RETRIES + 1):
            sid = await self.shard_for_bucket(bucket)
            pool = await self.pools.shard(sid)
            try:
                return await fn(pool, sid)
            except WrongShard as e:
                last = e
                await self.refresh(force=True)
        assert last is not None
        raise last


class FakeStatusCache:
    def __init__(self) -> None:
        self.status: dict[UUID, WorkerStatus] = {}

    def set(self, worker_id: UUID, status: WorkerStatus) -> None:
        self.status[worker_id] = status

    async def get(self, worker_id: UUID) -> CachedStatus:
        return CachedStatus(status=self.status.get(worker_id, WorkerStatus.STANDARD), status_version=1)

    async def invalidate(self, worker_id: UUID) -> None:
        pass


def sha_in_bucket(bucket: int) -> str:
    return f"{bucket:03x}" + secrets.token_hex(31) + "0"


class Seed:
    """Rows created for one review scenario."""

    def __init__(self, **kw: Any):
        self.__dict__.update(kw)


async def shard_pool(pools: Pools, router: FakeRouter, bucket: int) -> asyncpg.Pool:
    return await pools.shard(await router.shard_for_bucket(bucket))


async def seed_review(pools: Pools, router: FakeRouter, *, bucket: int, labeler: UUID, reviewer: UUID,
                      kind: str = "review", parent_kind: str = "label", paid: bool | None = None,
                      lease_version: int = 3, lease_offset_s: int = 600,
                      excluded: list[UUID] | None = None, review_state: str = "leased",
                      project: Any = None, payload: dict | None = None) -> Seed:
    """asset + parent task (in_review / recheck_pending) with its label + a review/recheck task leased
    to `reviewer`. For rechecks the parent was already approved and (by default) paid.
    `project` (a ProjectConfig) is inserted into identity.projects and used for the rows (review
    fixes need it); otherwise the project id has no projects row and the label is classify@1
    {"cls": "cow"}. `payload` overrides the label payload (schema = the project's)."""
    pool = await shard_pool(pools, router, bucket)
    project_id, asset_id = uuid.uuid4(), uuid.uuid4()
    schema = ("classify", 1)
    if project is not None:
        from corpus.common.projects import create_project
        await create_project(pools.identity, project)
        project_id, schema = project.project_id, (project.schema_id, project.schema_version)
    label_payload = payload if payload is not None else {"cls": "cow"}
    parent_id, review_task_id, label_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    parent_state = "in_review" if kind == "review" else "recheck_pending"
    if paid is None:
        paid = kind == "recheck"
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(
            "INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes) "
            "VALUES ($1,$2,$3,$4,'k','image',10)", asset_id, sha_in_bucket(bucket), bucket, project_id)
        await conn.execute(
            "INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, lease_version, "
            "assigned_worker) VALUES ($1,$2,$3,$4,$5,$6,1,$7)",
            parent_id, bucket, asset_id, project_id, parent_kind, parent_state,
            labeler if parent_kind == "gold" else None)
        await conn.execute(
            "INSERT INTO label_versions (label_id, task_id, bucket, asset_id, project_id, worker_id, "
            "lease_version, schema_id, schema_version, payload, idempotency_key) "
            "VALUES ($1,$2,$3,$4,$5,$6,1,$8,$9,$7,'lbl-key')",
            label_id, parent_id, bucket, asset_id, project_id, labeler, label_payload, *schema)
        if paid:
            await conn.execute(
                "INSERT INTO work_ledger (entry_id, bucket, task_id, worker_id, entry_type) "
                "VALUES ($1,$2,$3,$4,'approved')", uuid.uuid4(), bucket, parent_id, labeler)
        leased = review_state == "leased"
        await conn.execute(
            "INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, parent_task_id, "
            "lease_version, leased_by, lease_expires_at, excluded_workers) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9, CASE WHEN $10 THEN now() + make_interval(secs => $11) END, $12)",
            review_task_id, bucket, asset_id, project_id, kind, review_state, parent_id, lease_version,
            reviewer if leased else None, leased, float(lease_offset_s),
            excluded if excluded is not None else [labeler])
        if leased:
            await conn.execute(
                "INSERT INTO leases (task_id, lease_version, bucket, worker_id, expires_at) "
                "VALUES ($1,$2,$3,$4, now() + interval '10 minutes')",
                review_task_id, lease_version, bucket, reviewer)
    return Seed(bucket=bucket, project_id=project_id, asset_id=asset_id, parent_id=parent_id,
                review_task_id=review_task_id, label_id=label_id, labeler=labeler, reviewer=reviewer,
                review_ref=task_ref(bucket, review_task_id), parent_ref=task_ref(bucket, parent_id),
                lease_version=lease_version, pool=pool)


async def seed_dispute(pools: Pools, router: FakeRouter, *, bucket: int, labeler: UUID,
                       task_kind: str = "label", dispute_kind: str = "consensus_disagreement",
                       paid: bool = False) -> Seed:
    """A disputed task with a label and an OPEN dispute (inserted directly)."""
    pool = await shard_pool(pools, router, bucket)
    project_id, asset_id, task_id, label_id, dispute_id = (uuid.uuid4() for _ in range(5))
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(
            "INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes) "
            "VALUES ($1,$2,$3,$4,'k','image',10)", asset_id, sha_in_bucket(bucket), bucket, project_id)
        await conn.execute(
            "INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, assigned_worker) "
            "VALUES ($1,$2,$3,$4,$5,'disputed',$6)",
            task_id, bucket, asset_id, project_id, task_kind, labeler if task_kind == "gold" else None)
        await conn.execute(
            "INSERT INTO label_versions (label_id, task_id, bucket, asset_id, project_id, worker_id, "
            "lease_version, schema_id, schema_version, payload, idempotency_key) "
            "VALUES ($1,$2,$3,$4,$5,$6,1,'classify',1,$7,'lbl-key')",
            label_id, task_id, bucket, asset_id, project_id, labeler, {"cls": "cow"})
        if paid:
            await conn.execute(
                "INSERT INTO work_ledger (entry_id, bucket, task_id, worker_id, entry_type) "
                "VALUES ($1,$2,$3,$4,'approved')", uuid.uuid4(), bucket, task_id, labeler)
        await conn.execute(
            "INSERT INTO disputes (dispute_id, bucket, asset_id, task_id, kind) VALUES ($1,$2,$3,$4,$5)",
            dispute_id, bucket, asset_id, task_id, dispute_kind)
    from corpus.common.ids import dispute_ref
    return Seed(bucket=bucket, asset_id=asset_id, task_id=task_id, label_id=label_id,
                dispute_id=dispute_id, dispute_ref=dispute_ref(bucket, dispute_id),
                task_ref=task_ref(bucket, task_id), labeler=labeler, pool=pool)


async def events_for(pool: asyncpg.Pool, *ids: UUID) -> list[asyncpg.Record]:
    """Outbox rows whose aggregate or payload mentions any of `ids`, in seq order."""
    strs = [str(i) for i in ids]
    return await pool.fetch(
        "SELECT event_type, aggregate_id, payload FROM outbox "
        "WHERE aggregate_id::text = ANY($1) OR EXISTS ("
        "  SELECT 1 FROM jsonb_each_text(payload) kv WHERE kv.value = ANY($1)) ORDER BY seq", strs)


def assert_payload_shape(event_type: str, payload: dict[str, Any]) -> None:
    assert event_type in EVENTS["events"], event_type
    assert set(payload) == set(EVENTS["events"][event_type]), (event_type, sorted(payload))


async def seed_pair(pools: Pools, router: FakeRouter, *, bucket: int, w1: UUID, w2: UUID,
                    project: Any = None, p1: dict | None = None, p2: dict | None = None,
                    both_disputes: bool = True) -> Seed:
    """A blind pair that disagreed: two disputed label tasks of one asset, their labels, the
    consensus_pairs row and one open dispute per task (ref_id = pair_id), as the engine writes them."""
    pool = await shard_pool(pools, router, bucket)
    project_id, asset_id, pair_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    schema = ("classify", 1)
    if project is not None:
        from corpus.common.projects import create_project
        await create_project(pools.identity, project)
        project_id, schema = project.project_id, (project.schema_id, project.schema_version)
    t1, t2, l1, l2, d1, d2 = (uuid.uuid4() for _ in range(6))
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(
            "INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes, "
            "width, height) VALUES ($1,$2,$3,$4,'k','image',10,640,480)", asset_id, sha_in_bucket(bucket),
            bucket, project_id)
        for tid, lid, w, payload in ((t1, l1, w1, p1 or {"cls": "cow"}), (t2, l2, w2, p2 or {"cls": "calf"})):
            await conn.execute(
                "INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, parent_task_id) "
                "VALUES ($1,$2,$3,$4,$5,'disputed',$6)", tid, bucket, asset_id, project_id,
                "label" if tid == t1 else "double_label", None if tid == t1 else t1)
            await conn.execute(
                "INSERT INTO label_versions (label_id, task_id, bucket, asset_id, project_id, worker_id, "
                "lease_version, schema_id, schema_version, payload, idempotency_key) "
                "VALUES ($1,$2,$3,$4,$5,$6,1,$7,$8,$9,'lbl-key')", lid, tid, bucket, asset_id, project_id,
                w, *schema, payload)
        await conn.execute(
            "INSERT INTO consensus_pairs (pair_id, bucket, asset_id, first_task_id, second_task_id, "
            "first_label_id, second_label_id, first_worker_id, second_worker_id, score, agreed, comparer) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,0.5,false,'x@1')", pair_id, bucket, asset_id, t1, t2, l1, l2, w1, w2)
        await conn.execute(
            "INSERT INTO disputes (dispute_id, bucket, asset_id, task_id, kind, ref_id, project_id) "
            "VALUES ($1,$2,$3,$4,'consensus_disagreement',$5,$6)", d1, bucket, asset_id, t1, pair_id, project_id)
        if both_disputes:
            await conn.execute(
                "INSERT INTO disputes (dispute_id, bucket, asset_id, task_id, kind, ref_id, project_id) "
                "VALUES ($1,$2,$3,$4,'consensus_disagreement',$5,$6)", d2, bucket, asset_id, t2, pair_id,
                project_id)
    from corpus.common.ids import card_ref, dispute_ref
    return Seed(bucket=bucket, pair_id=pair_id, project_id=project_id, asset_id=asset_id, t1=t1, t2=t2,
                l1=l1, l2=l2, d1=d1, d2=d2, dref1=dispute_ref(bucket, d1), dref2=dispute_ref(bucket, d2),
                card_ref=card_ref(bucket, pair_id), w1=w1, w2=w2, pool=pool)
