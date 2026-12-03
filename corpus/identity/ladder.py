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
import hashlib
import json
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
from corpus.common.errors import (IdempotencyConflict, InvalidPayload, InvalidState, NotEnoughGold,
                                  NotFound, WorkerNotAllowed)
from corpus.common.projects import get_project
from corpus.common.ids import task_ref as mk_task_ref
from corpus.contracts.interfaces import (
    CreateWorker, EventEnvelope, Router, SagaSummary, WorkerAction, WorkerStatus,
    WorkerStatusAction, WorkerStatusView,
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
            await self._feedback(event, _u(p["worker_id"]), _u(p.get("task_id")), source="gold",
                                 outcome="passed" if p.get("passed") else "failed", rank=1)
            if p.get("passed"):
                await self._mark_label(_u(p["worker_id"]), _u(p.get("task_id")), "approved")
        elif et == "ConsensusCompared":
            if p.get("agreed"):
                # Each worker gets its own fact (and its own transaction).
                for wid, tid in ((p["first_worker_id"], p.get("first_task_id")),
                                 (p["second_worker_id"], p.get("second_task_id"))):
                    await self._apply(event, _u(wid), "check_pass", _u(tid), {})
            # Disagreement: nothing yet — the admin's DisputeResolved decides (§7).
        elif et == "ReviewRecorded":
            # A fix carries its result in `outcome` (minor = approve, major = reject); plain
            # decisions have no outcome (decisions.md #52).
            await self._feedback_review(event)
            if (p.get("outcome") or p.get("decision")) != "approve":
                return  # a reject / major fix is only confirmed by the admin (DisputeResolved)
            kind = "recheck_pass" if p.get("is_recheck") else "check_pass"
            await self._apply(event, _u(p["labeler_id"]), kind, _u(p.get("reviewed_task_id")),
                              {"review_task_id": p.get("review_task_id")})
        elif et == "LabelCorrected":
            sev = p.get("severity") if p.get("severity") in ("minor", "major") else "major"
            await self._feedback(event, _u(p.get("labeler_id")), _u(p.get("task_id")),
                                 source="correction", outcome="corrected" if sev == "minor" else "pending",
                                 severity=sev, is_recheck=bool(p.get("is_recheck")), rank=1)
            if sev == "minor":
                await self._mark_label(_u(p.get("labeler_id")), _u(p.get("task_id")), "corrected")
        elif et == "DisputeResolved":
            dkind = p.get("kind")
            res = p.get("resolution")
            # accept_correction confirms the reviewer: the labeler's label was wrong (#53).
            failed = res in ("reject", "accept_correction")
            if dkind in _CHECK_DISPUTE_KINDS:
                if failed:
                    await self._apply(event, _u(p["labeler_id"]), "check_fail",
                                      _u(p.get("task_id")), {"dispute_kind": dkind})
                # admin approve of a check dispute is not a check pass (§7 is literal)
            elif dkind == "recheck_failed":
                await self._apply(event, _u(p["labeler_id"]),
                                  "recheck_fail" if failed else "recheck_pass",
                                  _u(p.get("task_id")), {"dispute_kind": dkind})
            elif dkind == "gold_failed" and p.get("gold_wrong"):
                await self._apply(event, _u(p["labeler_id"]), "gold_overturned",
                                  _u(p.get("task_id")), {"project_id": p.get("project_id")})
            if res == "approve":
                await self._late_approval(event, _u(p.get("labeler_id")), _u(p.get("task_id")))
            await self._grade_reviewer(event)
            await self._open_audit(event)
            await self._feedback_dispute(event)
        elif et == "WorkApproved":
            await self._late_approval(event, _u(p.get("worker_id")), _u(p.get("task_id")))
            await self._mark_label(_u(p.get("worker_id")), _u(p.get("task_id")), "approved")
        # every other event type: not a ladder fact

    # ------------------------------------------------------------------ feedback and read model

    async def _mark_label(self, worker_id: UUID | None, task_id: UUID | None, status: str) -> None:
        """worker_task_index.status: the last known outcome of a label (display read model, decisions.md
        #76). `corrected` and `rejected` are never overwritten by a later `approved` (the minor-fix
        approve path emits WorkApproved after LabelCorrected, and the order is not guaranteed)."""
        if worker_id is None or task_id is None:
            return
        if status == "approved":
            await self.identity.execute(
                "UPDATE worker_task_index SET status='approved' "
                "WHERE worker_id=$1 AND task_id=$2 AND status = 'submitted'", worker_id, task_id)
        else:
            await self.identity.execute(
                "UPDATE worker_task_index SET status=$3 WHERE worker_id=$1 AND task_id=$2 "
                "AND status <> $3", worker_id, task_id, status)

    async def _feedback(self, event: EventEnvelope, worker_id: UUID | None, task_id: UUID | None, *,
                        source: str, outcome: str, rank: int, severity: str | None = None,
                        is_recheck: bool = False, project_id: UUID | None = None) -> None:
        """One worker_feedback row per (worker, task), an order-independent upsert: a row of a stronger
        `rank` (2 = an admin) is never replaced by a weaker one, whatever the arrival order; the
        severity sticks. Deduped per event in consumed_events (decisions.md #75). The row never holds
        a reviewer id or a gold answer."""
        if worker_id is None or task_id is None or event.bucket < 0:
            return
        pid = project_id or _u(event.payload.get("project_id"))
        async with self.identity.acquire() as conn, conn.transaction():
            fresh = await conn.fetchval(
                "INSERT INTO consumed_events (consumer, event_id) VALUES ('ladder-feedback', $1) "
                "ON CONFLICT DO NOTHING RETURNING 1", event.event_id)
            if fresh is None:
                return
            if not await conn.fetchval("SELECT 1 FROM workers WHERE worker_id=$1", worker_id):
                return
            await conn.execute(
                "INSERT INTO worker_feedback (feedback_id, worker_id, task_id, bucket, project_id, "
                " source, outcome, severity, is_recheck, rank) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) "
                "ON CONFLICT (worker_id, task_id) DO UPDATE SET "
                " source = CASE WHEN EXCLUDED.rank >= worker_feedback.rank THEN EXCLUDED.source "
                "               ELSE worker_feedback.source END, "
                " outcome = CASE WHEN EXCLUDED.rank >= worker_feedback.rank THEN EXCLUDED.outcome "
                "                ELSE worker_feedback.outcome END, "
                " severity = COALESCE(worker_feedback.severity, EXCLUDED.severity), "
                " is_recheck = worker_feedback.is_recheck OR EXCLUDED.is_recheck, "
                " project_id = COALESCE(worker_feedback.project_id, EXCLUDED.project_id), "
                " rank = GREATEST(worker_feedback.rank, EXCLUDED.rank), updated_at = now()",
                uuid.uuid4(), worker_id, task_id, event.bucket, pid, source, outcome, severity,
                is_recheck, rank)

    async def _feedback_review(self, event: EventEnvelope) -> None:
        p = event.payload
        if p.get("decision") == "fix":
            return     # LabelCorrected carries the fix (severity, outcome)
        approve = p.get("decision") == "approve"
        await self._feedback(event, _u(p.get("labeler_id")), _u(p.get("reviewed_task_id")),
                             source="review", outcome="approved" if approve else "pending",
                             is_recheck=bool(p.get("is_recheck")), rank=1)

    async def _feedback_dispute(self, event: EventEnvelope) -> None:
        p = event.payload
        res, dkind = p.get("resolution"), p.get("kind")
        if dkind == "gold_failed":
            await self._feedback(event, _u(p.get("labeler_id")), _u(p.get("task_id")), source="gold",
                                 outcome="passed" if res == "approve" else "failed", rank=2)
            return
        outcome = {"approve": "approved", "reject": "rejected", "accept_correction": "corrected"}.get(res)
        if outcome is None:
            return
        await self._feedback(event, _u(p.get("labeler_id")), _u(p.get("task_id")), source="admin",
                             outcome=outcome, is_recheck=dkind == "recheck_failed", rank=2)
        await self._mark_label(_u(p.get("labeler_id")), _u(p.get("task_id")),
                               {"corrected": "corrected", "rejected": "rejected",
                                "approved": "approved"}[outcome])

    async def _grade_reviewer(self, event: EventEnvelope) -> None:
        """Rapid Resolve step (decisions.md #63): an admin's decision on a reviewer's reject / major fix
        is one `reviewer_upheld` / `reviewer_overturned` fact (idempotent on the event id) and bumps
        reviewer_stats in the same transaction."""
        from corpus.core.review.decisions import reviewer_call_upheld
        p = event.payload
        reviewer = _u(p.get("reviewer_id"))
        if reviewer is None or p.get("kind") not in ("review_rejected", "recheck_failed"):
            return
        upheld = reviewer_call_upheld(p.get("resolution"), p.get("choice"), p.get("correction_id"))
        kind = "reviewer_upheld" if upheld else "reviewer_overturned"
        async with self.identity.acquire() as conn, conn.transaction():
            if not await conn.fetchval("SELECT 1 FROM workers WHERE worker_id=$1", reviewer):
                return
            inserted = await conn.fetchval(
                "INSERT INTO score_events (score_event_id, worker_id, source_event_id, kind, task_id, detail) "
                "VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT (source_event_id, worker_id, kind) DO NOTHING "
                "RETURNING score_event_id", uuid.uuid4(), reviewer, event.event_id, kind,
                _u(p.get("task_id")), {"event_type": event.event_type, "dispute_kind": str(p.get("kind")),
                                       "choice": str(p.get("choice")),
                                       # what "Calls changed by an admin" shows (decisions.md #78)
                                       "call": "fix" if p.get("correction_id") else "reject",
                                       "task_ref": (mk_task_ref(event.bucket, _u(p["task_id"]))
                                                    if event.bucket >= 0 and p.get("task_id") else None),
                                       "note": p.get("resolution_note")})
            if inserted is None:
                return
            await conn.execute(
                "INSERT INTO reviewer_stats (worker_id, calls, upheld, overturned) VALUES ($1, 1, $2, $3) "
                "ON CONFLICT (worker_id) DO UPDATE SET calls = reviewer_stats.calls + 1, "
                "upheld = reviewer_stats.upheld + $2, overturned = reviewer_stats.overturned + $3, "
                "updated_at = now()", reviewer, 1 if upheld else 0, 0 if upheld else 1)

    async def _open_audit(self, event: EventEnvelope) -> None:
        """Rapid decisions with unit_hash(card_ref + "audit") < 5 % open an `admin_audits` row
        (decisions.md #61). Done here, from the committed DisputeResolved, so a crash between the
        shard commit and this write cannot lose it (the event is redelivered)."""
        from corpus.core.review.decisions import is_audit_sampled
        p = event.payload
        ref, resolved_by, choice = p.get("card_ref"), _u(p.get("resolved_by")), p.get("choice")
        if p.get("mode") != "rapid" or not ref or resolved_by is None or not choice \
                or not is_audit_sampled(ref):
            return
        await self.identity.execute(
            "INSERT INTO admin_audits (audit_id, card_ref, first_admin, first_choice) "
            "VALUES ($1,$2,$3,$4) ON CONFLICT (card_ref) DO NOTHING",
            uuid.uuid4(), ref, resolved_by, choice)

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
        # next_state 'approved' = approved at submit (unchecked label, gold pass): decisions.md #76
        status = "approved" if p.get("next_state") == "approved" else "submitted"
        await self.identity.execute(
            "INSERT INTO worker_task_index (worker_id, task_id, bucket, label_id, created_at, status) "
            "VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT (worker_id, task_id) DO NOTHING",
            _u(p["worker_id"]), _u(p["task_id"]), event.bucket, _u(p["label_id"]), created_at, status)

    async def _apply(self, event: EventEnvelope, worker_id: UUID | None, kind: str,
                     task_id: UUID | None, detail: dict[str, Any]) -> None:
        if worker_id is None:
            return
        trial_size = DEFAULT_TRIAL_SIZE
        if kind in ("gold_pass", "gold_fail", "gold_overturned") and detail.get("project_id"):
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
                overturned = task_id is not None and await conn.fetchval(
                    "SELECT 1 FROM score_events WHERE worker_id=$1 AND task_id=$2 "
                    "AND kind='gold_overturned'", worker_id, task_id)
                if overturned:
                    # The admin already ruled this gold answer wrong (the events arrived out of
                    # order): the item counts as a pass (decisions.md #54).
                    if status == WorkerStatus.TRIAL:
                        a = await self._recount_trial(conn, w, trial_size, event.event_id)
                        if a is not None:
                            after.append(a)
                elif status == WorkerStatus.TRIAL:
                    after.append(await self._set_status(
                        conn, w, WorkerStatus.TRIAL_FAILED, "gold_failed", event.event_id))
            elif kind == "gold_overturned":
                failed = task_id is not None and await conn.fetchval(
                    "SELECT 1 FROM score_events WHERE worker_id=$1 AND task_id=$2 "
                    "AND kind='gold_fail'", worker_id, task_id)
                # No gold_fail fact yet: recorded only; the fail counts as a pass when it lands.
                if failed and status in (WorkerStatus.TRIAL, WorkerStatus.TRIAL_FAILED):
                    a = await self._recount_trial(conn, w, trial_size, event.event_id)
                    if a is not None:
                        after.append(a)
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

    async def _recount_trial(self, conn: asyncpg.Connection, w: asyncpg.Record, trial_size: int,
                             source_event_id: UUID) -> dict | None:
        """Correction 3 (decisions.md #54), inside the caller's transaction (worker row locked).
        Effective trial record = gold passes + gold fails an admin overturned; open fails = fails
        not overturned. With no open fail: trial_passes := effective passes, and a trial_failed
        worker returns to trial (or straight to standard when the passes reach trial_size; ONE
        status change, so the event's status_change fact is never lost)."""
        r = await conn.fetchrow(
            "SELECT count(*) FILTER (WHERE s.kind='gold_pass') AS gp, "
            "       count(*) FILTER (WHERE s.kind='gold_fail' AND o.task_id IS NOT NULL) AS go, "
            "       count(*) FILTER (WHERE s.kind='gold_fail' AND o.task_id IS NULL) AS gf "
            "FROM score_events s LEFT JOIN (SELECT DISTINCT task_id FROM score_events "
            "  WHERE worker_id=$1 AND kind='gold_overturned') o ON o.task_id = s.task_id "
            # only the current trial: facts before the last admin reinstate to `trial` (#70)
            "WHERE s.worker_id=$1 AND s.kind IN ('gold_pass','gold_fail') "
            "  AND COALESCE(s.seq, 0) > $2", w["worker_id"], w["trial_reset_seq"] or 0)
        if r["gf"]:
            return None
        passes = r["gp"] + r["go"]
        await conn.execute("UPDATE workers SET trial_passes=$2, updated_at=now() WHERE worker_id=$1",
                           w["worker_id"], passes)
        status = WorkerStatus(w["status"])
        if passes >= trial_size:
            return await self._set_status(conn, w, WorkerStatus.STANDARD,
                                          "trial_passed" if status == WorkerStatus.TRIAL
                                          else "gold_overturned", source_event_id)
        if status == WorkerStatus.TRIAL_FAILED:
            return await self._set_status(conn, w, WorkerStatus.TRIAL, "gold_overturned",
                                          source_event_id)
        return None

    @staticmethod
    def _promotable(w: asyncpg.Record) -> bool:
        if w["status"] not in (WorkerStatus.STANDARD, WorkerStatus.FLAGGED) or w["flagged"]:
            return False
        total = w["checks_passed"] + w["checks_failed"]
        return total >= PROMOTION_MIN_CHECKS and w["checks_failed"] / total <= PROMOTION_MAX_FAIL_RATE

    # ------------------------------------------------------------------ status changes

    async def _set_status(self, conn: asyncpg.Connection, w: asyncpg.Record, to: WorkerStatus,
                          reason: str, source_event_id: UUID, *, flagged: bool | None = None,
                          extra: dict[str, Any] | None = None) -> dict:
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
             "status_version": row["status_version"], **(extra or {})})
        return {"worker_id": w["worker_id"], "from": frm, "to": to.value,
                "status_version": row["status_version"], "reason": reason, **(extra or {})}

    async def _after_status_change(self, a: dict) -> None:
        await self.cache.invalidate(a["worker_id"])
        env = EventEnvelope(
            event_id=uuid.uuid5(LADDER_NS, f"status:{a['worker_id']}:{a['status_version']}"),
            event_type="WorkerStatusChanged", occurred_at=datetime.now(timezone.utc),
            shard_id="identity", bucket=-1, aggregate_id=a["worker_id"],
            payload={"worker_id": str(a["worker_id"]), "from": a["from"], "to": a["to"],
                     "status_version": a["status_version"], "reason": a["reason"],
                     **({"admin_id": str(a["admin_id"]), "action": a["action"]}
                        if a.get("admin_id") else {})})
        try:
            await self.publisher(env)
        except Exception:  # status in the DB is the truth; caches expire in 5 s
            log.exception("publishing WorkerStatusChanged for %s failed", a["worker_id"])

    async def start_saga(self, conn: asyncpg.Connection, worker_id: UUID, kind: str,
                         status_version: int) -> UUID | None:
        """Start a recheck saga; None (nothing inserted) when one of that kind is already active."""
        return await conn.fetchval(
            "INSERT INTO sagas (saga_id, kind, worker_id, state, started_status_version, not_before)"
            " VALUES ($1,$2,$3,'running',$4, now() + $5::interval) "
            "ON CONFLICT (worker_id, kind) WHERE state IN ('running','waiting_results') DO NOTHING "
            "RETURNING saga_id",
            uuid.uuid4(), kind, worker_id, status_version, timedelta(seconds=self.saga_delay_s))

    # ------------------------------------------------------------------ admin status actions

    @staticmethod
    def allowed_actions(status: WorkerStatus | str) -> list[WorkerAction]:
        st = WorkerStatus(status)
        A = WorkerAction
        return {
            WorkerStatus.TRIAL: [A.CUT_OFF],
            WorkerStatus.TRIAL_FAILED: [A.REINSTATE, A.CUT_OFF],
            WorkerStatus.STANDARD: [A.PROBATION, A.CUT_OFF, A.PROMOTE],
            WorkerStatus.FLAGGED: [A.PROBATION, A.CUT_OFF, A.PROMOTE, A.REINSTATE],
            WorkerStatus.REVIEWER: [A.PROBATION, A.CUT_OFF, A.DEMOTE],
            WorkerStatus.PROBATION: [A.CUT_OFF],
            WorkerStatus.CUT_OFF: [A.REINSTATE],
        }[st]

    @staticmethod
    def _req_hash(req: WorkerStatusAction) -> str:
        body = {"action": req.action.value, "v": req.expected_status_version, "note": req.note.strip(),
                "clear_flag": req.clear_flag, "project_id": str(req.project_id) if req.project_id else None}
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()

    async def _saga_summary(self, saga_id: UUID | None) -> SagaSummary | None:
        if saga_id is None:
            return None
        r = await self.identity.fetchrow(
            "SELECT saga_id, kind, state, queued, passed, failed, created_at, updated_at "
            "FROM sagas WHERE saga_id=$1", saga_id)
        return SagaSummary(**dict(r)) if r else None

    async def _gold_project_of(self, worker_id: UUID) -> UUID | None:
        v = await self.identity.fetchval(
            "SELECT detail->>'project_id' FROM score_events WHERE worker_id=$1 "
            "AND kind IN ('gold_pass','gold_fail','gold_overturned') AND detail ? 'project_id' "
            "ORDER BY created_at DESC LIMIT 1", worker_id)
        return UUID(v) if v else None

    async def _check_fresh_gold(self, worker_id: UUID, project_id: UUID | None) -> None:
        """Correction 6 (decisions.md #70): reinstating a trial_failed worker needs trial_size UNSEEN
        gold assets (tasks_gold_once: nobody sees a gold asset twice). Counted with the allocator's own
        rules, on every shard, BEFORE the worker row is locked."""
        from corpus.core.tasks.gold import GoldAllocator
        if project_id is None:
            raise InvalidPayload("this worker has no gold history to name a project: send project_id")
        project = await get_project(self.identity, project_id)
        unseen, need = await GoldAllocator(self.pools, self.router, self.cfg).trial_capacity(
            worker_id, project)
        if unseen < need:
            raise NotEnoughGold(
                f"reinstate needs {need} unseen gold assets for this worker in project "
                f"{project.name}; only {unseen} are left. Upload more gold first.")

    async def admin_set_status(self, admin_id: UUID, worker_id: UUID, idempotency_key: str,
                               req: WorkerStatusAction) -> tuple[dict[str, Any], bool]:
        """UI stage step 7 (decisions.md #68-#71). Returns ({from, to, saga_id, message, worker: view},
        replayed). One identity transaction: lock the worker row (then the saga rows, like sagas.py),
        write the `admin_override` fact (admin id, note, action, from, to: keyed on
        uuid5(LADDER_NS, "admin:{admin}:{key}") so a retried key is a replay) and the usual
        `status_change`, change the worker, start the recheck saga. After commit: drop the status
        cache and publish WorkerStatusChanged."""
        if admin_id == worker_id:
            raise WorkerNotAllowed("an admin cannot change their own worker status")
        note = req.note.strip()
        if not note:
            raise InvalidPayload("a note is required")
        action = req.action
        if req.clear_flag and action not in (WorkerAction.REINSTATE, WorkerAction.PROMOTE):
            raise InvalidPayload("clear_flag only goes with reinstate or promote")
        src = uuid.uuid5(LADDER_NS, f"admin:{admin_id}:{idempotency_key}")
        rh = self._req_hash(req)

        existing = await self.identity.fetchrow(
            "SELECT worker_id, detail FROM score_events WHERE source_event_id=$1 AND kind='admin_override'",
            src)
        if existing is not None:
            return await self._replay_action(existing, worker_id, rh), True

        pre = await self.identity.fetchrow("SELECT status FROM workers WHERE worker_id=$1", worker_id)
        if pre is None:
            raise NotFound(f"worker {worker_id}")
        gold_project: UUID | None = None
        if action == WorkerAction.REINSTATE and pre["status"] == WorkerStatus.TRIAL_FAILED:
            gold_project = req.project_id or await self._gold_project_of(worker_id)
            await self._check_fresh_gold(worker_id, gold_project)   # shard fan-out, outside the lock

        saga_kind = {WorkerAction.PROBATION: "probation_recheck",
                     WorkerAction.CUT_OFF: "cutoff_recheck"}.get(action)
        after: dict | None = None
        async with self.identity.acquire() as conn, conn.transaction():
            w = await conn.fetchrow("SELECT * FROM workers WHERE worker_id=$1 FOR UPDATE", worker_id)
            if w is None:
                raise NotFound(f"worker {worker_id}")
            # replay first: a retried success must not hit the version check (decisions.md #69)
            existing = await conn.fetchrow(
                "SELECT worker_id, detail FROM score_events WHERE source_event_id=$1 "
                "AND kind='admin_override'", src)
            if existing is not None:
                return await self._replay_action(existing, worker_id, rh), True
            if w["status_version"] != req.expected_status_version:
                raise InvalidState(f"the worker's status changed (version {w['status_version']}, you "
                                   f"saw {req.expected_status_version}): reload and try again")
            frm = WorkerStatus(w["status"])
            if action not in self.allowed_actions(frm):
                raise InvalidState(f"{action.value} is not possible for a {frm.value} worker "
                                   f"(allowed: {', '.join(a.value for a in self.allowed_actions(frm)) or 'none'})")
            if action == WorkerAction.REINSTATE and frm == WorkerStatus.TRIAL_FAILED \
                    and gold_project is None:
                raise InvalidPayload("this worker has no gold history to name a project: send project_id")
            if saga_kind is not None:
                active = await conn.fetchrow(
                    "SELECT saga_id FROM sagas WHERE worker_id=$1 AND kind=$2 "
                    "AND state IN ('running','waiting_results') FOR UPDATE", worker_id, saga_kind)
                if active is not None:
                    raise InvalidState(f"a {saga_kind.replace('_', ' ')} is already running for this "
                                       "worker: wait for it to finish")

            to, flagged, trial_reset = self._plan(action, frm, w, req.clear_flag)
            msg = self._message(action, frm, to, w["display_name"])
            new_version = w["status_version"] + 1
            started: UUID | None = None
            if saga_kind is not None:
                started = await self.start_saga(conn, worker_id, saga_kind, new_version)
            detail = {"action": action.value, "from": frm.value, "to": to.value,
                      "admin_id": str(admin_id), "note": note, "clear_flag": req.clear_flag,
                      "req_hash": rh, "message": msg, "trial_reset": trial_reset,
                      "status_version": new_version,
                      "saga_id": str(started) if started else None}
            if trial_reset:
                detail["project_id"] = str(gold_project)
            seq = await conn.fetchval(
                "INSERT INTO score_events (score_event_id, worker_id, source_event_id, kind, detail) "
                "VALUES ($1,$2,$3,'admin_override',$4) RETURNING seq", uuid.uuid4(), worker_id, src,
                detail)
            after = await self._set_status(
                conn, w, to, "admin_override", src, flagged=flagged,
                extra={"admin_id": str(admin_id), "action": action.value})
            if trial_reset:
                await conn.execute(
                    "UPDATE workers SET trial_passes=0, trial_reset_seq=$2, trial_reset_at=now() "
                    "WHERE worker_id=$1", worker_id, seq)
            row = await conn.fetchrow("SELECT * FROM workers WHERE worker_id=$1", worker_id)
        after["admin_id"] = admin_id
        await self._after_status_change(after)
        return {"from": frm, "to": to, "saga_id": started, "message": msg, "worker": _view(row)}, False

    async def _replay_action(self, existing: asyncpg.Record, worker_id: UUID, rh: str) -> dict[str, Any]:
        d = existing["detail"]
        d = json.loads(d) if isinstance(d, str) else d
        if existing["worker_id"] != worker_id or d.get("req_hash") != rh:
            raise IdempotencyConflict("this Idempotency-Key was used for a different request")
        w = await self.get_worker(worker_id)
        return {"from": WorkerStatus(d["from"]), "to": WorkerStatus(d["to"]),
                "saga_id": _u(d.get("saga_id")), "message": d.get("message", ""), "worker": w}

    @staticmethod
    def _plan(action: WorkerAction, frm: WorkerStatus, w: asyncpg.Record, clear_flag: bool
              ) -> tuple[WorkerStatus, bool | None, bool]:
        """(new status, new flagged value or None = unchanged, resets the trial)."""
        A, S = WorkerAction, WorkerStatus
        if action == A.PROBATION:
            return S.PROBATION, None, False
        if action == A.CUT_OFF:
            return S.CUT_OFF, None, False
        if action == A.PROMOTE:
            return S.REVIEWER, (False if clear_flag else None), False
        if action == A.DEMOTE:
            # flagged, so _promotable (which wants an unflagged worker) cannot undo it (decisions.md #71)
            return S.STANDARD, True, False
        if frm == S.TRIAL_FAILED:                       # reinstate
            return S.TRIAL, None, True
        if frm == S.CUT_OFF:
            # flagged: a reinstated worker must not be promoted again on the next passed check
            return S.STANDARD, (False if clear_flag else True), False
        return S.STANDARD, (False if clear_flag else None), False # flagged -> standard

    @staticmethod
    def _message(action: WorkerAction, frm: WorkerStatus, to: WorkerStatus, name: str) -> str:
        A = WorkerAction
        if action == A.PROBATION:
            return (f"{name} is on probation: every new label is reviewed and all past work is queued "
                    "for recheck.")
        if action == A.CUT_OFF:
            return f"{name} is cut off: no new work, and all of their past work is queued for recheck."
        if action == A.PROMOTE:
            return f"{name} is now a reviewer (the promotion thresholds were bypassed)."
        if action == A.DEMOTE:
            return f"{name} is a standard labeler again, flagged so they are not promoted automatically."
        if frm == WorkerStatus.TRIAL_FAILED:
            return (f"{name} starts a fresh trial: passes reset to 0, with gold items they have not seen. "
                    "The failed items stay on record.")
        if frm == WorkerStatus.CUT_OFF:
            return ("Reinstated as standard and flagged. Work that was already rejected stays rejected; "
                    "exclusions and reversals already applied stay; a recheck that is still running "
                    "is not cancelled.")
        return f"{name} is back to standard."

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
