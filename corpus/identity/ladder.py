"""Labeler ladder (behavior.md §2, §7). Owns worker status in the identity DB.

* `handle_event(EventEnvelope)` is the consumer handler (wire it into
  `ConsumerRunner(group="identity-ladder", handler=ladder.handle_event)`; `ladder.handler` is the
  same callable). Every ladder fact is applied in ONE identity transaction per (event, worker):
  lock the worker row, insert `score_events` FIRST (UNIQUE (source_event_id, worker_id, kind)),
  on conflict skip the fact. So replays are no-ops.
* Status changes: bump `status_version`, append `score_events(status_change)`, and AFTER commit
  delete the Redis status key and publish `WorkerStatusChanged` through the injected publisher.
* Sagas (`run_sagas_once` / `run_forever`): see corpus/identity/sagas.py.

Lock order everywhere: workers row → sagas row (prevents deadlocks between consumers and sagas).
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable
from uuid import UUID

import asyncpg

from corpus.common.config import (
    PROMOTION_MAX_FAIL_RATE, PROMOTION_MIN_CHECKS, STATUS_CACHE_TTL_S, Settings,
    settings as default_settings,
)
from corpus.common.db import Pools, bucket_read
from corpus.common.errors import NotFound
from corpus.common.projects import get_project
from corpus.contracts.interfaces import (
    CreateWorker, EventEnvelope, Router, WorkerStatus, WorkerStatusView,
)
from corpus.identity.cache import RedisStatusCache
from corpus.identity.sagas import SagaRunner, recheck_task_id

log = logging.getLogger(__name__)

Publisher = Callable[[EventEnvelope], Awaitable[None]]

# Namespace for deterministic ids derived by the ladder (status-change events, saga outcomes).
LADDER_NS = UUID("6f1c0d3e-6a51-4c55-9d6e-1f0c6b7a2d11")
DEFAULT_TRIAL_SIZE = 100

_CHECK_DISPUTE_KINDS = {"review_rejected", "consensus_disagreement"}
_SPOT_CHECK_STATUSES = {WorkerStatus.STANDARD, WorkerStatus.FLAGGED, WorkerStatus.REVIEWER}


async def _noop_publisher(_: EventEnvelope) -> None:
    return None


def _u(v: Any) -> UUID | None:
    if v is None or isinstance(v, UUID):
        return v
    return UUID(str(v))


def _view(row: asyncpg.Record) -> WorkerStatusView:
    return WorkerStatusView(
        worker_id=row["worker_id"], status=row["status"], status_version=row["status_version"],
        flagged=row["flagged"], trial_passes=row["trial_passes"],
        checks_passed=row["checks_passed"], checks_failed=row["checks_failed"])


class PgLadder:
    """Implements `Ladder`."""

    def __init__(self, pools: Pools, router: Router, redis, settings: Settings | None = None, *,
                 publisher: Publisher | None = None, saga_delay_s: float | None = None,
                 page_size: int = 200):
        self.pools = pools
        self.router = router
        self.redis = redis
        self.cfg = settings or default_settings()
        self.publisher: Publisher = publisher or _noop_publisher
        # not_before = status change time + 2 × status-cache TTL (behavior.md §2/§7).
        self.saga_delay_s = 2 * STATUS_CACHE_TTL_S if saga_delay_s is None else saga_delay_s
        assert pools.identity is not None, "Pools.start() first"
        self.identity: asyncpg.Pool = pools.identity
        self.cache = RedisStatusCache(self.identity, redis, self.cfg)
        self.sagas = SagaRunner(self, page_size=page_size)
        self.handler = self.handle_event

    # ------------------------------------------------------------------ workers

    async def create_worker(self, req: CreateWorker) -> WorkerStatusView:
        flagged = req.status == WorkerStatus.FLAGGED
        await self.identity.execute(
            "INSERT INTO workers (worker_id, display_name, country, status, flagged) "
            "VALUES ($1,$2,$3,$4,$5) ON CONFLICT (worker_id) DO NOTHING",
            req.worker_id, req.display_name, req.country, req.status.value, flagged)
        return await self.get_worker(req.worker_id)

    async def get_worker(self, worker_id: UUID) -> WorkerStatusView:
        row = await self.identity.fetchrow("SELECT * FROM workers WHERE worker_id=$1", worker_id)
        if row is None:
            raise NotFound(f"worker {worker_id}")
        return _view(row)

    # ------------------------------------------------------------------ events

    async def handle_event(self, event: EventEnvelope) -> None:
        p = event.payload
        et = event.event_type
        if et == "LabelSubmitted":
            await self._index_label(event)
        elif et == "GoldScored":
            await self._apply(event, _u(p["worker_id"]),
                              "gold_pass" if p.get("passed") else "gold_fail",
                              _u(p.get("task_id")), {"project_id": p.get("project_id")})
        elif et == "ConsensusCompared":
            if p.get("agreed"):
                # Each worker gets its own fact (and its own transaction).
                for wid, tid in ((p["first_worker_id"], p.get("first_task_id")),
                                 (p["second_worker_id"], p.get("second_task_id"))):
                    await self._apply(event, _u(wid), "check_pass", _u(tid), {})
            # Disagreement: nothing yet — the admin's DisputeResolved decides (§7).
        elif et == "ReviewRecorded":
            if p.get("decision") != "approve":
                return  # a reject is only confirmed by the admin (DisputeResolved)
            kind = "recheck_pass" if p.get("is_recheck") else "check_pass"
            await self._apply(event, _u(p["labeler_id"]), kind, _u(p.get("reviewed_task_id")),
                              {"review_task_id": p.get("review_task_id")})
        elif et == "DisputeResolved":
            dkind = p.get("kind")
            res = p.get("resolution")
            if dkind in _CHECK_DISPUTE_KINDS:
                if res == "reject":
                    await self._apply(event, _u(p["labeler_id"]), "check_fail",
                                      _u(p.get("task_id")), {"dispute_kind": dkind})
                # admin approve of a check dispute is not a check pass (§7 is literal)
            elif dkind == "recheck_failed":
                await self._apply(event, _u(p["labeler_id"]),
                                  "recheck_fail" if res == "reject" else "recheck_pass",
                                  _u(p.get("task_id")), {"dispute_kind": dkind})
            if res == "approve":
                await self._late_approval(event, _u(p.get("labeler_id")), _u(p.get("task_id")))
        elif et == "WorkApproved":
            await self._late_approval(event, _u(p.get("worker_id")), _u(p.get("task_id")))
        # every other event type: not a ladder fact

    async def _late_approval(self, event: EventEnvelope, worker_id: UUID | None,
                             task_id: UUID | None) -> None:
        """Ruling #13: an approval of a cut_off worker's task after their cutoff saga is `done`
        → queue a recheck under that saga's derived id (idempotent). While the saga is still
        active its final verification pass covers the task instead. The saga row lock serialises
        this with the final pass (which marks `done` in the same transaction as its scan)."""
        if worker_id is None or task_id is None or event.bucket < 0:
            return
        status = await self.identity.fetchval(
            "SELECT status FROM workers WHERE worker_id=$1", worker_id)
        if status != WorkerStatus.CUT_OFF:
            return
        async with self.identity.acquire() as conn, conn.transaction():
            saga = await conn.fetchrow(
                "SELECT saga_id, state FROM sagas WHERE worker_id=$1 AND kind='cutoff_recheck' "
                "ORDER BY created_at DESC LIMIT 1 FOR UPDATE", worker_id)
            if saga is None or saga["state"] != "done":
                return
            if await self.sagas.queue_recheck(saga["saga_id"], worker_id, task_id, event.bucket):
                await conn.execute(
                    "UPDATE sagas SET queued = queued + 1, updated_at = now() WHERE saga_id=$1",
                    saga["saga_id"])
                log.info("late approval: queued recheck of %s for cut_off worker %s",
                         task_id, worker_id)

    async def _label_created_at(self, bucket: int, task_id: UUID | None) -> datetime | None:
        if task_id is None or bucket < 0:
            return None

        async def fn(pool, shard_id):
            # Ownership-checked read (FINDING-251): a stale router map after a bucket move raises
            # WrongShard here → with_bucket refreshes + retries, instead of reading the cleaned
            # source shard and wrongly concluding "not found". After the check, None is
            # authoritative (the task really has no label on its owning shard).
            async with bucket_read(pool, bucket) as conn:
                return await conn.fetchval(
                    "SELECT created_at FROM label_versions WHERE task_id=$1", task_id)
        # Shard errors propagate: the consumer redelivers the event later (at-least-once).
        return await self.router.with_bucket(bucket, fn)

    async def _index_label(self, event: EventEnvelope) -> None:
        p = event.payload
        created = p.get("created_at")
        created_at = (datetime.fromisoformat(created) if isinstance(created, str)
                      else created or event.occurred_at)
        await self.identity.execute(
            "INSERT INTO worker_task_index (worker_id, task_id, bucket, label_id, created_at) "
            "VALUES ($1,$2,$3,$4,$5) ON CONFLICT (worker_id, task_id) DO NOTHING",
            _u(p["worker_id"]), _u(p["task_id"]), event.bucket, _u(p["label_id"]), created_at)

    async def _apply(self, event: EventEnvelope, worker_id: UUID | None, kind: str,
                     task_id: UUID | None, detail: dict[str, Any]) -> None:
        if worker_id is None:
            return
        trial_size = DEFAULT_TRIAL_SIZE
        if kind == "gold_pass" and detail.get("project_id"):
            try:
                trial_size = (await get_project(self.identity, _u(detail["project_id"]))).trial_size
            except NotFound:
                pass
        label_created_at = None
        if kind == "check_fail":
            pre = await self.identity.fetchval(
                "SELECT status FROM workers WHERE worker_id=$1", worker_id)
            if pre == WorkerStatus.PROBATION:
                label_created_at = await self._label_created_at(event.bucket, task_id)
        after: list[dict] = []
        async with self.identity.acquire() as conn, conn.transaction():
            w = await conn.fetchrow("SELECT * FROM workers WHERE worker_id=$1 FOR UPDATE", worker_id)
            if w is None:
                log.warning("ladder: %s for unknown worker %s (event %s) skipped",
                            kind, worker_id, event.event_id)
                return
            if kind == "check_fail" and w["status"] == WorkerStatus.PROBATION:
                # Ruling #10: a confirmed rejection of a label submitted WHILE on probation is an
                # "additional bad" for the running probation saga (tagged in score_events.detail).
                ps = await conn.fetchrow(
                    "SELECT saga_id, created_at FROM sagas WHERE worker_id=$1 "
                    "AND kind='probation_recheck' AND state IN ('running','waiting_results')",
                    worker_id)
                if ps is not None:
                    if label_created_at is None:
                        label_created_at = await self._label_created_at(event.bucket, task_id)
                    if label_created_at is None:
                        log.warning("check_fail %s: label of task %s not found; not counted as a "
                                    "probation-time label", event.event_id, task_id)
                    elif label_created_at >= ps["created_at"]:
                        detail = {**detail, "probation_saga": ps["saga_id"]}
            inserted = await conn.fetchval(
                "INSERT INTO score_events (score_event_id, worker_id, source_event_id, kind, task_id,"
                " detail) VALUES ($1,$2,$3,$4,$5,$6) "
                "ON CONFLICT (source_event_id, worker_id, kind) DO NOTHING RETURNING score_event_id",
                uuid.uuid4(), worker_id, event.event_id, kind, task_id,
                {**{k: str(v) for k, v in detail.items() if v is not None},
                 "event_type": event.event_type})
            if inserted is None:
                return  # duplicate delivery
            status = WorkerStatus(w["status"])
            if kind == "gold_pass":
                if status == WorkerStatus.TRIAL:
                    passes = await conn.fetchval(
                        "UPDATE workers SET trial_passes = trial_passes + 1, updated_at = now() "
                        "WHERE worker_id=$1 RETURNING trial_passes", worker_id)
                    if passes >= trial_size:
                        after.append(await self._set_status(
                            conn, w, WorkerStatus.STANDARD, "trial_passed", event.event_id))
            elif kind == "gold_fail":
                if status == WorkerStatus.TRIAL:
                    after.append(await self._set_status(
                        conn, w, WorkerStatus.TRIAL_FAILED, "gold_failed", event.event_id))
            elif kind == "check_pass":
                w2 = await conn.fetchrow(
                    "UPDATE workers SET checks_passed = checks_passed + 1, updated_at = now() "
                    "WHERE worker_id=$1 RETURNING *", worker_id)
                if self._promotable(w2):
                    after.append(await self._set_status(
                        conn, w2, WorkerStatus.REVIEWER, "promoted", event.event_id))
            elif kind == "check_fail":
                w2 = await conn.fetchrow(
                    "UPDATE workers SET checks_failed = checks_failed + 1, updated_at = now() "
                    "WHERE worker_id=$1 RETURNING *", worker_id)
                if status in _SPOT_CHECK_STATUSES:
                    after.append(await self._set_status(
                        conn, w2, WorkerStatus.PROBATION, "check_failed", event.event_id))
                    await self.start_saga(conn, worker_id, "probation_recheck",
                                          w2["status_version"] + 1)
            elif kind in ("recheck_pass", "recheck_fail"):
                col = "passed" if kind == "recheck_pass" else "failed"
                sagas = await conn.fetch(
                    "SELECT saga_id, state FROM sagas WHERE worker_id=$1 ORDER BY created_at DESC "
                    "FOR UPDATE", worker_id)
                saga = None
                rt = _u(detail.get("review_task_id"))
                if rt is not None and task_id is not None:  # exact: derived recheck id
                    saga = next((x for x in sagas
                                 if recheck_task_id(x["saga_id"], task_id) == rt), None)
                if saga is None:
                    saga = next((x for x in sagas if x["state"] in ("running", "waiting_results")),
                                None)
                if saga is None and w["status"] == WorkerStatus.CUT_OFF:
                    saga = sagas[0] if sagas else None  # late recheck of a finished cutoff saga
                if saga is None:
                    log.warning("ladder: %s for %s with no active saga (event %s)",
                                kind, worker_id, event.event_id)
                else:
                    await conn.execute(
                        f"UPDATE sagas SET {col} = {col} + 1, updated_at = now() WHERE saga_id=$1",
                        saga["saga_id"])
        for a in after:
            await self._after_status_change(a)

    @staticmethod
    def _promotable(w: asyncpg.Record) -> bool:
        if w["status"] not in (WorkerStatus.STANDARD, WorkerStatus.FLAGGED) or w["flagged"]:
            return False
        total = w["checks_passed"] + w["checks_failed"]
        return total >= PROMOTION_MIN_CHECKS and w["checks_failed"] / total <= PROMOTION_MAX_FAIL_RATE

    # ------------------------------------------------------------------ status changes

    async def _set_status(self, conn: asyncpg.Connection, w: asyncpg.Record, to: WorkerStatus,
                          reason: str, source_event_id: UUID, *, flagged: bool | None = None) -> dict:
        """Inside the caller's transaction (worker row already locked). Returns the post-commit
        work item for `_after_status_change`."""
        frm = w["status"]
        row = await conn.fetchrow(
            "UPDATE workers SET status=$2, status_version = status_version + 1, "
            "flagged = COALESCE($3, flagged), updated_at = now() WHERE worker_id=$1 "
            "RETURNING status_version", w["worker_id"], to.value, flagged)
        await conn.execute(
            "INSERT INTO score_events (score_event_id, worker_id, source_event_id, kind, detail) "
            "VALUES ($1,$2,$3,'status_change',$4) "
            "ON CONFLICT (source_event_id, worker_id, kind) DO NOTHING",
            uuid.uuid4(), w["worker_id"], source_event_id,
            {"from": frm, "to": to.value, "reason": reason,
             "status_version": row["status_version"]})
        return {"worker_id": w["worker_id"], "from": frm, "to": to.value,
                "status_version": row["status_version"], "reason": reason}

    async def _after_status_change(self, a: dict) -> None:
        await self.cache.invalidate(a["worker_id"])
        env = EventEnvelope(
            event_id=uuid.uuid5(LADDER_NS, f"status:{a['worker_id']}:{a['status_version']}"),
            event_type="WorkerStatusChanged", occurred_at=datetime.now(timezone.utc),
            shard_id="identity", bucket=-1, aggregate_id=a["worker_id"],
            payload={"worker_id": str(a["worker_id"]), "from": a["from"], "to": a["to"],
                     "status_version": a["status_version"], "reason": a["reason"]})
        try:
            await self.publisher(env)
        except Exception:  # status in the DB is the truth; caches expire in 5 s
            log.exception("publishing WorkerStatusChanged for %s failed", a["worker_id"])

    async def start_saga(self, conn: asyncpg.Connection, worker_id: UUID, kind: str,
                         status_version: int) -> None:
        await conn.execute(
            "INSERT INTO sagas (saga_id, kind, worker_id, state, started_status_version, not_before)"
            " VALUES ($1,$2,$3,'running',$4, now() + $5::interval) "
            "ON CONFLICT (worker_id, kind) WHERE state IN ('running','waiting_results') DO NOTHING",
            uuid.uuid4(), kind, worker_id, status_version, timedelta(seconds=self.saga_delay_s))

    # ------------------------------------------------------------------ sagas / loop

    async def run_sagas_once(self) -> int:
        return await self.sagas.run_once()

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        """Advance sagas every 1 s until stop_event is set. Event consumption is wired separately:
        ConsumerRunner(group="identity-ladder", handler=ladder.handle_event)."""
        while not stop_event.is_set():
            try:
                await self.run_sagas_once()
            except Exception:
                log.exception("saga loop iteration failed")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass
