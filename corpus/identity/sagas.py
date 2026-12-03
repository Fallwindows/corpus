"""Probation / cut-off recheck sagas (behavior.md §7).

Saga life cycle (row in identity `sagas`; every step is resumable after a crash):

  running, cursor phase "scan"   : one page per not-yet-done shard per step. Cursor per shard
                                   {"last_created_at", "last_label_id", "done"} ordered by
                                   (created_at, label_id). Each eligible task is queued in its own
                                   single-shard transaction (router.with_bucket + bucket_tx).
  running, cursor phase "verify" : cursorless verification pass over EVERY active shard, bracketed
                                   by two reads of routing_version. Repeats until a pass queues
                                   nothing new under an unchanged routing_version. The exact
                                   `queued` count is recomputed by that pass.
  waiting_results                : passed + failed (from ReviewRecorded / DisputeResolved, applied
                                   by the ladder) reach `queued`, then
                                   * probation_recheck → outcome gate (FINDING-200): wait until no
                                     probation-time label (created >= saga.created_at, non-gold)
                                     is still open (submitted / in_review / in_consensus /
                                     disputed) on any shard, and every such label that ended
                                     `rejected` has its check_fail/recheck_fail fact applied
                                     (closes the outbox→consumer lag). Then
                                     failed + tagged probation check_fails >=
                                     CUTOFF_MIN_ADDITIONAL_BAD → cut_off (+ cutoff_recheck saga)
                                     else flagged.
                                   * cutoff_recheck → one more cursorless pass (catches work that
                                     left review/consensus/dispute as `approved`); done when it
                                     finds nothing under an unchanged routing_version.
  done

Recheck task ids are deterministic: uuid5(saga_id, parent_task_id). That gives
  * exactly-once queuing per (saga, task) (guard: parent state 'approved' AND that id absent; the
    parent's row lock taken by the UPDATE serialises concurrent sagas/processes), and
  * an exact, crash-proof `queued` count (recomputed from the shards in every verify pass).
Gold (trial) labels are never rechecked (ruling #11).
Probation scans are bounded to labels created at or before `not_before` (status change + 2×TTL);
later labels of a probation worker are all reviewed on submit (§4), so they need no recheck and
the verify pass converges even while the worker keeps labeling. Cut-off scans are unbounded.

Concurrency: a step holds `FOR UPDATE SKIP LOCKED` on its saga row, so two processes never step
the same saga at once. Lock order is workers → sagas (the probation outcome locks the worker first).
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

import asyncpg

from corpus.common.config import CUTOFF_MIN_ADDITIONAL_BAD
from corpus.common.db import bucket_tx
from corpus.common.ids import task_ref
from corpus.common.outbox import emit
from corpus.contracts.interfaces import WorkerStatus

if TYPE_CHECKING:
    from corpus.identity.ladder import PgLadder

log = logging.getLogger(__name__)

RECHECK_PRIORITY_BOOST = 20
_ACTIVE = ("running", "waiting_results")


def recheck_task_id(saga_id: UUID, parent_task_id: UUID) -> UUID:
    return uuid.uuid5(saga_id, str(parent_task_id))


# Probation-time labels (ruling #10) whose outcome is not yet known to the ladder: still under
# review / consensus / dispute, or rejected (the ladder must have applied that rejection's fact).
# A task approved through `accept_correction` (decisions.md #53) is a confirmed rejection of the
# labeler's label too: reported as 'rejected' so the outcome waits for its check_fail fact.
_PROBATION_OPEN_SQL = """
SELECT t.task_id, CASE WHEN t.state = 'approved' THEN 'rejected' ELSE t.state END AS state
  FROM label_versions lv JOIN tasks t ON t.task_id = lv.task_id
 WHERE lv.worker_id = $1
   AND t.kind <> 'gold'
   AND lv.created_at >= $2
   AND (t.state IN ('submitted','in_review','in_consensus','disputed','rejected')
        OR (t.state = 'approved' AND EXISTS (SELECT 1 FROM disputes d WHERE d.task_id = t.task_id
                                            AND d.resolution = 'accept_correction')))
"""

_LABELS_SQL = """
SELECT lv.label_id, lv.task_id, lv.bucket, lv.created_at, t.state,
       ARRAY(SELECT r.task_id FROM tasks r
              WHERE r.parent_task_id = t.task_id AND r.kind = 'recheck') AS rechecks
  FROM label_versions lv JOIN tasks t ON t.task_id = lv.task_id
 WHERE lv.worker_id = $1
   AND t.kind <> 'gold'
   AND ($2::timestamptz IS NULL OR lv.created_at <= $2)
