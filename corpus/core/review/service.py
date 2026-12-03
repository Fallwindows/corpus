"""Review / recheck decisions (behavior.md §5) and admin dispute resolution (§6).

Transaction shape for both mutating calls (one shard transaction via `router.with_bucket` +
`bucket_tx`, wrapped by `idem.run_idempotent`):

    ownership check (bucket_tx) -> idempotency lookup -> lock target row FOR UPDATE
    -> idempotency lookup AGAIN -> permission / state / lease checks -> effects + outbox
    -> idempotency store -> commit

The second lookup (after the row lock) makes a concurrent request with the SAME key replay the
first one's response instead of failing with INVALID_STATE when it finally gets the lock.
"""
from __future__ import annotations

import uuid
from typing import Any
from uuid import UUID

import asyncpg

from corpus.common import idem
from corpus.common.config import STATUS_CACHE_TTL_S, Settings, settings as default_settings
from corpus.common.db import Pools, bucket_read, bucket_tx
from corpus.common.errors import (
    InvalidPayload, InvalidState, LeaseExpired, LeaseMismatch, NotFound, WorkerNotAllowed,
)
from corpus.common.projects import get_project
from corpus.common.status_guard import StatusGuard, rerun_on_status_change
from corpus.common.ids import card_ref as mk_card_ref, dispute_ref as mk_dispute_ref, parse_dispute_ref, parse_task_ref, task_ref as mk_task_ref
from corpus.common.outbox import emit
from corpus.contracts.interfaces import (
    DisputeKind, DisputeView, PreviewFixRequest, PreviewFixResult, ProjectConfig,
    Resolution, ResolveRequest, ResolveResult, ReviewDecision, ReviewRequest, ReviewResult, Router,
    StatusCache, TaskState, WorkerStatus,
)
from corpus.core.review.fix import score_correction, score_fix

REVIEW_KINDS = ("review", "recheck")
# The parent state a review/recheck task expects to find (behavior.md §5).
_PARENT_STATE = {"review": "in_review", "recheck": "recheck_pending"}


def _parse_task(ref: str) -> tuple[int, UUID]:
    try:
        return parse_task_ref(ref)
    except ValueError as e:
        raise NotFound(f"task {ref!r}") from e


def _parse_dispute(ref: str) -> tuple[int, UUID]:
    try:
        return parse_dispute_ref(ref)
    except ValueError as e:
        raise NotFound(f"dispute {ref!r}") from e


async def _ledger_insert(conn: asyncpg.Connection, bucket: int, task_id: UUID, worker_id: UUID,
                         entry_type: str) -> UUID | None:
    """Append a work_ledger row; returns entry_id, or None if one of that type already exists."""
    return await conn.fetchval(
        "INSERT INTO work_ledger (entry_id, bucket, task_id, worker_id, entry_type) "
        "VALUES ($1,$2,$3,$4,$5) ON CONFLICT (task_id, entry_type) DO NOTHING RETURNING entry_id",
        uuid.uuid4(), bucket, task_id, worker_id, entry_type)


async def _exclude(conn: asyncpg.Connection, bucket: int, label_id: UUID, reason: str) -> bool:
    r = await conn.fetchval(
        "INSERT INTO export_exclusions (label_id, bucket, reason) VALUES ($1,$2,$3) "
        "ON CONFLICT (label_id) DO NOTHING RETURNING label_id", label_id, bucket, reason)
    return r is not None


async def _reverse_if_paid(conn: asyncpg.Connection, bucket: int, task_id: UUID, worker_id: UUID,
                           reason: str) -> None:
    """If an 'approved' ledger row exists for the task and no reversal yet, append the reversal and
    emit WorkReversed."""
    paid = await conn.fetchval(
        "SELECT 1 FROM work_ledger WHERE task_id=$1 AND entry_type='approved'", task_id)
    if not paid:
        return
    entry = await _ledger_insert(conn, bucket, task_id, worker_id, "reversal")
    if entry is not None:
        await emit(conn, bucket=bucket, event_type="WorkReversed", aggregate_id=task_id,
                   payload={"task_id": task_id, "worker_id": worker_id, "entry_id": entry,
                            "reason": reason})


