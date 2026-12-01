"""GoldAllocator — lazy per-worker gold (trial) task creation (behavior.md §3a)."""
from __future__ import annotations

import hashlib
import logging
import uuid
from collections import defaultdict
from typing import Any
from uuid import UUID

import asyncpg

from corpus.common import outbox
from corpus.common.config import Settings
from corpus.common.config import settings as _default_settings
from corpus.common.db import Pools, assert_bucket_active
from corpus.common.errors import Unavailable
from corpus.common.ids import task_ref
from corpus.contracts.interfaces import ProjectConfig, Router

log = logging.getLogger(__name__)

_CONN_ERRORS = (OSError, asyncpg.PostgresConnectionError, asyncpg.CannotConnectNowError)


def gold_order_key(worker_id: UUID, asset_id: UUID) -> bytes:
    """Deterministic, per-worker order of gold assets: sha256(worker_id.bytes + asset_id.bytes)."""
    return hashlib.sha256(worker_id.bytes + asset_id.bytes).digest()


class GoldAllocator:
    def __init__(self, pools: Pools, router: Router, settings: Settings | None = None):
        self.pools = pools
        self.router = router
        self.cfg = settings or _default_settings()

    async def _fan_out(self, sql: str, *args: Any) -> list[asyncpg.Record]:
        out: list[asyncpg.Record] = []
        for sid in await self.router.claim_order():
            try:
                pool = await self.pools.shard(sid)
                out.extend(await pool.fetch(sql, *args))
            except _CONN_ERRORS as e:
                raise Unavailable(f"shard {sid} unreachable during gold allocation: {e}") from e
        return out

    async def allocate(self, worker_id: UUID, project: ProjectConfig) -> int:
        """Create up to `trial_size - gold tasks so far` gold tasks for worker. Returns number of
        tasks actually inserted (0 if none needed / not enough gold assets). Idempotent: the
        `tasks_gold_once` unique index + deterministic order make concurrent calls converge."""
        had = {r["asset_id"] for r in await self._fan_out(
            "SELECT asset_id FROM tasks WHERE assigned_worker = $1 AND project_id = $2 "
            "AND kind = 'gold'", worker_id, project.project_id)}
        need = project.trial_size - len(had)
        if need <= 0:
            return 0
        gold: dict[UUID, int] = {}
        for r in await self._fan_out(
                "SELECT asset_id, bucket FROM assets WHERE project_id = $1 "
                "AND gold_answer IS NOT NULL", project.project_id):
            gold[r["asset_id"]] = r["bucket"]   # dedupe: a migrating bucket may show on 2 shards
        if len(gold) < project.trial_size:
            log.warning("project %s has %d gold assets < trial_size %d: trial cannot complete",
                        project.project_id, len(gold), project.trial_size)
            return 0
        fresh = sorted((a for a in gold if a not in had), key=lambda a: gold_order_key(worker_id, a))
        chosen = fresh[:need]
        by_bucket: dict[int, list[UUID]] = defaultdict(list)
        for a in chosen:
            by_bucket[gold[a]].append(a)

        created = 0
        for bucket, assets in sorted(by_bucket.items()):
            async def insert(pool: asyncpg.Pool, shard_id: str, bucket=bucket, assets=assets) -> int:
                n = 0
                async with pool.acquire() as conn:
                    async with conn.transaction():
                        await assert_bucket_active(conn, bucket)
                        for asset_id in assets:
                            tid = await conn.fetchval(
                                "INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, "
                                "state, assigned_worker) VALUES ($1,$2,$3,$4,'gold','queued',$5) "
                                "ON CONFLICT (assigned_worker, asset_id) WHERE kind = 'gold' "
                                "DO NOTHING RETURNING task_id",
                                uuid.uuid4(), bucket, asset_id, project.project_id, worker_id)
                            if tid is None:
                                continue
                            n += 1
                            await outbox.emit(conn, bucket=bucket, event_type="TaskCreated",
                                              aggregate_id=tid, payload={
                                                  "task_id": tid, "task_ref": task_ref(bucket, tid),
                                                  "kind": "gold", "project_id": project.project_id,
                                                  "asset_id": asset_id, "parent_task_id": None})
                return n
            created += await self.router.with_bucket(bucket, insert)
        return created
