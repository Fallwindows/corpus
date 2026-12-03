"""GoldAllocator — lazy per-worker gold (trial) task creation (behavior.md §3a)."""
from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timedelta, timezone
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

    async def _situation(self, worker_id: UUID, project: ProjectConfig, *, fresh_trial: bool = False
                         ) -> tuple[set[UUID], int, dict[UUID, int]]:
        """(assets the worker already has a gold task on, how many of those still count towards the
        current trial, every handable gold asset of the project -> bucket).

        decisions.md #54: a still-queued gold task on a flagged gold asset is never handed out, so it
        does not count towards the worker's trial; a replacement is allocated.
        decisions.md #70: after an admin reinstates a trial_failed worker (`workers.trial_reset_at`)
        the old trial is over: a gold task created before the reset counts only while it is still
        queued (it can still be worked); finished ones (passed, failed, disputed) do not. The assets
        stay "seen" (tasks_gold_once), so they are never handed out again.
        `fresh_trial`: judge as if the reset happened now (the reinstate precondition, before it)."""
        reset_at = None
        if fresh_trial:
            reset_at = datetime.now(timezone.utc) + timedelta(seconds=1)
        elif self.pools.identity is not None:
            reset_at = await self.pools.identity.fetchval(
                "SELECT trial_reset_at FROM workers WHERE worker_id = $1", worker_id)
        had: set[UUID] = set()
        live = 0
        for r in await self._fan_out(
                "SELECT t.asset_id, t.state, t.created_at, (t.state = 'queued' AND a.gold_flagged) AS dead "
                "FROM tasks t JOIN assets a ON a.asset_id = t.asset_id WHERE t.assigned_worker = $1 "
                "AND t.project_id = $2 AND t.kind = 'gold'", worker_id, project.project_id):
            had.add(r["asset_id"])
            if r["dead"]:
                continue
            if reset_at is None or r["created_at"] >= reset_at or r["state"] == "queued":
                live += 1
        gold: dict[UUID, int] = {}
        for r in await self._fan_out(
                "SELECT asset_id, bucket FROM assets WHERE project_id = $1 "
                "AND gold_answer IS NOT NULL AND NOT gold_flagged", project.project_id):
            gold[r["asset_id"]] = r["bucket"]   # dedupe: a migrating bucket may show on 2 shards
        return had, live, gold

    async def trial_capacity(self, worker_id: UUID, project: ProjectConfig) -> tuple[int, int]:
        """(gold assets this worker has not seen, how many more tasks a fresh trial still needs) for
        a worker whose trial counter is 0: the reinstate precondition (decisions.md #70) is
        unseen >= needed, which is what `allocate` will be able to hand out."""
        had, live, gold = await self._situation(worker_id, project, fresh_trial=True)
        return len([a for a in gold if a not in had]), max(project.trial_size - live, 0)

    async def allocate(self, worker_id: UUID, project: ProjectConfig) -> int:
        """Create up to `trial_size - gold tasks so far` gold tasks for worker. Returns number of
        tasks actually inserted (0 if none needed / not enough gold assets). Idempotent: the
        `tasks_gold_once` unique index + deterministic order make concurrent calls converge."""
        had, live, gold = await self._situation(worker_id, project)
        need = project.trial_size - live
        if need <= 0:
            return 0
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