def _request_hash(op: str, ref: str, key: str, body: dict[str, Any]) -> str:
    """Mirror of PgTaskEngine._request_hash (FINDING-205): unencodable input → INVALID_PAYLOAD."""
    if not key or len(key) > 255 or "\x00" in key:
        raise InvalidPayload("Idempotency-Key must be 1..255 chars without NUL")
    try:
        return idem.request_hash(op, ref, body)
    except (TypeError, ValueError) as e:   # e.g. integers beyond 64 bits
        raise InvalidPayload(f"request not encodable: {e}") from e


def _check_text(value: str | None, field: str) -> None:
    """Postgres text cannot hold NUL (FINDING-205): reject up front instead of a 500."""
    if value is not None and "\x00" in value:
        raise InvalidPayload(f"NUL character not allowed in {field}")


def _translate_db_error(e: Exception) -> Exception:
    if isinstance(e, asyncpg.CheckViolationError) and "reviews" in str(e.table_name or ""):
        return WorkerNotAllowed("reviewer may not review their own work")
    if isinstance(e, asyncpg.exceptions.NoDataFoundError):  # P0002: illegal transition
        return InvalidState(str(e))
    return e


# =====================================================================================
# ReviewService
# =====================================================================================


class PgReviewService:
    """`ReviewService` (behavior.md §5)."""

    def __init__(self, pools: Pools, router: Router, status_cache: StatusCache,
                 settings: Settings | None = None):
        self.pools = pools
        self.router = router
        self.status_cache = status_cache
        self.settings = settings or default_settings()
        # FINDING-201: a status read older than this at commit time is re-read (behavior.md §2).
        self.status_max_age_s: float = STATUS_CACHE_TTL_S

    async def decide(self, reviewer_id: UUID, task_ref: str, idempotency_key: str,
                     req: ReviewRequest) -> tuple[ReviewResult, bool]:
        bucket, task_id = _parse_task(task_ref)
        body = req.model_dump(mode="json")
        rh = _request_hash("review", task_ref, idempotency_key, body)
        # FINDING-205: same guards as the task engine's submit/release.
        if not -2**63 <= req.lease_token < 2**63:
            raise LeaseMismatch("lease token out of range")
        _check_text(req.reason, "reason")
        _check_review_shape(req)
        # FINDING-201: the status (Redis, else identity) is read at the start of EVERY attempt —
        # outside the DB transaction — so WRONG_SHARD retries re-check it, and confirmed (re-read if
        # older than TTL) right before commit. Enforced only when not replaying.
        guard = StatusGuard(self.status_cache, reviewer_id, self.status_max_age_s)

        async def attempt(pool: asyncpg.Pool) -> tuple[ReviewResult, bool]:
            await guard.read()
            try:
                async with bucket_tx(pool, bucket) as conn:
                    return await self._decide_tx(conn, bucket, task_id, task_ref, reviewer_id,
                                                 guard, idempotency_key, rh, req)
            except (asyncpg.CheckViolationError, asyncpg.exceptions.NoDataFoundError) as e:
                raise _translate_db_error(e) from e

        async def in_shard(pool: asyncpg.Pool, shard_id: str) -> tuple[ReviewResult, bool]:
            return await rerun_on_status_change(lambda: attempt(pool), "review decide")

        return await idem.run_idempotent(lambda: self.router.with_bucket(bucket, in_shard))

    async def _decide_tx(self, conn: asyncpg.Connection, bucket: int, task_id: UUID, ref: str,
                         reviewer_id: UUID, guard: StatusGuard, key: str, rh: str,
                         req: ReviewRequest) -> tuple[ReviewResult, bool]:
        status = guard.status
        replay = await idem.lookup(conn, reviewer_id, key, rh, bucket=bucket)
        if replay is not None:
            return ReviewResult.model_validate(replay), True

        task = await conn.fetchrow(
            "SELECT task_id, kind, state, parent_task_id, lease_version, leased_by, excluded_workers, "
            "       lease_expires_at < now() AS expired "
            "FROM tasks WHERE task_id=$1 AND bucket=$2 FOR UPDATE", task_id, bucket)
        if task is None:
            raise NotFound(f"task {ref}")
        # Re-check after the lock: a concurrent same-key request may have just committed.
        replay = await idem.lookup(conn, reviewer_id, key, rh, bucket=bucket)
        if replay is not None:
            return ReviewResult.model_validate(replay), True

        if WorkerStatus(status) != WorkerStatus.REVIEWER:
            raise WorkerNotAllowed("only workers with status 'reviewer' may decide reviews")
        _check_review_lease(task, ref, reviewer_id, req.lease_token)

        is_recheck = task["kind"] == "recheck"
        parent_id: UUID = task["parent_task_id"]
        parent = await conn.fetchrow(
            "SELECT task_id, kind, state, asset_id, project_id FROM tasks WHERE task_id=$1 FOR UPDATE",
            parent_id)
        if parent is None or parent["state"] != _PARENT_STATE[task["kind"]]:
            raise InvalidState(
                f"reviewed task is {parent['state'] if parent else 'missing'}, "
                f"expected {_PARENT_STATE[task['kind']]}")
        label = await conn.fetchrow(
            "SELECT label_id, worker_id, payload, schema_id, schema_version FROM label_versions "
            "WHERE task_id=$1", parent_id)
        if label is None:
            raise InvalidState("reviewed task has no label")
        labeler_id: UUID = label["worker_id"]
        if labeler_id == reviewer_id:  # DB CHECK on reviews backs this up
            raise WorkerNotAllowed("reviewer may not review their own work")

        # decisions.md #52 / #47: a fix is scored against the label; on single-choice
        # classification a reject names the correct class (stored as the correction).
        decision = ReviewDecision(req.decision)
        outcome: str | None = None
        severity: str | None = None
        score: float | None = None
        if decision == ReviewDecision.FIX:
            project = await self._project(parent["project_id"], required=True)
            severity, score = score_fix(project, label["payload"], req.corrected_payload)
            outcome = "approve" if severity == "minor" else "reject"
        elif decision == ReviewDecision.REJECT and \
                (label["schema_id"], label["schema_version"]) == ("classify", 1):
            project = await self._project(parent["project_id"], required=False)
            if req.corrected_payload is not None:
                if project is None:
                    raise InvalidState("the reviewed task's project is missing")
                score, agreed = score_correction(project, label["payload"], req.corrected_payload)
                if agreed:
                    raise InvalidPayload("the corrected class is the label's own class: approve "
                                         "it, or name a different class")
            elif project is not None and project.classes:
                raise InvalidPayload("a reject on a single-choice classification project must "
                                     "name the correct class (corrected_payload {\"cls\": ...})")
        elif req.corrected_payload is not None:
            raise InvalidPayload("corrected_payload is only sent with decision 'fix' (or a reject "
                                 "on a single-choice classification project)")
        effective = outcome or decision.value     # the path the label takes: approve | reject

        review_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO reviews (review_id, review_task_id, reviewed_task_id, label_id, bucket, "
            "reviewer_id, labeler_id, decision, reason, is_recheck, idempotency_key, outcome) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)",
            review_id, task_id, parent_id, label["label_id"], bucket, reviewer_id, labeler_id,
            decision.value, req.reason, is_recheck, key, outcome)
        correction_id: UUID | None = None
        if req.corrected_payload is not None:
            correction_id = uuid.uuid4()
            await conn.execute(
                "INSERT INTO label_corrections (correction_id, bucket, task_id, label_id, "
                "review_id, reviewer_id, payload, score) VALUES ($1,$2,$3,$4,$5,$6,$7,$8)",
                correction_id, bucket, parent_id, label["label_id"], review_id, reviewer_id,
                req.corrected_payload, float(score if score is not None else 0.0))
        # The review task's own state only records completion; the decision lives in `reviews`.
        await conn.execute(
            "UPDATE tasks SET state='submitted', leased_by=NULL, lease_expires_at=NULL WHERE task_id=$1",
            task_id)
        await conn.execute("UPDATE tasks SET state='approved' WHERE task_id=$1", task_id)

        await emit(conn, bucket=bucket, event_type="ReviewRecorded", aggregate_id=parent_id, payload={
            "review_id": review_id, "review_task_id": task_id, "reviewed_task_id": parent_id,
            "label_id": label["label_id"], "reviewer_id": reviewer_id, "labeler_id": labeler_id,
            "decision": decision.value, "is_recheck": is_recheck, "outcome": outcome,
            "correction_id": correction_id})
        if correction_id is not None:
            await emit(conn, bucket=bucket, event_type="LabelCorrected", aggregate_id=parent_id,
                       payload={"correction_id": correction_id, "review_id": review_id,
                                "task_id": parent_id, "label_id": label["label_id"],
                                "reviewer_id": reviewer_id, "labeler_id": labeler_id,
                                "score": float(score if score is not None else 0.0),
                                "severity": severity or "major", "is_recheck": is_recheck})

        d_ref: str | None = None
        if effective == "approve":
            new_state = TaskState.APPROVED
            await conn.execute("UPDATE tasks SET state='approved' WHERE task_id=$1", parent_id)
            if not is_recheck and parent["kind"] in ("label", "double_label"):
                entry = await _ledger_insert(conn, bucket, parent_id, labeler_id, "approved")
                if entry is not None:
                    await emit(conn, bucket=bucket, event_type="WorkApproved", aggregate_id=parent_id,
                               payload={"task_id": parent_id, "worker_id": labeler_id, "entry_id": entry})
        else:
            new_state = TaskState.DISPUTED
            kind = DisputeKind.RECHECK_FAILED if is_recheck else DisputeKind.REVIEW_REJECTED
            await conn.execute("UPDATE tasks SET state='disputed' WHERE task_id=$1", parent_id)
            dispute_id = uuid.uuid4()
            await conn.execute(
                "INSERT INTO disputes (dispute_id, bucket, asset_id, task_id, kind, ref_id, project_id) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7)",
                dispute_id, bucket, parent["asset_id"], parent_id, kind.value, review_id,
                parent["project_id"])
            d_ref = mk_dispute_ref(bucket, dispute_id)
            if is_recheck:
                # Bad label found on re-review: pull it from exports and claw back pay immediately.
                await _exclude(conn, bucket, label["label_id"], "recheck_failed")
                await _reverse_if_paid(conn, bucket, parent_id, labeler_id, "recheck_failed")
            await emit(conn, bucket=bucket, event_type="DisputeOpened", aggregate_id=dispute_id, payload={
                "dispute_id": dispute_id, "dispute_ref": d_ref, "task_id": parent_id, "kind": kind.value,
                "ref_id": review_id, "labeler_id": labeler_id, "asset_id": parent["asset_id"]})

        result = ReviewResult(review_id=review_id, task_ref=ref,
                              reviewed_task_ref=mk_task_ref(bucket, parent_id),
                              reviewed_task_state=new_state, dispute_ref=d_ref,
                              correction_id=correction_id, severity=severity, score=score)
        await guard.confirm()   # FINDING-201: bound read → commit staleness to TTL
        await idem.store(conn, reviewer_id, key, bucket, "review", rh, result.model_dump(mode="json"))
        return result, False


    async def _project(self, project_id: UUID, *, required: bool) -> ProjectConfig | None:
        assert self.pools.identity is not None
        try:
            return await get_project(self.pools.identity, project_id)
        except NotFound:
            if required:
                raise InvalidState(f"project {project_id} of the reviewed task is missing") from None
            return None

    # ------------------------------------------------------------------ preview-fix
    async def preview_fix(self, reviewer_id: UUID, task_ref: str,
                          req: PreviewFixRequest) -> PreviewFixResult:
        """Read-only (decisions.md #52): the severity `decide(fix)` would give this correction
        right now. Same lease checks as decide; no idempotency key, nothing written."""
        bucket, task_id = _parse_task(task_ref)
        if not -2**63 <= req.lease_token < 2**63:
            raise LeaseMismatch("lease token out of range")
        status = (await self.status_cache.get(reviewer_id)).status
        if WorkerStatus(status) != WorkerStatus.REVIEWER:
            raise WorkerNotAllowed("only workers with status 'reviewer' may decide reviews")

        async def read(pool: asyncpg.Pool, shard_id: str):
            async with bucket_read(pool, bucket) as conn:
                task = await conn.fetchrow(
                    "SELECT task_id, kind, state, parent_task_id, project_id, lease_version, "
                    "       leased_by, excluded_workers, lease_expires_at < now() AS expired "
                    "FROM tasks WHERE task_id=$1 AND bucket=$2", task_id, bucket)
                if task is None:
                    raise NotFound(f"task {task_ref}")
                _check_review_lease(task, task_ref, reviewer_id, req.lease_token)
                payload = await conn.fetchval(
                    "SELECT payload FROM label_versions WHERE task_id=$1", task["parent_task_id"])
                if payload is None:
                    raise InvalidState("reviewed task has no label")
                return task["project_id"], payload

        project_id, original = await self.router.with_bucket(bucket, read)
        project = await self._project(project_id, required=True)
        severity, score = score_fix(project, original, req.corrected_payload)
        return PreviewFixResult(severity=severity, score=score)


