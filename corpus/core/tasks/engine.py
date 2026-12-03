"""PgTaskEngine — claim / submit / release / sweep (behavior.md §2, §3, §3a, §4).

All bucket-scoped writes run through `router.with_bucket` (WRONG_SHARD retry) and start with the
`owned_buckets` FOR SHARE check. Claims run per shard (in router claim order) and check the
bucket of each candidate row. Idempotency via corpus.common.idem in the same transaction.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any, Awaitable, Callable
from uuid import UUID

import asyncpg

from corpus.common import idem, outbox
from corpus.common.config import (DEFAULT_COMPARER_PARAMS, MAX_ACTIVE_LEASES, STATUS_CACHE_TTL_S,
                                  Settings)
from corpus.common.config import settings as _default_settings
from corpus.common.db import Pools, assert_bucket_active, bucket_read
from corpus.common.errors import (InvalidPayload, InvalidState, LeaseExpired, LeaseMismatch,
                                  NotFound, TooManyLeases, Unavailable, WorkerNotAllowed,
                                  WrongShard)
from corpus.common.ids import dispute_ref, parse_task_ref, task_ref, unit_hash
from corpus.common.projects import get_project
from corpus.common.status_guard import StatusGuard, rerun_on_status_change
from corpus.contracts.interfaces import (AssetView, ClaimRequest, Lease, ProjectBrief,
                                         ProjectConfig, Role, Router, StatusCache, SubmitRequest,
                                         SubmitResult, TaskKind, TaskState, WorkerStatus)
from corpus.core.consensus.comparers import get_comparer
from corpus.core.routing.router import map_db_error
from corpus.core.tasks.gold import GoldAllocator
from corpus.core.tasks.schemas import fix_allowed, validate_for_project, validate_payload

log = logging.getLogger(__name__)

REDIS_TIMEOUT_S = 0.25
DOUBLE_LABEL_PRIORITY_BOOST = 10
REVIEW_PRIORITY_BOOST = 5
LATE_SUBMIT_WINDOW_S = 30 * 60          # decisions.md #72: a lease may be used up to 30 min after it ended
BROKEN_SKIPS_TO_FLAG = 3                # decisions.md #74: image_broken skips (distinct workers) per asset
SUBMITTABLE_KINDS = {TaskKind.LABEL.value, TaskKind.DOUBLE_LABEL.value, TaskKind.GOLD.value}

_CLAIM_SQL = """
SELECT t.* FROM tasks t
 WHERE t.project_id = $1 AND t.pool = $2 AND t.state = 'queued'
   AND NOT ($3 = ANY(t.excluded_workers))
   AND t.task_id <> ALL($4::uuid[])
   AND EXISTS (SELECT 1 FROM owned_buckets ob WHERE ob.bucket = t.bucket AND ob.state = 'active')
 ORDER BY t.priority DESC, t.created_at
 FOR UPDATE OF t SKIP LOCKED LIMIT 1
"""
_GOLD_CLAIM_SQL = """
SELECT t.* FROM tasks t
 WHERE t.assigned_worker = $3 AND t.project_id = $1 AND t.pool = $2 AND t.state = 'queued'
   AND t.task_id <> ALL($4::uuid[])
   AND EXISTS (SELECT 1 FROM owned_buckets ob WHERE ob.bucket = t.bucket AND ob.state = 'active')
   AND NOT EXISTS (SELECT 1 FROM assets a WHERE a.asset_id = t.asset_id AND a.gold_flagged)
 ORDER BY t.created_at
 FOR UPDATE OF t SKIP LOCKED LIMIT 1