"""


class SagaRunner:
    def __init__(self, ladder: "PgLadder", page_size: int = 200):
        self.ladder = ladder
        self.page_size = page_size
        # Test hook: awaited between the scan and the closing routing_version read of a verify pass.
        self.verify_hook = None

    @property
    def identity(self) -> asyncpg.Pool:
        return self.ladder.identity

    # ------------------------------------------------------------------ driver

    async def run_once(self) -> int:
        rows = await self.identity.fetch(
            "SELECT saga_id, kind, state FROM sagas WHERE state = ANY($1::text[]) "
            "AND not_before <= now() ORDER BY created_at", list(_ACTIVE))
        steps = 0
        first_err: BaseException | None = None
        for r in rows:
            try:
                steps += await self.step(r["saga_id"])
            except Exception as e:  # one broken saga must not stall the others
                log.exception("saga %s step failed", r["saga_id"])
                first_err = first_err or e
        if first_err is not None and steps == 0:
            raise first_err
        return steps

    async def step(self, saga_id: UUID) -> int:
        s = await self.identity.fetchrow("SELECT * FROM sagas WHERE saga_id=$1", saga_id)
        if s is None or s["state"] not in _ACTIVE:
            return 0
        if s["state"] == "running":
            return await self._step_running(saga_id)
        if s["passed"] + s["failed"] < s["queued"]:
            return 0  # still waiting for decisions
        if s["kind"] == "probation_recheck":
            return await self._probation_outcome(saga_id)
        return await self._cutoff_final(saga_id)

    # ------------------------------------------------------------------ running

    async def _step_running(self, saga_id: UUID) -> int:
        async with self.identity.acquire() as conn, conn.transaction():
            s = await conn.fetchrow(
                "SELECT * FROM sagas WHERE saga_id=$1 AND state='running' "
                "AND not_before <= now() FOR UPDATE SKIP LOCKED", saga_id)
            if s is None:
                return 0
            cursor: dict[str, Any] = dict(s["cursor"] or {})
            await self.ladder.pools.reload_shards()
            if cursor.get("_phase") != "verify":
                n = await self._scan_page(s, cursor)
                await conn.execute(
                    "UPDATE sagas SET cursor=$2, queued = queued + $3, updated_at=now() "
                    "WHERE saga_id=$1", saga_id, cursor, n)
                return 1
            new, changed, exact, rv = await self.verify_pass(s)
            cursor["_verify_passes"] = cursor.get("_verify_passes", 0) + 1
            if new == 0 and not changed:
                cursor["_verified_rv"] = rv
                await conn.execute(
                    "UPDATE sagas SET state='waiting_results', cursor=$2, queued=$3, updated_at=now()"
                    " WHERE saga_id=$1", saga_id, cursor, exact)
            else:
                await conn.execute(
                    "UPDATE sagas SET cursor=$2, queued=$3, updated_at=now() WHERE saga_id=$1",
                    saga_id, cursor, exact)
            return 1

    def _bound(self, s: asyncpg.Record) -> datetime | None:
        return s["not_before"] if s["kind"] == "probation_recheck" else None

    async def _scan_page(self, s: asyncpg.Record, cursor: dict[str, Any]) -> int:
        """One page on every shard whose cursor is not done. Mutates `cursor`. Returns #queued."""
        pools = self.ladder.pools
        queued = 0
        all_done = True
        for sid in pools.shard_ids():
            c = dict(cursor.get(sid) or {})
            if c.get("done"):
                continue
            pool = await pools.shard(sid)
            if c.get("last_created_at"):
                rows = await pool.fetch(
                    _LABELS_SQL + " AND (lv.created_at, lv.label_id) > ($3::timestamptz, $4::uuid)"
                    " ORDER BY lv.created_at, lv.label_id LIMIT $5",
                    s["worker_id"], self._bound(s), datetime.fromisoformat(c["last_created_at"]),
                    UUID(c["last_label_id"]), self.page_size)
            else:
                rows = await pool.fetch(
                    _LABELS_SQL + " ORDER BY lv.created_at, lv.label_id LIMIT $3",
                    s["worker_id"], self._bound(s), self.page_size)
            for r in rows:
                if r["state"] == "approved" and \
                        recheck_task_id(s["saga_id"], r["task_id"]) not in r["rechecks"]:
                    queued += await self.queue_recheck(s["saga_id"], s["worker_id"],
                                                       r["task_id"], r["bucket"])
            if rows:
                c["last_created_at"] = rows[-1]["created_at"].isoformat()
                c["last_label_id"] = str(rows[-1]["label_id"])
            if len(rows) < self.page_size:
                c["done"] = True
            else:
                all_done = False
            cursor[sid] = c
        if all_done:
            cursor["_phase"] = "verify"
        return queued

    async def verify_pass(self, s: asyncpg.Record) -> tuple[int, bool, int, int]:
        """Cursorless pass over every active shard. Returns
        (newly queued, routing_version changed during the pass, exact saga queued count, rv)."""
        pools = self.ladder.pools
        rv1 = await self._routing_version()
        await pools.reload_shards()
        new = 0
        exact: set[UUID] = set()
        for sid in pools.shard_ids():
            pool = await pools.shard(sid)
            rows = await pool.fetch(_LABELS_SQL, s["worker_id"], self._bound(s))
            for r in rows:
                rid = recheck_task_id(s["saga_id"], r["task_id"])
                if rid in r["rechecks"]:
                    exact.add(rid)
                elif r["state"] == "approved":
                    if await self.queue_recheck(s["saga_id"], s["worker_id"], r["task_id"],
                                                r["bucket"]):
                        new += 1
                        exact.add(rid)
        if self.verify_hook is not None:
            await self.verify_hook(s)
        rv2 = await self._routing_version()
        return new, rv1 != rv2, len(exact), rv2

    async def _routing_version(self) -> int:
        return await self.identity.fetchval("SELECT version FROM routing_version WHERE id=1")

    # ------------------------------------------------------------------ queue one recheck

    async def queue_recheck(self, saga_id: UUID, worker_id: UUID, task_id: UUID,
                            bucket: int) -> bool:
        """Single-shard transaction on the bucket's owner: task approved → recheck_pending, new
        recheck task, outbox TaskCreated + RecheckQueued. False if not eligible (anymore)."""
        rid = recheck_task_id(saga_id, task_id)

        async def fn(pool: asyncpg.Pool, shard_id: str) -> bool:
            async with bucket_tx(pool, bucket) as conn:
                # The UPDATE's row lock is the concurrency guard: a racing transaction re-evaluates
                # `state='approved'` after we commit and matches nothing.
                p = await conn.fetchrow(
                    "UPDATE tasks SET state='recheck_pending' "
                    " WHERE task_id=$1 AND bucket=$2 AND state='approved' AND kind <> 'gold' "
                    "   AND NOT EXISTS (SELECT 1 FROM tasks WHERE task_id=$3) "
                    # #53: approved with an accepted correction = the labeler's label is already
                    # judged bad and the export uses the correction: nothing left to recheck.
                    "   AND NOT EXISTS (SELECT 1 FROM disputes d WHERE d.task_id=$1 "
                    "                   AND d.resolution='accept_correction') "
                    "RETURNING asset_id, project_id, priority", task_id, bucket, rid)
                if p is None:
                    return False
                await conn.execute(
                    "INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, "
                    " parent_task_id, excluded_workers, priority) "
                    "VALUES ($1,$2,$3,$4,'recheck','queued',$5,$6,$7)",
                    rid, bucket, p["asset_id"], p["project_id"], task_id, [worker_id],
                    p["priority"] + RECHECK_PRIORITY_BOOST)
                await emit(conn, bucket=bucket, event_type="TaskCreated", aggregate_id=rid,
                           payload={"task_id": rid, "task_ref": task_ref(bucket, rid),
                                    "kind": "recheck", "project_id": p["project_id"],
                                    "asset_id": p["asset_id"], "parent_task_id": task_id})
                await emit(conn, bucket=bucket, event_type="RecheckQueued", aggregate_id=rid,
                           payload={"saga_id": saga_id, "worker_id": worker_id,
                                    "task_id": task_id, "recheck_task_id": rid})
                return True

        return await self.ladder.router.with_bucket(bucket, fn)

    # ------------------------------------------------------------------ outcomes

    async def probation_open_labels(self, s: asyncpg.Record) -> tuple[bool, list[UUID]]:
        """Fan out over every active shard for the worker's probation-time labels (created at or
        after the saga started, i.e. the status change to probation — the same threshold the
        ladder uses to tag check_fails). Returns (settled, rejected_task_ids): settled is False
        while any such label is still submitted / in_review / in_consensus / disputed, or when a
        bucket moved during the pass (routing_version changed → we may have missed rows)."""
        pools = self.ladder.pools
        rv1 = await self._routing_version()
        await pools.reload_shards()
        rejected: list[UUID] = []
        open_ = 0
        for sid in pools.shard_ids():
            pool = await pools.shard(sid)
            for r in await pool.fetch(_PROBATION_OPEN_SQL, s["worker_id"], s["created_at"]):
                if r["state"] == "rejected":
                    rejected.append(r["task_id"])
                else:
                    open_ += 1
        rv2 = await self._routing_version()
        if open_ or rv1 != rv2:
            log.debug("probation saga %s: %d probation-time label(s) still open (rv %s→%s); "
                      "outcome deferred", s["saga_id"], open_, rv1, rv2)
            return False, rejected
        return True, rejected

    async def _probation_outcome(self, saga_id: UUID) -> int:
        after = None
        pre = await self.identity.fetchrow("SELECT * FROM sagas WHERE saga_id=$1", saga_id)
        if pre is None or pre["state"] != "waiting_results":
            return 0
        # FINDING-200: every probation-time label is reviewed (§4) and its confirmed rejection is
        # an "additional bad" (ruling #10). Decide only once none of them can still turn bad.
        # Done outside the identity transaction so the worker row lock is not held across shards.
        settled, rejected = await self.probation_open_labels(pre)
        if not settled:
            return 0
        async with self.identity.acquire() as conn, conn.transaction():
            wid = await conn.fetchval("SELECT worker_id FROM sagas WHERE saga_id=$1", saga_id)
            w = await conn.fetchrow("SELECT * FROM workers WHERE worker_id=$1 FOR UPDATE", wid)
            s = await conn.fetchrow(
                "SELECT * FROM sagas WHERE saga_id=$1 FOR UPDATE SKIP LOCKED", saga_id)
            if s is None or s["state"] != "waiting_results" or s["passed"] + s["failed"] < s["queued"]:
                return 0
            # A probation-time label already `rejected` on its shard whose DisputeResolved the
            # ladder has not consumed yet (outbox → consumer lag): wait for that fact. Checked
            # under the worker lock, which every ladder fact for this worker also takes.
            unapplied = await conn.fetchval(
                "SELECT count(*) FROM unnest($2::uuid[]) AS r(task_id) WHERE NOT EXISTS ("
                " SELECT 1 FROM score_events e WHERE e.worker_id=$1 AND e.task_id=r.task_id"
                " AND e.kind IN ('check_fail','recheck_fail'))", wid, rejected)
            if unapplied:
                log.debug("probation saga %s: %d rejection fact(s) not yet applied; outcome "
                          "deferred", saga_id, unapplied)
                return 0
            # Ruling #10: additional bad = confirmed recheck failures + confirmed rejections of
            # labels submitted while on probation (check_fail facts tagged with this saga).
            probation_bad = await conn.fetchval(
                "SELECT count(*) FROM score_events WHERE worker_id=$1 AND kind='check_fail' "
                "AND detail->>'probation_saga' = $2", wid, str(saga_id))
            additional_bad = s["failed"] + probation_bad
            await conn.execute("UPDATE sagas SET state='done', updated_at=now() WHERE saga_id=$1",
                               saga_id)
            if w["status"] == WorkerStatus.PROBATION:
                src = uuid.uuid5(saga_id, "outcome")
                if additional_bad >= CUTOFF_MIN_ADDITIONAL_BAD:
                    after = await self.ladder._set_status(
                        conn, w, WorkerStatus.CUT_OFF, "probation_multiple_bad", src)
                    await self.ladder.start_saga(conn, wid, "cutoff_recheck",
                                                 after["status_version"])
                else:
                    after = await self.ladder._set_status(
                        conn, w, WorkerStatus.FLAGGED, "probation_clean", src, flagged=True)
            else:
                log.warning("probation saga %s done but worker %s is %s; no status change",
                            saga_id, wid, w["status"])
        if after is not None:
            await self.ladder._after_status_change(after)
        return 1

    async def _cutoff_final(self, saga_id: UUID) -> int:
        async with self.identity.acquire() as conn, conn.transaction():
            s = await conn.fetchrow(
                "SELECT * FROM sagas WHERE saga_id=$1 AND state='waiting_results' "
                "FOR UPDATE SKIP LOCKED", saga_id)
            if s is None or s["passed"] + s["failed"] < s["queued"]:
                return 0
            new, changed, exact, rv = await self.verify_pass(s)
            cursor = dict(s["cursor"] or {})
            cursor["_final_passes"] = cursor.get("_final_passes", 0) + 1
            if new == 0 and not changed:
                cursor["_final_rv"] = rv
                await conn.execute(
                    "UPDATE sagas SET state='done', cursor=$2, queued=$3, updated_at=now() "
                    "WHERE saga_id=$1", saga_id, cursor, exact)
            else:
                await conn.execute(
                    "UPDATE sagas SET cursor=$2, queued=$3, updated_at=now() WHERE saga_id=$1",
                    saga_id, cursor, exact)
            return 1