def _check_review_shape(req: ReviewRequest) -> None:
    d = ReviewDecision(req.decision)
    if d == ReviewDecision.FIX and req.corrected_payload is None:
        raise InvalidPayload("decision 'fix' needs corrected_payload")
    if d == ReviewDecision.APPROVE and req.corrected_payload is not None:
        raise InvalidPayload("decision 'approve' takes no corrected_payload")


def _check_review_lease(task: asyncpg.Record, ref: str, reviewer_id: UUID, token: int) -> None:
    if task["kind"] not in REVIEW_KINDS:
        raise InvalidState(f"task {ref} is not a review/recheck task")
    if task["state"] != "leased":
        raise InvalidState(f"task {ref} is {task['state']}, not leased")
    if task["leased_by"] != reviewer_id or task["lease_version"] != token:
        raise LeaseMismatch(f"lease token does not match task {ref}")
    if task["expired"]:
        raise LeaseExpired(f"lease on task {ref} has expired")
    if reviewer_id in (task["excluded_workers"] or []):
        raise WorkerNotAllowed("worker is excluded from this task")


async def apply_resolution(conn: asyncpg.Connection, bucket: int, dispute_id: UUID, ref: str,
                           admin_id: UUID, resolution: Resolution, note: str | None,
                           gold_wrong: bool, meta: dict[str, Any] | None = None) -> ResolveResult:
    """Resolve ONE open dispute inside the caller's bucket transaction (behavior.md §6). The single
    implementation behind POST /disputes/{ref}/resolve AND the decision cards (one call per dispute
    of the card, same transaction: decisions.md #57). `meta` carries the Rapid Resolve bookkeeping
    (choice, card_ref, decision_ms, mode, reasons, suggestion_shown, suggestion_accepted, features,
    bulk_id). Raises NotFound / InvalidState / InvalidPayload / WorkerNotAllowed (the admin is the
    labeler or the reviewer of the disputed work: checker clause I4)."""
    meta = meta or {}
    d = await conn.fetchrow(
        "SELECT dispute_id, task_id, kind, state, ref_id, project_id FROM disputes "
        "WHERE dispute_id=$1 AND bucket=$2 FOR UPDATE", dispute_id, bucket)
    if d is None:
        raise NotFound(f"dispute {ref}")
    if d["state"] != "open":
        raise InvalidState(f"dispute {ref} is already {d['state']}")
    if gold_wrong and (resolution != Resolution.APPROVE
                       or d["kind"] != DisputeKind.GOLD_FAILED.value):
        raise InvalidPayload("gold_wrong is only valid with resolution 'approve' on a "
                             "gold_failed dispute")
    # The review behind a review/recheck dispute (ref_id = review_id) and its correction.
    reviewer_id: UUID | None = None
    correction_id: UUID | None = None
    if d["kind"] in (DisputeKind.REVIEW_REJECTED.value, DisputeKind.RECHECK_FAILED.value) \
            and d["ref_id"] is not None:
        rv = await conn.fetchrow(
            "SELECT r.reviewer_id, c.correction_id FROM reviews r LEFT JOIN label_corrections c "
            "ON c.review_id = r.review_id WHERE r.review_id=$1", d["ref_id"])
        if rv is not None:
            reviewer_id, correction_id = rv["reviewer_id"], rv["correction_id"]
    if resolution == Resolution.ACCEPT_CORRECTION and correction_id is None:
        raise InvalidPayload("accept_correction needs a dispute that carries a reviewer's "
                             "correction (a major fix)")
    task_id: UUID = d["task_id"]
    task = await conn.fetchrow(
        "SELECT task_id, kind, state, asset_id FROM tasks WHERE task_id=$1 FOR UPDATE", task_id)
    if task is None or task["state"] != "disputed":
        raise InvalidState(f"disputed task is {task['state'] if task else 'missing'}")
    label = await conn.fetchrow(
        "SELECT label_id, worker_id FROM label_versions WHERE task_id=$1", task_id)
    labeler_id: UUID | None = label["worker_id"] if label else None
    label_id: UUID | None = label["label_id"] if label else None
    # Nobody resolves their own work, nor work they reviewed, nor a disagreement they were half of
    # (invariant I4, decisions.md #60): the SAME predicate as the checker and the queue filter.
    partner_ids: list[UUID] = []
    if d["kind"] == DisputeKind.CONSENSUS_DISAGREEMENT.value and d["ref_id"] is not None:
        pr = await conn.fetchrow("SELECT first_worker_id, second_worker_id FROM consensus_pairs "
                                 "WHERE pair_id=$1", d["ref_id"])
        if pr is not None:
            partner_ids = [pr["first_worker_id"], pr["second_worker_id"]]
    if admin_id is not None and admin_id in (labeler_id, reviewer_id, *partner_ids):
        raise WorkerNotAllowed("an admin may not resolve a dispute about their own work or "
                               "their own review")
    ledgered = task["kind"] in ("label", "double_label")  # gold work is never ledgered (I11)

    if resolution == Resolution.APPROVE:
        new_state = TaskState.APPROVED
        await conn.execute("UPDATE tasks SET state='approved' WHERE task_id=$1", task_id)
        if ledgered and labeler_id is not None:
            entry = await _ledger_insert(conn, bucket, task_id, labeler_id, "approved")
            if entry is not None:
                await emit(conn, bucket=bucket, event_type="WorkApproved", aggregate_id=task_id,
                           payload={"task_id": task_id, "worker_id": labeler_id, "entry_id": entry})
        if gold_wrong:
            # Correction 3 (decisions.md #54): this gold answer fails everyone; stop handing
            # it out until an admin fixes or retires it.
            await conn.execute("UPDATE assets SET gold_flagged = true WHERE asset_id=$1",
                               task["asset_id"])
    elif resolution == Resolution.ACCEPT_CORRECTION:
        # Correction 1 (decisions.md #53): approved with the reviewer's correction; the
        # labeler's own label is not exported and the work is not paid (reversed if it was).
        new_state = TaskState.APPROVED
        await conn.execute("UPDATE tasks SET state='approved' WHERE task_id=$1", task_id)
        if label_id is not None:
            await _exclude(conn, bucket, label_id, "correction_accepted")
        if labeler_id is not None:
            await _reverse_if_paid(conn, bucket, task_id, labeler_id, "correction_accepted")
    else:
        new_state = TaskState.REJECTED
        await conn.execute("UPDATE tasks SET state='rejected' WHERE task_id=$1", task_id)
        if label_id is not None:
            await _exclude(conn, bucket, label_id, "admin_rejected")
        if labeler_id is not None:
            await _reverse_if_paid(conn, bucket, task_id, labeler_id, "admin_rejected")

    choice = meta.get("choice") or ("gold_wrong" if gold_wrong else None)
    await conn.execute(
        "UPDATE disputes SET state='resolved', resolution=$2, resolved_by=$3, resolution_note=$4, "
        "resolved_at=now(), choice=$5, card_ref=$6, decision_ms=$7, mode=$8, reasons=$9, "
        "suggestion_shown=$10, suggestion_accepted=$11, features=$12, bulk_id=$13 "
        "WHERE dispute_id=$1",
        dispute_id, resolution.value, admin_id, note, choice, meta.get("card_ref"),
        meta.get("decision_ms"), meta.get("mode"), meta.get("reasons"), meta.get("suggestion_shown"),
        meta.get("suggestion_accepted"), meta.get("features"), meta.get("bulk_id"))
    await emit(conn, bucket=bucket, event_type="DisputeResolved", aggregate_id=dispute_id, payload={
        "dispute_id": dispute_id, "dispute_ref": ref, "task_id": task_id, "kind": d["kind"],
        "resolution": resolution.value, "resolved_by": admin_id, "labeler_id": labeler_id,
        "label_id": label_id, "reviewer_id": reviewer_id, "correction_id": correction_id,
        "gold_wrong": bool(gold_wrong), "project_id": d["project_id"], "choice": choice,
        "card_ref": meta.get("card_ref"), "mode": meta.get("mode"),
        "resolution_note": (note[:500] if note else None)})
    return ResolveResult(dispute_ref=ref, task_ref=mk_task_ref(bucket, task_id), task_state=new_state)