"""

# Hook for the API: given the asset row fields, return (thumb_url, media_url). Default (None)
# returns raw S3 keys: thumb = renditions["thumb"], media = s3_key; the API presigns any value
# that does not start with http(s)://.
AssetUrlSigner = Callable[[dict[str, Any]], Awaitable[tuple[str | None, str | None]]]


def claim_pool(status: WorkerStatus, role: Role) -> str:
    """behavior.md §2/§3 permission matrix → claim pool. Raises WorkerNotAllowed."""
    if status in (WorkerStatus.TRIAL_FAILED, WorkerStatus.CUT_OFF):
        raise WorkerNotAllowed(f"worker status {status} may not claim")
    if role == Role.REVIEWER:
        if status != WorkerStatus.REVIEWER:
            raise WorkerNotAllowed("only reviewers may claim review/recheck tasks")
        return "review"
    if status == WorkerStatus.TRIAL:
        return "gold"
    return "label"


def project_brief(project: ProjectConfig) -> ProjectBrief:
    """The project part of a lease. class_examples carry S3 KEYS here; the API presigns them
    (corpus.api.app.presign_lease) like the asset URLs."""
    return ProjectBrief(name=project.name, classes=project.classes,
                        instructions_md=project.instructions_md, multi_label=project.multi_label,
                        config_version=project.config_version,
                        class_examples=project.class_examples, fix_allowed=fix_allowed(project))


def comparer_params(project: ProjectConfig) -> dict[str, Any]:
    return {**DEFAULT_COMPARER_PARAMS.get(project.comparer, {}), **(project.comparer_params or {})}


class PgTaskEngine:
    """Implements corpus.contracts.interfaces.TaskEngine."""

    def __init__(self, pools: Pools, router: Router, status_cache: StatusCache,
                 settings: Settings | None = None):
        self.pools = pools
        self.router = router
        self.status_cache = status_cache
        self.cfg = settings or _default_settings()
        self.gold = GoldAllocator(pools, router, self.cfg)
        # Best-effort MAX_ACTIVE_LEASES store (Redis ZSET). Defaults to the router's client.
        self.redis = getattr(router, "redis", None)
        self.max_active_leases = MAX_ACTIVE_LEASES
        self.url_signer: AssetUrlSigner | None = None
        # FINDING-201: a status read older than this at commit time is re-read (behavior.md §2).
        self.status_max_age_s: float = STATUS_CACHE_TTL_S

    # ------------------------------------------------------------------ helpers
    async def _mapped(self, aw: Awaitable[Any]) -> Any:
        try:
            return await aw
        except BaseException as e:
            m = map_db_error(e)
            if m is e:
                raise
            raise m from e

    async def _on_shard(self, shard_id: str, fn: Callable[[asyncpg.Pool], Awaitable[Any]]) -> Any:
        with_shard = getattr(self.router, "with_shard", None)
        if with_shard is not None:
            return await with_shard(shard_id, fn)
        t0 = time.monotonic()
        ok = False
        try:
            pool = await self.pools.shard(shard_id)
            r = await self._mapped(fn(pool))
            ok = True
            return r
        finally:
            self.router.record_latency(shard_id, time.monotonic() - t0, ok)

    @staticmethod
    def _request_hash(op: str, ref: str, key: str, body: dict[str, Any]) -> str:
        if not key or len(key) > 255 or "\x00" in key:
            raise InvalidPayload("Idempotency-Key must be 1..255 chars without NUL")
        try:
            return idem.request_hash(op, ref, body)
        except (TypeError, ValueError) as e:   # e.g. integers beyond 64 bits
            raise InvalidPayload(f"request not encodable: {e}") from e

    @staticmethod
    def _parse(ref: str) -> tuple[int, UUID]:
        try:
            return parse_task_ref(ref)
        except ValueError as e:
            raise NotFound(str(e)) from e

    def _leases_key(self, worker_id: UUID) -> str:
        return f"{self.cfg.redis_prefix}leases:{worker_id}"

    async def _redis(self, aw: Awaitable[Any]) -> Any:
        try:
            return await asyncio.wait_for(aw, REDIS_TIMEOUT_S)
        except Exception as e:  # best effort: never fail a request because Redis is down
            log.debug("redis lease-limit op skipped: %s", e)
            return None

    async def _check_lease_slots(self, worker_id: UUID) -> None:
        """Best-effort MAX_ACTIVE_LEASES cap. Redis ZSET `{prefix}leases:{worker}` (member =
        task_ref, score = lease expiry epoch). Self-healing: expired members are pruned; at the
        cap, each remaining member is verified against its shard (still `leased` by this worker,
        unexpired?) and stale ones are removed before refusing. Redis down → no cap."""
        if self.redis is None:
            return
        key = self._leases_key(worker_id)

        async def members() -> list:
            await self.redis.zremrangebyscore(key, "-inf", time.time())
            return await self.redis.zrange(key, 0, -1)
        refs = await self._redis(members())
        if refs is None or len(refs) < self.max_active_leases:
            return
        live = 0
        for m in refs:
            ref = m.decode() if isinstance(m, bytes) else str(m)
            if await self._lease_is_live(worker_id, ref):
                live += 1
            else:
                await self._redis(self.redis.zrem(key, m))
        if live >= self.max_active_leases:
            raise TooManyLeases(f"worker holds {live} active leases (max {self.max_active_leases})")

    async def _lease_is_live(self, worker_id: UUID, ref: str) -> bool:
        try:
            bucket, task_id = parse_task_ref(ref)
        except ValueError:
            return False
        async def read(pool: asyncpg.Pool, shard_id: str) -> bool:
            # Ownership-checked read (FINDING-251): a stale map raises WrongShard → retry.
            async with bucket_read(pool, bucket) as conn:
                return bool(await conn.fetchval(
                    "SELECT 1 FROM tasks WHERE task_id = $1 AND state = 'leased' "
                    "AND leased_by = $2 AND lease_expires_at > now()", task_id, worker_id))
        try:
            return await self.router.with_bucket(bucket, read)
        except Exception as e:  # cannot verify → count it (conservative; still best effort)
            log.debug("lease verification for %s failed: %s", ref, e)
            return True

    async def _add_lease_slot(self, worker_id: UUID, ref: str, expires_at: float, ttl: int) -> None:
        if self.redis is None:
            return
        key = self._leases_key(worker_id)

        async def add() -> None:
            await self.redis.zadd(key, {ref: expires_at})
            await self.redis.expire(key, max(ttl, 1) + 60)
        await self._redis(add())

    async def _drop_lease_slot(self, worker_id: UUID, ref: str) -> None:
        if self.redis is not None:
            await self._redis(self.redis.zrem(self._leases_key(worker_id), ref))

    async def _asset_view(self, a: asyncpg.Record) -> AssetView:
        renditions = a["renditions"] or {}
        fields = {"asset_id": a["asset_id"], "media_type": a["media_type"], "s3_key": a["s3_key"],
                  "renditions": renditions}
        if self.url_signer is not None:
            thumb, media = await self.url_signer(fields)
        else:
            thumb, media = renditions.get("thumb"), (a["s3_key"] or None)
        # decisions.md #55: the 1280 px work rendition (an S3 key; presigned by the API), else
        # whatever the original's URL is.
        work = renditions.get("work") or media
        return AssetView(asset_id=a["asset_id"], media_type=a["media_type"], thumb_url=thumb,
                         media_url=media, work_url=work, width=a["width"], height=a["height"],
                         duration_ms=a["duration_ms"])

    # ------------------------------------------------------------------ claim
    async def claim(self, worker_id: UUID, req: ClaimRequest) -> Lease | None:
        assert self.pools.identity is not None
        project = await self._mapped(get_project(self.pools.identity, req.project_id))
        status = (await self.status_cache.get(worker_id)).status
        pool_name = claim_pool(WorkerStatus(status), Role(req.role))
        if project.status == "draft" or (project.status == "archived" and pool_name != "review"):
            # decisions.md #51: a draft hands out nothing and an archived project no new labeling
            # or gold (204), after the permission check so a cut-off worker still gets 403. Review
            # and recheck work on an archived project goes on: probation / cut-off sagas wait on it.
            return None
        await self._check_lease_slots(worker_id)
        found = await self._claim_any(worker_id, project, pool_name)
        if found is None and pool_name == "gold":
            if await self._mapped(self.gold.allocate(worker_id, project)):
                found = await self._claim_any(worker_id, project, pool_name)
        if found is None:
            return None
        t, asset, review_payload = found
        ref = task_ref(t["bucket"], t["task_id"])
        await self._add_lease_slot(worker_id, ref, t["lease_expires_at"].timestamp(),
                                   project.lease_seconds)
        return Lease(task_ref=ref, kind=TaskKind(t["kind"]), project_id=t["project_id"],
                     lease_token=t["lease_version"], expires_at=t["lease_expires_at"],
                     asset=await self._asset_view(asset), schema_id=project.schema_id,
                     schema_version=project.schema_version, label_under_review=review_payload,
                     project=project_brief(project))

    async def _claim_any(self, worker_id: UUID, project: ProjectConfig, pool_name: str):
        order = await self.router.claim_order()
        failures = 0
        for sid in order:
            try:
                found = await self._on_shard(
                    sid, lambda pool: self._claim_on(pool, worker_id, project, pool_name))
            except Unavailable as e:
                failures += 1
                log.warning("claim: shard %s unavailable: %s", sid, e)
                continue
            if found is not None:
                return found
        if order and failures == len(order):
            raise Unavailable("no shard reachable for claim")
        return None

    async def _claim_on(self, pool: asyncpg.Pool, worker_id: UUID, project: ProjectConfig,
                        pool_name: str):
        sql = _GOLD_CLAIM_SQL if pool_name == "gold" else _CLAIM_SQL
        async with pool.acquire() as conn:
            async with conn.transaction():
                # decisions.md #20 (FINDING-101): lock ONE candidate at a time so concurrent
                # claimers never starve each other; a candidate whose bucket was fenced between
                # the EXISTS filter and the FOR SHARE check is excluded and we try again.
                skipped: list[UUID] = []
                for _attempt in range(4):
                    r = await conn.fetchrow(sql, project.project_id, pool_name, worker_id, skipped)
                    if r is None:
                        break
                    try:
                        await assert_bucket_active(conn, r["bucket"])
                    except WrongShard:
                        skipped.append(r["task_id"])
                        continue
                    t = await conn.fetchrow(
                        "UPDATE tasks SET state = 'leased', lease_version = lease_version + 1, "
                        "leased_by = $2, lease_expires_at = now() + make_interval(secs => $3) "
                        "WHERE task_id = $1 RETURNING *",
                        r["task_id"], worker_id, float(project.lease_seconds))
                    await conn.execute(
                        "INSERT INTO leases (task_id, lease_version, bucket, worker_id, expires_at) "
                        "VALUES ($1,$2,$3,$4,$5)",
                        t["task_id"], t["lease_version"], t["bucket"], worker_id,
                        t["lease_expires_at"])
                    ref = task_ref(t["bucket"], t["task_id"])
                    await outbox.emit(conn, bucket=t["bucket"], event_type="TaskLeased",
                                      aggregate_id=t["task_id"], payload={
                                          "task_id": t["task_id"], "task_ref": ref,
                                          "worker_id": worker_id,
                                          "lease_version": t["lease_version"],
                                          "expires_at": t["lease_expires_at"]})
                    asset = await conn.fetchrow("SELECT * FROM assets WHERE asset_id = $1",
                                                t["asset_id"])
                    review_payload = None
                    if t["kind"] in (TaskKind.REVIEW.value, TaskKind.RECHECK.value):
                        # Payload only — the labeler's identity is never revealed (§3).
                        review_payload = await conn.fetchval(
                            "SELECT payload FROM label_versions WHERE task_id = $1",
                            t["parent_task_id"])
                    return t, asset, review_payload
        return None

    # ------------------------------------------------------------------ submit
    async def submit(self, worker_id: UUID, task_ref_: str, idempotency_key: str,
                     req: SubmitRequest) -> tuple[SubmitResult, bool]:
        bucket, task_id = self._parse(task_ref_)
        rh = self._request_hash("submit", task_ref_, idempotency_key, req.model_dump(mode="json"))
        if not -2**63 <= req.lease_token < 2**63:
            raise LeaseMismatch("lease token out of range")
        guard = StatusGuard(self.status_cache, worker_id, self.status_max_age_s)

        # FINDING-201: status is (re)read inside EVERY attempt — WRONG_SHARD retries and fence waits
        # can stretch the request to 7 s+ — and confirmed (re-read if stale) right before commit.
        async def attempt(pool: asyncpg.Pool):
            await guard.read()
            return await self._submit_tx(pool, worker_id, guard, bucket, task_id, task_ref_,
                                         idempotency_key, rh, req)

        async def on_shard(pool: asyncpg.Pool, shard_id: str):
            return await rerun_on_status_change(
                lambda: idem.run_idempotent(lambda: attempt(pool)), "submit")

        result, replayed = await self._mapped(self.router.with_bucket(bucket, on_shard))
        if not replayed:
            await self._drop_lease_slot(worker_id, task_ref_)
        return result, replayed

    async def _submit_tx(self, pool: asyncpg.Pool, worker_id: UUID, guard: StatusGuard,
                         bucket: int, task_id: UUID, ref: str, key: str, rh: str,
                         req: SubmitRequest) -> tuple[SubmitResult, bool]:
        status = guard.status
        assert status is not None
        async with pool.acquire() as conn:
            async with conn.transaction():
                replay = await idem.lookup(conn, worker_id, key, rh, bucket=bucket)
                if replay is not None:
                    return SubmitResult.model_validate(replay), True
                await assert_bucket_active(conn, bucket)
                t = await conn.fetchrow(
                    "SELECT *, (lease_expires_at < now()) AS expired FROM tasks "
                    "WHERE task_id = $1 FOR UPDATE", task_id)
                # Same-key race: the winner may have committed while we waited for the row lock.
                replay = await idem.lookup(conn, worker_id, key, rh, bucket=bucket)
                if replay is not None:
                    return SubmitResult.model_validate(replay), True
                if t is None or t["bucket"] != bucket:
                    raise NotFound(f"task {ref}")
                if t["kind"] not in SUBMITTABLE_KINDS:
                    raise InvalidState(f"task kind {t['kind']} is decided via the review endpoint")
                late = False
                if t["state"] == TaskState.QUEUED.value or (
                        t["state"] == TaskState.LEASED.value and t["leased_by"] == worker_id
                        and t["lease_version"] == req.lease_token and t["expired"]):
                    # Late submit (decisions.md #72): the lease ran out, nobody else took the task.
                    # Queued (the sweeper ran) or still leased to this worker (it has not yet).
                    late = await self._late_ok(conn, t, worker_id, req.lease_token)
                    if not late:
                        if t["state"] == TaskState.QUEUED.value:
                            raise InvalidState(f"task is {t['state']}, not leased")
                        raise LeaseExpired("lease expired")
                elif t["state"] != TaskState.LEASED.value:
                    raise InvalidState(f"task is {t['state']}, not leased")
                if not late and (t["leased_by"] != worker_id or t["lease_version"] != req.lease_token):
                    raise LeaseMismatch("lease token does not match the current lease")
                if not late and t["expired"]:
                    raise LeaseExpired("lease expired")
                if worker_id in (t["excluded_workers"] or []):
                    raise WorkerNotAllowed("worker is excluded from this task")
                if status in (WorkerStatus.TRIAL_FAILED, WorkerStatus.CUT_OFF):
                    raise WorkerNotAllowed(f"worker status {status} may not submit")
                assert self.pools.identity is not None
                project = await get_project(self.pools.identity, t["project_id"])
                if (req.schema_id, req.schema_version) != (project.schema_id, project.schema_version):
                    raise InvalidPayload(
                        f"project expects {project.schema_id}@{project.schema_version}, "
                        f"got {req.schema_id}@{req.schema_version}")
                validate_payload(req.schema_id, req.schema_version, req.payload)
                validate_for_project(project, req.payload)
                if late:
                    await self._re_lease(conn, t, worker_id)

                label_id = uuid.uuid4()
                created_at = await conn.fetchval(
                    "INSERT INTO label_versions (label_id, task_id, bucket, asset_id, project_id, "
                    "worker_id, lease_version, schema_id, schema_version, payload, idempotency_key) "
                    "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11) RETURNING created_at",
                    label_id, task_id, bucket, t["asset_id"], t["project_id"], worker_id,
                    t["lease_version"], req.schema_id, req.schema_version, req.payload, key)
                await self._set_state(conn, task_id, "submitted")

                kind = t["kind"]
                if kind == TaskKind.GOLD.value:
                    next_state = await self._after_gold(conn, t, project, worker_id, label_id,
                                                        req.payload)
                elif kind == TaskKind.LABEL.value:
                    next_state = await self._after_label(conn, t, project, worker_id, status,
                                                         label_id)
                else:
                    next_state = await self._after_double(conn, t, project, worker_id, label_id,
                                                          req.payload)

                result = SubmitResult(label_id=label_id, task_ref=ref,
                                      next_state=TaskState(next_state), late=late)
                await outbox.emit(conn, bucket=bucket, event_type="LabelSubmitted",
                                  aggregate_id=task_id, payload={
                                      "task_id": task_id, "task_ref": ref, "label_id": label_id,
                                      "worker_id": worker_id, "kind": kind,
                                      "project_id": t["project_id"], "asset_id": t["asset_id"],
                                      "next_state": next_state, "created_at": created_at,
                                      "late": late})
                # Bound staleness (FINDING-201): if the read is older than TTL by now (row-lock
                # wait, slow identity), re-read; a changed status re-runs the attempt (rollback).
                await guard.confirm()
                await idem.store(conn, worker_id, key, bucket, "submit", rh,
                                 result.model_dump(mode="json"))
                return result, False

    # ------------------------------------------------------------------ late submit (decisions.md #72)
    async def _late_ok(self, conn: asyncpg.Connection, t: asyncpg.Record, worker_id: UUID,
                       token: int) -> bool:
        """Is this an expired lease the worker may still use? The task row is locked by the caller.
        Needs: the presented token is still the task's lease_version (nobody claimed it since: every
        claim bumps it), the last lease row is this worker's, and that lease expired (not just was
        given back early) at most LATE_SUBMIT_WINDOW_S ago."""
        if t["lease_version"] != token:
            return False
        row = await conn.fetchrow(
            "SELECT worker_id, expires_at < now() AS ended, now() - expires_at AS ago FROM leases "
            "WHERE task_id = $1 AND lease_version = $2", t["task_id"], token)
        return (row is not None and row["worker_id"] == worker_id and row["ended"]
                and row["ago"].total_seconds() <= LATE_SUBMIT_WINDOW_S)

    async def _re_lease(self, conn: asyncpg.Connection, t: asyncpg.Record, worker_id: UUID) -> None:
        """Re-lease the task to the late submitter inside the submit transaction: lease_version + 1
        (so the fencing history stays strictly increasing), a leases row, TaskLeased. The caller
        then submits it like any leased task; the label keeps the presented (old) token."""
        new = await conn.fetchrow(
            "UPDATE tasks SET state = 'leased', lease_version = lease_version + 1, leased_by = $2, "
            "lease_expires_at = now() + interval '1 minute' WHERE task_id = $1 RETURNING *",
            t["task_id"], worker_id)
        await conn.execute(
            "INSERT INTO leases (task_id, lease_version, bucket, worker_id, expires_at) "
            "VALUES ($1,$2,$3,$4,$5)", new["task_id"], new["lease_version"], new["bucket"], worker_id,
            new["lease_expires_at"])
        await outbox.emit(conn, bucket=new["bucket"], event_type="TaskLeased",
                          aggregate_id=new["task_id"], payload={
                              "task_id": new["task_id"], "task_ref": task_ref(new["bucket"], new["task_id"]),
                              "worker_id": worker_id, "lease_version": new["lease_version"],
                              "expires_at": new["lease_expires_at"]})

    # ------------------------------------------------------------------ follow-ups (§4 step 6)
    @staticmethod
    async def _set_state(conn: asyncpg.Connection, task_id: UUID, state: str) -> None:
        if state == "leased":
            raise AssertionError("use claim")
        await conn.execute(
            "UPDATE tasks SET state = $2, leased_by = NULL, lease_expires_at = NULL "
            "WHERE task_id = $1", task_id, state)

    @staticmethod
    async def _create_child(conn: asyncpg.Connection, t: asyncpg.Record, kind: str,
                            excluded: list[UUID], priority: int) -> UUID:
        child = uuid.uuid4()
        await conn.execute(
            "INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, "
            "parent_task_id, excluded_workers, priority) "
            "VALUES ($1,$2,$3,$4,$5,'queued',$6,$7,$8)",
            child, t["bucket"], t["asset_id"], t["project_id"], kind, t["task_id"], excluded,
            priority)
        await outbox.emit(conn, bucket=t["bucket"], event_type="TaskCreated", aggregate_id=child,
                          payload={"task_id": child, "task_ref": task_ref(t["bucket"], child),
                                   "kind": kind, "project_id": t["project_id"],
                                   "asset_id": t["asset_id"], "parent_task_id": t["task_id"]})
        return child

    @staticmethod
    async def _ledger_approved(conn: asyncpg.Connection, bucket: int, task_id: UUID,
                               worker_id: UUID) -> None:
        entry = uuid.uuid4()
        await conn.execute(
            "INSERT INTO work_ledger (entry_id, bucket, task_id, worker_id, entry_type) "
            "VALUES ($1,$2,$3,$4,'approved')", entry, bucket, task_id, worker_id)
        await outbox.emit(conn, bucket=bucket, event_type="WorkApproved", aggregate_id=task_id,
                          payload={"task_id": task_id, "worker_id": worker_id, "entry_id": entry})

    @staticmethod
    async def _open_dispute(conn: asyncpg.Connection, t: asyncpg.Record, kind: str,
                            ref_id: UUID | None, labeler_id: UUID) -> UUID:
        did = uuid.uuid4()
        await conn.execute(
            "INSERT INTO disputes (dispute_id, bucket, asset_id, task_id, kind, ref_id, project_id) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7)", did, t["bucket"], t["asset_id"], t["task_id"], kind,
            ref_id, t["project_id"])
        await outbox.emit(conn, bucket=t["bucket"], event_type="DisputeOpened", aggregate_id=did,
                          payload={"dispute_id": did, "dispute_ref": dispute_ref(t["bucket"], did),
                                   "task_id": t["task_id"], "kind": kind, "ref_id": ref_id,
                                   "labeler_id": labeler_id, "asset_id": t["asset_id"]})
        return did

    async def _after_label(self, conn, t, project: ProjectConfig, worker_id: UUID,
                           status: WorkerStatus, label_id: UUID) -> str:
        u = unit_hash(label_id.bytes)
        if u < project.double_label_rate:
            child = await self._create_child(conn, t, TaskKind.DOUBLE_LABEL.value, [worker_id],
                                             t["priority"] + DOUBLE_LABEL_PRIORITY_BOOST)
            await self._set_state(conn, t["task_id"], "in_consensus")
            await outbox.emit(conn, bucket=t["bucket"], event_type="DoubleLabelRequested",
                              aggregate_id=t["task_id"], payload={
                                  "task_id": t["task_id"], "double_task_id": child,
                                  "labeler_id": worker_id})
            return "in_consensus"
        u2 = unit_hash(label_id.bytes + b"spot")
        if status == WorkerStatus.PROBATION or u2 < project.spot_check_rate:
            await self._create_child(conn, t, TaskKind.REVIEW.value, [worker_id],
                                     t["priority"] + REVIEW_PRIORITY_BOOST)
            await self._set_state(conn, t["task_id"], "in_review")
            return "in_review"
        await self._set_state(conn, t["task_id"], "approved")
        await self._ledger_approved(conn, t["bucket"], t["task_id"], worker_id)
        return "approved"

    async def _after_gold(self, conn, t, project: ProjectConfig, worker_id: UUID,
                          label_id: UUID, payload: dict[str, Any]) -> str:
        gold = await conn.fetchval("SELECT gold_answer FROM assets WHERE asset_id = $1",
                                   t["asset_id"])
        if gold is None:
            raise InvalidState("gold task on an asset without gold_answer")
        score, passed = get_comparer(project.comparer).compare(gold, payload,
                                                                comparer_params(project))
        score = min(1.0, max(0.0, float(score)))
        await outbox.emit(conn, bucket=t["bucket"], event_type="GoldScored",
                          aggregate_id=t["task_id"], payload={
                              "task_id": t["task_id"], "label_id": label_id,
                              "worker_id": worker_id, "project_id": t["project_id"],
                              "passed": bool(passed), "score": score})
        if passed:
            await self._set_state(conn, t["task_id"], "approved")
            return "approved"   # gold work is never added to the work ledger
        await self._set_state(conn, t["task_id"], "disputed")
        await self._open_dispute(conn, t, "gold_failed", None, worker_id)
        return "disputed"

    async def _after_double(self, conn, t, project: ProjectConfig, worker_id: UUID,
                            label_id: UUID, payload: dict[str, Any]) -> str:
        parent = await conn.fetchrow("SELECT * FROM tasks WHERE task_id = $1 FOR UPDATE",
                                     t["parent_task_id"])
        first = await conn.fetchrow(
            "SELECT label_id, worker_id, payload FROM label_versions WHERE task_id = $1",
            t["parent_task_id"])
        if parent is None or first is None:
            raise InvalidState("double_label parent has no label")
        if first["worker_id"] == worker_id:
            raise WorkerNotAllowed("cannot double-label your own work")
        comparer = get_comparer(project.comparer)
        score, agreed = comparer.compare(first["payload"], payload, comparer_params(project))
        score, agreed = min(1.0, max(0.0, float(score))), bool(agreed)
        cname = f"{comparer.name}@{getattr(comparer, 'version', 1)}"
        pair_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO consensus_pairs (pair_id, bucket, asset_id, first_task_id, second_task_id,"
            " first_label_id, second_label_id, first_worker_id, second_worker_id, score, agreed,"
            " comparer) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)",
            pair_id, t["bucket"], t["asset_id"], parent["task_id"], t["task_id"],
            first["label_id"], label_id, first["worker_id"], worker_id, score, agreed, cname)
        await outbox.emit(conn, bucket=t["bucket"], event_type="ConsensusCompared",
                          aggregate_id=pair_id, payload={
                              "pair_id": pair_id, "first_task_id": parent["task_id"],
                              "second_task_id": t["task_id"],
                              "first_worker_id": first["worker_id"],
                              "second_worker_id": worker_id, "score": score, "agreed": agreed,
                              "comparer": cname})
        # If an admin cancelled the parent meanwhile, it is left alone (only this task decided).
        parent_waiting = parent["state"] == TaskState.IN_CONSENSUS.value
        if not parent_waiting:
            log.warning("double_label %s: parent %s is %s, not in_consensus", t["task_id"],
                        parent["task_id"], parent["state"])
        if agreed:
            if parent_waiting:
                await self._set_state(conn, parent["task_id"], "approved")
                await self._ledger_approved(conn, t["bucket"], parent["task_id"],
                                            first["worker_id"])
            await self._set_state(conn, t["task_id"], "approved")
            await self._ledger_approved(conn, t["bucket"], t["task_id"], worker_id)
            return "approved"
        if parent_waiting:
            await self._set_state(conn, parent["task_id"], "disputed")
            await self._open_dispute(conn, parent, "consensus_disagreement", pair_id,
                                     first["worker_id"])
        await self._set_state(conn, t["task_id"], "disputed")
        await self._open_dispute(conn, t, "consensus_disagreement", pair_id, worker_id)
        return "disputed"

    # ------------------------------------------------------------------ release
    async def release(self, worker_id: UUID, task_ref_: str, idempotency_key: str,
                      lease_token: int, *, skip: bool = False, reason: str | None = None) -> bool:
        """Returns True when this was an idempotent replay (API sets Idempotent-Replay).

        `skip=True` (decisions.md #74): the same transaction also adds the worker to the task's
        `excluded_workers` (a skipped task never comes back to them: claim filters on it), records a
        `task_skips` row with the reason and emits TaskSkipped next to the usual LeaseExpired. Three
        `image_broken` skips by different workers on one asset flag it `broken_flagged`
        (AssetBrokenFlagged); the asset row is locked before counting, so skips of different tasks
        of one asset committing together cannot both miss the third. Gold tasks cannot be skipped
        (the trial needs every item)."""
        bucket, task_id = self._parse(task_ref_)
        body: dict[str, Any] = {"lease_token": lease_token}
        if skip:
            body.update(skip=True, reason=reason or "other")
        rh = self._request_hash("release", task_ref_, idempotency_key, body)
        if not -2**63 <= lease_token < 2**63:
            raise LeaseMismatch("lease token out of range")
        reason = (reason or "other") if skip else None
        if skip and reason not in ("cant_see", "not_sure", "image_broken", "other"):
            raise InvalidPayload("reason must be cant_see, not_sure, image_broken or other")

        async def attempt(pool: asyncpg.Pool) -> bool:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    if await idem.lookup(conn, worker_id, idempotency_key, rh, bucket=bucket) is not None:
                        return True
                    await assert_bucket_active(conn, bucket)
                    t = await conn.fetchrow("SELECT * FROM tasks WHERE task_id = $1 FOR UPDATE",
                                            task_id)
                    if await idem.lookup(conn, worker_id, idempotency_key, rh, bucket=bucket) is not None:
                        return True
                    if t is None or t["bucket"] != bucket:
                        raise NotFound(f"task {task_ref_}")
                    if t["state"] != TaskState.LEASED.value:
                        raise InvalidState(f"task is {t['state']}, not leased")
                    if t["leased_by"] != worker_id or t["lease_version"] != lease_token:
                        raise LeaseMismatch("lease token does not match the current lease")
                    if skip and t["kind"] == TaskKind.GOLD.value:
                        raise InvalidState("a trial (gold) item cannot be skipped")
                    await conn.execute(
                        "UPDATE tasks SET state = 'queued', leased_by = NULL, "
                        "lease_expires_at = NULL, "
                        "excluded_workers = CASE WHEN $2::boolean AND NOT ($3 = ANY(excluded_workers)) "
                        "  THEN array_append(excluded_workers, $3) ELSE excluded_workers END "
                        "WHERE task_id = $1", task_id, skip, worker_id)
                    # events.json has no LeaseReleased: the lease ended early → LeaseExpired.
                    await outbox.emit(conn, bucket=bucket, event_type="LeaseExpired",
                                      aggregate_id=task_id, payload={
                                          "task_id": task_id, "task_ref": task_ref_,
                                          "worker_id": worker_id, "lease_version": lease_token})
                    if skip:
                        await self._record_skip(conn, t, worker_id, reason, task_ref_)
                    await idem.store(conn, worker_id, idempotency_key, bucket, "release", rh,
                                     {"released": True, "task_ref": task_ref_})
                    return False

        replayed = await self._mapped(self.router.with_bucket(
            bucket, lambda pool, sid: idem.run_idempotent(lambda: attempt(pool))))
        if not replayed:
            await self._drop_lease_slot(worker_id, task_ref_)
        return bool(replayed)

    async def _record_skip(self, conn: asyncpg.Connection, t: asyncpg.Record, worker_id: UUID,
                           reason: str, ref: str) -> None:
        if reason == "image_broken":
            # serialise skips of one asset before counting (a skip of another task of the same asset
            # may commit concurrently); lock order: task row, then asset row
            await conn.fetchval("SELECT 1 FROM assets WHERE asset_id = $1 FOR UPDATE", t["asset_id"])
        await conn.execute(
            "INSERT INTO task_skips (skip_id, task_id, asset_id, bucket, worker_id, reason, lease_version) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7) ON CONFLICT (task_id, worker_id) DO NOTHING",
            uuid.uuid4(), t["task_id"], t["asset_id"], t["bucket"], worker_id, reason, t["lease_version"])
        await outbox.emit(conn, bucket=t["bucket"], event_type="TaskSkipped", aggregate_id=t["task_id"],
                          payload={"task_id": t["task_id"], "task_ref": ref, "worker_id": worker_id,
                                   "lease_version": t["lease_version"], "reason": reason,
                                   "asset_id": t["asset_id"], "project_id": t["project_id"],
                                   "kind": t["kind"]})
        if reason != "image_broken":
            return
        n = await conn.fetchval(
            "SELECT count(DISTINCT worker_id) FROM task_skips WHERE asset_id = $1 AND reason = 'image_broken'",
            t["asset_id"])
        if n >= BROKEN_SKIPS_TO_FLAG and await conn.fetchval(
                "UPDATE assets SET broken_flagged = true WHERE asset_id = $1 AND NOT broken_flagged "
                "RETURNING true", t["asset_id"]):
            await outbox.emit(conn, bucket=t["bucket"], event_type="AssetBrokenFlagged",
                              aggregate_id=t["asset_id"], payload={
                                  "asset_id": t["asset_id"], "project_id": t["project_id"], "skips": n})

    # ------------------------------------------------------------------ sweeper
    async def sweep_expired(self, shard_id: str, limit: int = 1000) -> int:
        async def sweep(pool: asyncpg.Pool) -> list[asyncpg.Record]:
            async with pool.acquire() as conn:
                async with conn.transaction():
                    rows = await conn.fetch(
                        "SELECT t.task_id, t.bucket, t.leased_by, t.lease_version FROM tasks t "
                        "WHERE t.state = 'leased' AND t.lease_expires_at < now() "
                        "AND EXISTS (SELECT 1 FROM owned_buckets ob WHERE ob.bucket = t.bucket "
                        "AND ob.state = 'active') "
                        "ORDER BY t.lease_expires_at FOR UPDATE OF t SKIP LOCKED LIMIT $1",
                        min(limit, 1000))
                    if not rows:
                        return []
                    # §1: ownership check (FOR SHARE) for every bucket we write.
                    active = {r["bucket"] for r in await conn.fetch(
                        "SELECT bucket FROM owned_buckets WHERE bucket = ANY($1::int[]) "
                        "AND state = 'active' ORDER BY bucket FOR SHARE",
                        sorted({r["bucket"] for r in rows}))}
                    rows = [r for r in rows if r["bucket"] in active]
                    if not rows:
                        return []
                    await conn.execute(
                        "UPDATE tasks SET state = 'queued', leased_by = NULL, "
                        "lease_expires_at = NULL WHERE task_id = ANY($1::uuid[])",
                        [r["task_id"] for r in rows])
                    for r in rows:
                        await outbox.emit(conn, bucket=r["bucket"], event_type="LeaseExpired",
                                          aggregate_id=r["task_id"], payload={
                                              "task_id": r["task_id"],
                                              "task_ref": task_ref(r["bucket"], r["task_id"]),
                                              "worker_id": r["leased_by"],
                                              "lease_version": r["lease_version"]})
                    return rows

        rows = await self._on_shard(shard_id, sweep)
        for r in rows:
            await self._drop_lease_slot(r["leased_by"], task_ref(r["bucket"], r["task_id"]))
        return len(rows)

    async def sweep_forever(self, stop: asyncio.Event, interval_s: float = 1.0) -> None:
        """One sweep per active shard every interval_s until stop is set (behavior.md §3)."""
        while not stop.is_set():
            for sid in await self.router.claim_order():
                try:
                    while await self.sweep_expired(sid) >= 1000:
                        pass
                except Exception as e:
                    log.warning("sweep on %s failed: %s", sid, e)
            try:
                await asyncio.wait_for(stop.wait(), interval_s)
            except asyncio.TimeoutError:
                pass