# =====================================================================================
# AdminService
# =====================================================================================


class PgAdminService:
    """`AdminService` (behavior.md §6)."""

    def __init__(self, pools: Pools, router: Router, opensearch: Any = None,
                 settings: Settings | None = None):
        self.pools = pools
        self.router = router
        self.opensearch = opensearch
        self.settings = settings or default_settings()

    # ------------------------------------------------------------------ resolve

    async def resolve(self, admin_id: UUID, dispute_ref: str, idempotency_key: str,
                      req: ResolveRequest) -> tuple[ResolveResult, bool]:
        bucket, dispute_id = _parse_dispute(dispute_ref)
        rh = _request_hash("admin_resolve", dispute_ref, idempotency_key, req.model_dump(mode="json"))
        _check_text(req.note, "note")   # FINDING-205

        async def in_shard(pool: asyncpg.Pool, shard_id: str) -> tuple[ResolveResult, bool]:
            try:
                async with bucket_tx(pool, bucket) as conn:
                    return await self._resolve_tx(conn, bucket, dispute_id, dispute_ref, admin_id,
                                                  idempotency_key, rh, req)
            except asyncpg.exceptions.NoDataFoundError as e:
                raise _translate_db_error(e) from e

        return await idem.run_idempotent(lambda: self.router.with_bucket(bucket, in_shard))

    async def _resolve_tx(self, conn: asyncpg.Connection, bucket: int, dispute_id: UUID, ref: str,
                          admin_id: UUID, key: str, rh: str,
                          req: ResolveRequest) -> tuple[ResolveResult, bool]:
        replay = await idem.lookup(conn, admin_id, key, rh, bucket=bucket)
        if replay is not None:
            return ResolveResult.model_validate(replay), True
        d = await conn.fetchrow(
            "SELECT dispute_id FROM disputes WHERE dispute_id=$1 AND bucket=$2 FOR UPDATE",
            dispute_id, bucket)
        if d is None:
            raise NotFound(f"dispute {ref}")
        replay = await idem.lookup(conn, admin_id, key, rh, bucket=bucket)
        if replay is not None:
            return ResolveResult.model_validate(replay), True
        result = await apply_resolution(conn, bucket, dispute_id, ref, admin_id,
                                        Resolution(req.resolution), req.note, bool(req.gold_wrong))
        await idem.store(conn, admin_id, key, bucket, "admin_resolve", rh, result.model_dump(mode="json"))
        return result, False

    # ------------------------------------------------------------------ list

    async def list_open_disputes(self, limit: int = 50, kind: DisputeKind | None = None) -> list[DisputeView]:
        limit = max(0, int(limit))
        if limit == 0:
            return []
        if self.opensearch is not None:
            # The admin read model (`{resource_prefix}-disputes`) is owned by corpus/events and its
            # document shape is not visible to this module; until reconciled, the shard scan below is
            # the authoritative implementation. See handoff/review-consensus.md (gaps).
            pass
        return await self._scan_shards(limit, kind)

    async def _scan_shards(self, limit: int, kind: DisputeKind | None) -> list[DisputeView]:
        await self.pools.reload_shards()
        sql = (
            "SELECT d.dispute_id, d.bucket, d.task_id, d.kind, d.asset_id, d.created_at, d.state, "
            "       d.project_id, COALESCE(d.ref_id, d.dispute_id) AS card_key, "
            "       lv.worker_id AS labeler_id "
            "FROM disputes d LEFT JOIN label_versions lv ON lv.task_id = d.task_id "
            "WHERE d.state = 'open' AND ($2::text IS NULL OR d.kind = $2) "
            # Only buckets this shard actively owns: no duplicates/ghosts mid-migration.
            "  AND EXISTS (SELECT 1 FROM owned_buckets ob WHERE ob.bucket = d.bucket AND ob.state = 'active') "
            "ORDER BY d.created_at, d.dispute_id LIMIT $1")
        rows: list[asyncpg.Record] = []
        for sid in self.pools.shard_ids():
            pool = await self.pools.shard(sid)
            rows.extend(await pool.fetch(sql, limit, kind.value if kind else None))
        rows.sort(key=lambda r: (r["created_at"], r["dispute_id"]))
        return [DisputeView(dispute_ref=mk_dispute_ref(r["bucket"], r["dispute_id"]),
                            task_ref=mk_task_ref(r["bucket"], r["task_id"]),
                            kind=DisputeKind(r["kind"]), asset_id=r["asset_id"],
                            labeler_id=r["labeler_id"], created_at=r["created_at"], state=r["state"],
                            project_id=r["project_id"], card_ref=mk_card_ref(r["bucket"], r["card_key"]))
                for r in rows[:limit]]
