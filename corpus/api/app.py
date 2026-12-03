"""Corpus API: the composition root (wiring.md). Stateless FastAPI over the service protocols.

    uvicorn corpus.api.app:create_app --factory --port 16800

`create_app(settings, services=...)` accepts a pre-built `Services` (tests inject fakes); without it
the lifespan calls `build_services(settings)`, which imports the Pg* implementations lazily.
"""
from __future__ import annotations

import asyncio
import itertools
import logging
import math
import os
import signal
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable
from uuid import UUID

from fastapi import Depends, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Counter, Gauge, Histogram, generate_latest

from corpus.common.config import Settings, settings as default_settings
from corpus.common.db import is_connection_death
from corpus.common.errors import (HTTP_STATUS, CorpusError, ErrorCode, NotFound, Unavailable,
                                  WrongShard)
from corpus.common.ids import parse_task_ref
from corpus.contracts.interfaces import (AdminService, FeedbackDetail, FeedbackPage,
                                         FeedbackSeenRequest, FeedbackSeenResult, HistoryPage,
                                         ReviewerCalls, TimezoneRequest, TimezoneResult,
                                         WorkerActionResult, WorkerDetail, WorkerMe, WorkerPage,
                                         WorkerService, WorkerStatus, WorkerStatusAction,
                                         AssetView, BulkRequest, BulkResult, CardType, ClaimRequest,
                                         ExportJob, ExportList, ExportRequest, ExportService,
                                         ProgressReport, ProgressService,
                                         ClassExampleTicket, DecisionHoldResult, DecisionList,
                                         DecisionResolveRequest, DecisionResolveResult, DecisionService,
                                         DisputeDetail, DisputePage, ResolveStats,
                                         ClassExampleUploadRequest, CreateWorker, DisputeKind,
                                         DisputeView, GoldUploadRequest, Lease, Ladder,
                                         PreviewFixRequest, PreviewFixResult, ProjectConfig,
                                         ProjectCreate, ProjectPatch, ProjectService,
                                         ReviewRequest, ReviewResult, ReviewService,
                                         ResolveRequest, ResolveResult, SubmitRequest,
                                         SubmitResult, TaskEngine, UploadTicket,
                                         WorkerStatusView)
from corpus.core.routing.router import map_db_error

log = logging.getLogger("corpus.api")

SKIP_REASONS = ("cant_see", "not_sure", "image_broken", "other")
PRESIGN_EXPIRY_S = 300
BAD_REQUEST = "BAD_REQUEST"   # 400 header errors: not in ErrorCode (openapi has no 400 code)
INTERNAL = "INTERNAL"


# --------------------------------------------------------------------------- services


@dataclass
class Services:
    engine: TaskEngine
    reviews: ReviewService
    admin: AdminService
    ladder: Ladder
    router: Any = None                      # corpus Router (for shard labels / routing info)
    pools: Any = None                       # corpus.common.db.Pools (None with fakes)
    redis: Any = None
    ready: Callable[[], Awaitable[bool]] | None = None
    routing_info: Callable[[], Awaitable[dict]] | None = None
    closers: list[Callable[[], Awaitable[None]]] = field(default_factory=list)
    projects: ProjectService | None = None  # admin project setup (decisions.md #51); last: keyword use
    decisions: DecisionService | None = None  # Rapid Resolve cards (decisions.md #57)
    workers: WorkerService | None = None      # admin workers + labeler feedback (decisions.md #68-#80)
    progress: ProgressService | None = None   # admin progress page (decisions.md #81-#82)
    exports: ExportService | None = None      # export jobs (decisions.md #83)

    async def close(self) -> None:
        for c in reversed(self.closers):
            try:
                await c()
            except Exception:  # noqa: BLE001
                log.exception("error closing service")


async def build_engine_stack(cfg: Settings):
    """Pools + redis + router + status cache + task engine (shared with the CLI sweeper)."""
    import redis.asyncio as aioredis

    from corpus.common.db import Pools
    from corpus.core.routing import ShardRouter          # router-tasks
    from corpus.core.tasks import PgTaskEngine           # router-tasks
    from corpus.identity import RedisStatusCache         # ladder-identity

    pools = await Pools(cfg.identity_dsn, cfg).start()
    redis = aioredis.from_url(cfg.redis_url, decode_responses=False, max_connections=cfg.redis_max_connections)
    router = ShardRouter(pools, redis, cfg)
    await router.start()
    cache = RedisStatusCache(pools.identity, redis, cfg)
    engine = PgTaskEngine(pools, router, cache, cfg)

    async def close() -> None:
        await router.close()
        await redis.aclose()
        await pools.close()

    return pools, redis, router, cache, engine, close


async def build_services(cfg: Settings) -> Services:
    from corpus.core.review import PgAdminService, PgDecisionService, PgReviewService   # review-consensus
    from corpus.identity import PgLadder                              # ladder-identity

    pools, redis, router, cache, engine, close = await build_engine_stack(cfg)
    reviews = PgReviewService(pools, router, cache, cfg)
    os_client = None
    if os.environ.get("CORPUS_API_OPENSEARCH") == "1":
        from opensearchpy import AsyncOpenSearch
        os_client = AsyncOpenSearch(hosts=[cfg.opensearch_url])
    admin = PgAdminService(pools, router, os_client, cfg)
    from corpus.core.projects import PgProjectService
    # An admin status action runs in the API process, so it needs its own event publisher (the
    # ladder worker's is not reachable from here): lazy, so a broker that is down at start-up only
    # costs the WorkerStatusChanged event (logged by the ladder; the status itself is the truth).
    from corpus.events import KafkaPublisher
    publisher = KafkaPublisher(cfg)
    ladder = PgLadder(pools, router, redis, cfg, publisher=publisher.publish)
    from corpus.identity.workers import PgWorkerService
    decisions = PgDecisionService(pools, router, redis, cfg)
    from corpus.core.export import PgExportService
    from corpus.core.progress import PgProgressService
    exports = PgExportService(pools, router, cfg, publisher=publisher.publish)
    svc = Services(engine=engine, reviews=reviews, admin=admin, ladder=ladder,
                   projects=PgProjectService(pools, cfg), router=router, decisions=decisions,
                   workers=PgWorkerService(pools, router, ladder, decisions, cfg),
                   progress=PgProgressService(pools, router, cfg), exports=exports,
                   pools=pools, redis=redis, closers=[close, publisher.close, exports.close])
    svc.ready = lambda: pools_ready(pools)
    svc.routing_info = lambda: identity_routing_info(pools.identity)
    if os_client is not None:
        svc.closers.append(os_client.close)
    return svc


READY_SHARD_TIMEOUT_S = 0.3     # per-shard probe budget (FINDING-304); kubelet timeoutSeconds is 2
_probe_rotation = itertools.count()


async def _probe_shard(pools, sid: str) -> None:
    # Prefer an already-created pool: Pools.shard() creates pools under ONE lock, so a shard whose
    # create_pool hangs would otherwise block probes of healthy shards on a cold pod.
    pool = getattr(pools, "_shards", {}).get(sid)
    if pool is None:
        pool = await pools.shard(sid)
    await pool.fetchval("SELECT 1")


async def pools_ready(pools, timeout_s: float = READY_SHARD_TIMEOUT_S) -> bool:
    """Readiness = "this pod can serve": at least ONE shard answers SELECT 1 within `timeout_s`.

    FINDING-304: shards are probed CONCURRENTLY, each with its own short timeout, so one hung or
    recovering shard cannot fail readiness on every pod (claims already skip an unavailable shard,
    behavior.md §3). The identity DB is deliberately NOT required: when it is down the status cache
    serves recent workers and request-level 503 + Retry-After covers the rest; failing readiness
    would only turn a partial outage into a total one. The shard list is refreshed best-effort
    (same timeout, failures ignored). Probe start order rotates per call so that, on a cold pod,
    a hung shard does not always win the pool-creation lock ahead of healthy ones."""
    async def bounded(aw):
        return await asyncio.wait_for(aw, timeout_s)

    try:
        await bounded(pools.reload_shards())
    except Exception as e:  # noqa: BLE001 — identity down/slow: keep the cached shard list
        log.info("readiness: shard list refresh skipped (%s: %s)", type(e).__name__, e)
    sids = list(pools.shard_ids())
    if not sids:
        return False
    k = next(_probe_rotation) % len(sids)
    sids = sids[k:] + sids[:k]
    pending = {asyncio.ensure_future(bounded(_probe_shard(pools, sid))): sid for sid in sids}
    try:
        while pending:
            done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            ok = False
            for t in done:   # read every finished task's exception (no "never retrieved" noise)
                sid = pending.pop(t)
                exc = t.exception()
                if exc is None:
                    ok = True
                else:
                    log.info("readiness: shard %s not answering (%s)", sid, type(exc).__name__)
            if ok:
                return True
        return False
    finally:
        for t in pending:
            t.cancel()


async def identity_routing_info(identity) -> dict:
    shards = await identity.fetch("SELECT shard_id, state FROM shards ORDER BY shard_id")
    counts = await identity.fetch("SELECT shard_id, count(*) AS n FROM bucket_shard_map GROUP BY shard_id")
    ver = await identity.fetchval("SELECT version FROM routing_version WHERE id = 1")
    mig = await identity.fetch(
        "SELECT migration_id, bucket, source_shard, target_shard, phase FROM bucket_migrations "
        "WHERE phase NOT IN ('cleaned','aborted') ORDER BY started_at")
    n = {r["shard_id"]: r["n"] for r in counts}
    return {
        "routing_version": ver,
        "shards": [{"shard_id": r["shard_id"], "state": r["state"], "buckets": n.get(r["shard_id"], 0)}
                   for r in shards],
        "migrations_in_flight": [{**dict(r), "migration_id": str(r["migration_id"])} for r in mig],
    }


# --------------------------------------------------------------------------- presigning

def presign(key: str, cfg: Settings | None = None, expires_s: int = PRESIGN_EXPIRY_S) -> str:
    """Presigned GET for `key` in bucket `{resource_prefix}-media` (LocalStack); default 5 min."""
    from corpus.common import s3
    cfg = cfg or default_settings()
    return s3.presign_get(cfg, s3.media_bucket(cfg), key, expires_s)


PRESIGN_LEASE_MARGIN_S = 60
PRESIGN_MAX_S = 7 * 24 * 3600          # SigV4 maximum


def lease_presign_ttl(lease: Lease, now: datetime | None = None) -> int:
    """Media links must outlive the lease (decisions.md #50): seconds until the lease expires plus
    a margin, never below the 5-minute default, capped at the SigV4 maximum."""
    now = now or datetime.now(timezone.utc)
    left = math.ceil((lease.expires_at - now).total_seconds())
    return max(PRESIGN_EXPIRY_S, min(PRESIGN_MAX_S, left + PRESIGN_LEASE_MARGIN_S))


def _is_key(v: str | None) -> bool:
    return bool(v) and not v.startswith(("http://", "https://"))


def presign_media(asset: AssetView, project, fn: Callable[[str], str]):
    """(asset, project brief) with every S3 key replaced by a signed URL (`fn`)."""
    updates = {f: fn(v) for f in ("thumb_url", "media_url", "work_url")
               if _is_key(v := getattr(asset, f))}
    if updates:
        asset = asset.model_copy(update=updates)
    ex = project.class_examples
    if any(_is_key(k) for e in ex.values() for k in (*e.positive, *e.negative)):
        signed = {c: e.model_copy(update={
            "positive": [fn(k) if _is_key(k) else k for k in e.positive],
            "negative": [fn(k) if _is_key(k) else k for k in e.negative]}) for c, e in ex.items()}
        project = project.model_copy(update={"class_examples": signed})
    return asset, project


def presign_lease(lease: Lease, cfg: Settings, fn: Callable[[str], str] | None = None) -> Lease:
    """The engine puts S3 keys (e.g. 'thumbs/<sha>.jpg') in AssetView.thumb_url / media_url and in
    the project brief's class_examples; anything that is not already an http(s) URL is treated as a
    key and replaced by a signed URL valid at least as long as the lease (lease_presign_ttl)."""
    if fn is None:
        ttl = lease_presign_ttl(lease)
        fn = lambda k: presign(k, cfg, ttl)   # noqa: E731
    asset, project = presign_media(lease.asset, lease.project, fn)
    return lease.model_copy(update={"asset": asset, "project": project})


# --------------------------------------------------------------------------- errors / headers


class BadRequest(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _err(status: int, code: str, message: str) -> JSONResponse:
    headers = {"Retry-After": "1"} if status == 503 else None
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status,
                        headers=headers)


def worker_id_dep(request: Request) -> UUID:
    raw = request.headers.get("x-worker-id")
    if not raw:
        raise BadRequest("missing X-Worker-Id header")
    try:
        return UUID(raw)
    except ValueError:
        raise BadRequest("X-Worker-Id must be a UUID") from None


def admin_dep(request: Request) -> None:
    if request.headers.get("x-admin") != "1":
        raise CorpusError("admin only", ErrorCode.WORKER_NOT_ALLOWED)


def idem_dep(request: Request) -> str:
    key = request.headers.get("idempotency-key")
    if not key:
        raise BadRequest("missing Idempotency-Key header")
    if not 1 <= len(key) <= 128:
        raise BadRequest("Idempotency-Key must be 1..128 characters")
    return key


def task_ref_dep(task_ref: str) -> str:
    try:
        parse_task_ref(task_ref)
    except ValueError:
        raise NotFound(f"task {task_ref}") from None
    return task_ref


def admin_worker_dep(request: Request) -> UUID:
    wid = worker_id_dep(request)
    admin_dep(request)
    return wid


# --------------------------------------------------------------------------- app


def _flag_shutdown_on_sigterm(app: FastAPI) -> None:
    """Chain a SIGTERM handler (after uvicorn's) that makes /readyz return 503 at once."""
    try:
        prev = signal.getsignal(signal.SIGTERM)

        def handler(signum, frame):
            app.state.shutting_down = True
            if callable(prev):
                prev(signum, frame)
        signal.signal(signal.SIGTERM, handler)
    except ValueError:   # not the main thread (tests, embedded use)
        pass


def create_app(settings: Settings | None = None, services: Services | None = None) -> FastAPI:
    cfg = settings or default_settings()
    registry = CollectorRegistry()
    req_total = Counter("corpus_api_requests_total", "HTTP requests",
                        ["route", "method", "status", "shard"], registry=registry)
    req_secs = Histogram("corpus_api_request_seconds", "HTTP request latency",
                         ["route", "method", "shard"], registry=registry,
                         buckets=(.005, .01, .025, .05, .1, .25, .5, 1, 2.5, 5, 10))
    in_flight = Gauge("corpus_api_in_flight", "In-flight requests", registry=registry)
    err_total = Counter("corpus_api_errors_total", "Error responses by code",
                        ["code"], registry=registry)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        _flag_shutdown_on_sigterm(app)
        if app.state.services is None:
            app.state.services = await build_services(cfg)
        try:
            yield
        finally:
            await app.state.services.close()

    app = FastAPI(title="Corpus labeling API", version="0.1.0", lifespan=lifespan)
    app.state.services = services
    app.state.shutting_down = False
    app.state.registry = registry
    app.state.settings = cfg

    def svc(request: Request) -> Services:
        s = request.app.state.services
        if s is None:
            raise Unavailable("services not started")
        return s

    async def shard_label(request: Request, task_ref: str | None) -> str:
        if not task_ref:
            return "all"
        try:
            s = request.app.state.services
            bucket, _ = parse_task_ref(task_ref)
            return await s.router.shard_for_bucket(bucket) if s.router is not None else "unknown"
        except Exception:  # noqa: BLE001
            return "unknown"

    # ---- middleware: metrics + last-resort 500 ----
    @app.middleware("http")
    async def observe(request: Request, call_next):
        t0 = time.perf_counter()
        in_flight.inc()
        try:
            response = await call_next(request)
        except Exception as e:  # noqa: BLE001
            if isinstance(map_db_error(e), Unavailable) or is_connection_death(e):
                # FINDING-202/305: a raw connection error that escaped a service (identity down on
                # a ladder read; a shard crashing mid-transaction → AdminShutdownError followed by
                # InterfaceError/InternalClientError) is UNAVAILABLE (retryable), not INTERNAL.
                log.warning("unreachable dependency on %s %s: %s", request.method,
                            request.url.path, e)
                err_total.labels(ErrorCode.UNAVAILABLE.value).inc()
                response = _err(503, ErrorCode.UNAVAILABLE.value, "dependency unreachable, retry")
            else:
                log.exception("unhandled error on %s %s", request.method, request.url.path)
                err_total.labels(INTERNAL).inc()
                response = _err(500, INTERNAL, "internal error")
        finally:
            in_flight.dec()
        if response.status_code == 503 and "retry-after" not in response.headers:
            response.headers["Retry-After"] = "1"   # every 503 carries Retry-After (§11)
        route = request.scope.get("route")
        path = getattr(route, "path", None) or "unmatched"
        shard = getattr(request.state, "shard", "all")
        req_total.labels(path, request.method, str(response.status_code), shard).inc()
        req_secs.labels(path, request.method, shard).observe(time.perf_counter() - t0)
        return response

    # ---- exception handlers ----
    @app.exception_handler(BadRequest)
    async def _bad(_: Request, e: BadRequest):
        err_total.labels(BAD_REQUEST).inc()
        return _err(400, BAD_REQUEST, e.message)

    @app.exception_handler(CorpusError)
    async def _corpus(_: Request, e: CorpusError):
        if isinstance(e, WrongShard):   # must never escape (router retries); surface as retryable
            err_total.labels(ErrorCode.UNAVAILABLE.value).inc()
            return _err(503, ErrorCode.UNAVAILABLE.value, "routing in flux, retry with the same key")
        err_total.labels(e.code.value).inc()
        return _err(HTTP_STATUS[e.code], e.code.value, str(e))

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, e: RequestValidationError):
        err_total.labels(ErrorCode.INVALID_PAYLOAD.value).inc()
        msg = "; ".join(f"{'.'.join(str(p) for p in x['loc'])}: {x['msg']}" for x in e.errors()[:5])
        return _err(422, ErrorCode.INVALID_PAYLOAD.value, msg)

    def replay_hdr(response: Response, replayed: bool) -> None:
        if replayed:
            response.headers["Idempotent-Replay"] = "true"

    # ---- ops ----
    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz(request: Request):
        s = request.app.state.services
        ok = False
        if request.app.state.shutting_down:   # SIGTERM seen: drop out of endpoints immediately
            return _err(503, ErrorCode.UNAVAILABLE.value, "shutting down")
        if s is not None:
            try:
                ok = True if s.ready is None else await s.ready()
            except Exception:  # noqa: BLE001
                log.warning("readiness check failed", exc_info=True)
        if not ok:
            return _err(503, ErrorCode.UNAVAILABLE.value, "not ready")
        return {"status": "ready"}

    @app.get("/metrics")
    async def metrics():
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    # ---- worker routes ----
    @app.post("/v1/tasks/claim", response_model=Lease)
    async def claim(req: ClaimRequest, request: Request, wid: UUID = Depends(worker_id_dep)):
        s = svc(request)
        lease = await s.engine.claim(wid, req)
        if lease is None:
            return Response(status_code=204)
        request.state.shard = await shard_label(request, lease.task_ref)
        return presign_lease(lease, cfg)

    @app.post("/v1/tasks/{task_ref}/submit", response_model=SubmitResult)
    async def submit(req: SubmitRequest, request: Request, response: Response,
                     wid: UUID = Depends(worker_id_dep), key: str = Depends(idem_dep),
                     task_ref: str = Depends(task_ref_dep)):
        request.state.shard = await shard_label(request, task_ref)
        result, replayed = await svc(request).engine.submit(wid, task_ref, key, req)
        replay_hdr(response, replayed)
        return result

    @app.post("/v1/reviews/{task_ref}/decide", response_model=ReviewResult)
    async def decide(req: ReviewRequest, request: Request, response: Response,
                     wid: UUID = Depends(worker_id_dep), key: str = Depends(idem_dep),
                     task_ref: str = Depends(task_ref_dep)):
        request.state.shard = await shard_label(request, task_ref)
        result, replayed = await svc(request).reviews.decide(wid, task_ref, key, req)
        replay_hdr(response, replayed)
        return result

    @app.post("/v1/reviews/{task_ref}/preview-fix", response_model=PreviewFixResult)
    async def preview_fix(req: PreviewFixRequest, request: Request,
                          wid: UUID = Depends(worker_id_dep),
                          task_ref: str = Depends(task_ref_dep)):
        request.state.shard = await shard_label(request, task_ref)
        return await svc(request).reviews.preview_fix(wid, task_ref, req)

    @app.post("/v1/tasks/{task_ref}/release")
    async def release(body: dict[str, Any], request: Request, response: Response,
                      wid: UUID = Depends(worker_id_dep), key: str = Depends(idem_dep),
                      task_ref: str = Depends(task_ref_dep)):
        token = body.get("lease_token")
        if not isinstance(token, int) or isinstance(token, bool):
            raise CorpusError("lease_token (integer) required", ErrorCode.INVALID_PAYLOAD)
        skip = body.get("skip", False)
        reason = body.get("reason")
        if not isinstance(skip, bool):
            raise CorpusError("skip must be true or false", ErrorCode.INVALID_PAYLOAD)
        if reason is not None and reason not in SKIP_REASONS:
            raise CorpusError(f"reason must be one of {', '.join(SKIP_REASONS)}", ErrorCode.INVALID_PAYLOAD)
        request.state.shard = await shard_label(request, task_ref)
        if skip:
            replayed = await svc(request).engine.release(wid, task_ref, key, token, skip=True,
                                                         reason=reason or "other")
        else:
            replayed = await svc(request).engine.release(wid, task_ref, key, token)
        replay_hdr(response, bool(replayed))   # FINDING-203
        out: dict[str, Any] = {"task_ref": task_ref, "released": True}
        if skip:
            out["skipped"] = True
        return out

    # ---- labeler: me, feedback (decisions.md #75-#78) ----
    def workers(request: Request) -> WorkerService:
        w = svc(request).workers
        if w is None:
            raise Unavailable("worker service not configured")
        return w

    @app.get("/v1/workers/me", response_model=WorkerMe)
    async def me(request: Request, wid: UUID = Depends(worker_id_dep), project_id: UUID | None = None):
        s = svc(request)
        if s.workers is None:
            return WorkerMe(**(await s.ladder.get_worker(wid)).model_dump())
        return await s.workers.me(wid, project_id)

    @app.post("/v1/workers/me/timezone", response_model=TimezoneResult)
    async def set_timezone(req: TimezoneRequest, request: Request, wid: UUID = Depends(worker_id_dep)):
        return await workers(request).set_timezone(wid, req.tz)

    @app.get("/v1/workers/me/feedback", response_model=FeedbackPage)
    async def my_feedback(request: Request, wid: UUID = Depends(worker_id_dep),
                          limit: int = Query(20, ge=1, le=100), cursor: str | None = None):
        return await workers(request).feedback(wid, limit, cursor)

    @app.post("/v1/workers/me/feedback/seen", response_model=FeedbackSeenResult)
    async def feedback_seen(request: Request, wid: UUID = Depends(worker_id_dep)):
        raw = await request.body()
        req = FeedbackSeenRequest.model_validate_json(raw) if raw.strip() else FeedbackSeenRequest()
        return await workers(request).mark_feedback_seen(wid, req.up_to)

    @app.get("/v1/workers/me/feedback/{task_ref}", response_model=FeedbackDetail)
    async def my_feedback_detail(request: Request, wid: UUID = Depends(worker_id_dep),
                                 task_ref: str = Depends(task_ref_dep)):
        request.state.shard = await shard_label(request, task_ref)
        d = await workers(request).feedback_detail(wid, task_ref)
        asset, project = presign_media(d.asset, d.project, lambda k: presign(k, cfg, 900))
        return d.model_copy(update={"asset": asset, "project": project})

    @app.get("/v1/workers/me/reviewer-calls", response_model=ReviewerCalls)
    async def my_reviewer_calls(request: Request, wid: UUID = Depends(worker_id_dep),
                                limit: int = Query(20, ge=1, le=100), cursor: str | None = None):
        return await workers(request).reviewer_calls(wid, limit, cursor)

    # ---- admin routes ----
    def decisions(request: Request) -> DecisionService:
        d = svc(request).decisions
        if d is None:
            raise Unavailable("decision service not configured")
        return d

    @app.get("/v1/admin/disputes", dependencies=[Depends(admin_dep)],
             response_model=list[DisputeView] | DisputePage)
    async def disputes(request: Request, limit: int = Query(50, ge=1, le=1000),
                       kind: DisputeKind | None = None, state: str = Query("open"),
                       cursor: str | None = None):
        if state not in ("open", "resolved"):
            raise CorpusError("state must be open or resolved", ErrorCode.INVALID_PAYLOAD)
        if state == "resolved":
            return await decisions(request).list_resolved_disputes(limit, cursor, kind)
        if cursor is not None:
            raise CorpusError("cursor is only for state=resolved", ErrorCode.INVALID_PAYLOAD)
        return await svc(request).admin.list_open_disputes(limit, kind)

    @app.get("/v1/admin/disputes/{dispute_ref}", response_model=DisputeDetail,
             dependencies=[Depends(admin_dep)])
    async def dispute_detail(dispute_ref: str, request: Request):
        return await decisions(request).get_dispute(dispute_ref)

    # ---- admin: decision cards / Rapid Resolve (decisions.md #57) ----
    def card_ref_dep(card_ref: str) -> str:
        from corpus.common.ids import parse_card_ref
        try:
            parse_card_ref(card_ref)
        except ValueError:
            raise NotFound(f"card {card_ref}") from None
        return card_ref

    @app.get("/v1/admin/decisions", response_model=DecisionList)
    async def decision_cards(request: Request, wid: UUID = Depends(admin_worker_dep),
                             order: str = Query("oldest"), project_id: UUID | None = None,
                             labeler_id: UUID | None = None, kind: CardType | None = None,
                             class_pair: str | None = None, limit: int = Query(20, ge=1, le=50),
                             exclude: str | None = None):
        ex = [x for x in exclude.split(",") if x] if exclude else None
        return await decisions(request).list_cards(
            wid, order=order, project_id=project_id, labeler_id=labeler_id, kind=kind,
            class_pair=class_pair, limit=limit, exclude=ex)

    @app.post("/v1/admin/decisions/bulk", response_model=BulkResult)
    async def decision_bulk(req: BulkRequest, request: Request, wid: UUID = Depends(admin_worker_dep)):
        # a dry run writes nothing, so it needs no Idempotency-Key (decisions.md #84)
        key = None if req.dry_run else idem_dep(request)
        return await decisions(request).bulk(wid, key, req)

    @app.post("/v1/admin/decisions/{card_ref}/hold", response_model=DecisionHoldResult)
    async def decision_hold(request: Request, wid: UUID = Depends(admin_worker_dep),
                            card_ref: str = Depends(card_ref_dep)):
        return await decisions(request).hold(wid, card_ref)

    @app.post("/v1/admin/decisions/{card_ref}/resolve", response_model=DecisionResolveResult)
    async def decision_resolve(req: DecisionResolveRequest, request: Request, response: Response,
                               wid: UUID = Depends(admin_worker_dep), key: str = Depends(idem_dep),
                               card_ref: str = Depends(card_ref_dep)):
        result, replayed = await decisions(request).resolve(wid, card_ref, key, req)
        replay_hdr(response, replayed)
        return result

    @app.get("/v1/admin/stats/resolve", response_model=ResolveStats, dependencies=[Depends(admin_dep)])
    async def resolve_stats(request: Request):
        return await decisions(request).stats()

    @app.post("/v1/admin/disputes/{dispute_ref}/resolve", response_model=ResolveResult)
    async def resolve(dispute_ref: str, req: ResolveRequest, request: Request, response: Response,
                      wid: UUID = Depends(admin_worker_dep), key: str = Depends(idem_dep)):
        result, replayed = await svc(request).admin.resolve(wid, dispute_ref, key, req)
        replay_hdr(response, replayed)
        return result

    # ---- admin: projects (decisions.md #51) ----
    def projects(request: Request) -> ProjectService:
        p = svc(request).projects
        if p is None:
            raise Unavailable("project service not configured")
        return p

    def project_id_dep(project_id: str) -> UUID:
        try:
            return UUID(project_id)
        except ValueError:
            raise NotFound(f"project {project_id}") from None

    @app.post("/v1/admin/projects", response_model=ProjectConfig)
    async def create_project(req: ProjectCreate, request: Request, response: Response,
                             wid: UUID = Depends(admin_worker_dep), key: str = Depends(idem_dep)):
        cfg_, replayed = await projects(request).create(wid, key, req)
        replay_hdr(response, replayed)
        return cfg_

    @app.get("/v1/admin/projects", response_model=list[ProjectConfig],
             dependencies=[Depends(admin_dep)])
    async def list_projects(request: Request, status: str | None = Query(None)):
        if status is not None and status not in ("draft", "active", "archived"):
            raise CorpusError("status must be draft, active or archived", ErrorCode.INVALID_PAYLOAD)
        return await projects(request).list(status)

    @app.get("/v1/admin/projects/{project_id}", response_model=ProjectConfig,
             dependencies=[Depends(admin_dep)])
    async def get_project_route(request: Request, pid: UUID = Depends(project_id_dep)):
        return await projects(request).get(pid)

    @app.patch("/v1/admin/projects/{project_id}", response_model=ProjectConfig)
    async def patch_project(req: ProjectPatch, request: Request,
                            wid: UUID = Depends(admin_worker_dep),
                            pid: UUID = Depends(project_id_dep)):
        return await projects(request).patch(wid, pid, req)

    @app.post("/v1/admin/projects/{project_id}/gold-uploads", response_model=UploadTicket,
              dependencies=[Depends(admin_dep)])
    async def gold_upload(req: GoldUploadRequest, request: Request,
                          pid: UUID = Depends(project_id_dep)):
        return await projects(request).gold_upload(pid, req)

    @app.post("/v1/admin/projects/{project_id}/class-examples", response_model=ClassExampleTicket,
              dependencies=[Depends(admin_dep)])
    async def class_example_upload(req: ClassExampleUploadRequest, request: Request,
                                   pid: UUID = Depends(project_id_dep)):
        return await projects(request).class_example_upload(pid, req)

    # ---- admin: progress and export (decisions.md #81-#83) ----
    @app.get("/v1/admin/progress", response_model=ProgressReport, dependencies=[Depends(admin_dep)])
    async def progress_report(request: Request, project_id: UUID | None = None,
                              days: int = Query(14, ge=1, le=90)):
        p = svc(request).progress
        if p is None:
            raise Unavailable("progress service not configured")
        return await p.progress(project_id=project_id, days=days)

    def exports(request: Request) -> ExportService:
        e = svc(request).exports
        if e is None:
            raise Unavailable("export service not configured")
        return e

    @app.post("/v1/admin/exports", response_model=ExportJob)
    async def start_export(req: ExportRequest, request: Request, response: Response,
                           wid: UUID = Depends(admin_worker_dep), key: str = Depends(idem_dep)):
        job, replayed = await exports(request).create(wid, key, req)
        replay_hdr(response, replayed)
        return job

    @app.get("/v1/admin/exports", response_model=ExportList, dependencies=[Depends(admin_dep)])
    async def list_exports(request: Request, project_id: UUID | None = None,
                           limit: int = Query(20, ge=1, le=50)):
        return await exports(request).list(project_id, limit)

    @app.get("/v1/admin/exports/{job_id}", response_model=ExportJob, dependencies=[Depends(admin_dep)])
    async def get_export(request: Request, job_id: str):
        try:
            jid = UUID(job_id)
        except ValueError:
            raise NotFound(f"export job {job_id}") from None
        return await exports(request).get(jid)

    @app.post("/v1/admin/workers", response_model=WorkerStatusView, dependencies=[Depends(admin_dep)])
    async def create_worker(req: CreateWorker, request: Request):
        return await svc(request).ladder.create_worker(req)

    def worker_id_path(worker_id: str) -> UUID:
        try:
            return UUID(worker_id)
        except ValueError:
            raise NotFound(f"worker {worker_id}") from None

    @app.get("/v1/admin/workers", response_model=WorkerPage, dependencies=[Depends(admin_dep)])
    async def list_workers(request: Request, status: str | None = None, country: str | None = None,
                           flagged: bool | None = None, q: str | None = Query(None, max_length=100),
                           limit: int = Query(50, ge=1, le=200), cursor: str | None = None):
        try:
            st = WorkerStatus(status) if status else None
        except ValueError:
            raise CorpusError("unknown status", ErrorCode.INVALID_PAYLOAD) from None
        return await workers(request).list_workers(status=st, country=country, q=q, flagged=flagged,
                                                   limit=limit, cursor=cursor)

    @app.get("/v1/admin/workers/{worker_id}", response_model=WorkerDetail,
             dependencies=[Depends(admin_dep)])
    async def worker_detail(request: Request, wid: UUID = Depends(worker_id_path)):
        return await workers(request).get_worker_detail(wid)

    @app.get("/v1/admin/workers/{worker_id}/history", response_model=HistoryPage,
             dependencies=[Depends(admin_dep)])
    async def worker_history(request: Request, wid: UUID = Depends(worker_id_path),
                             limit: int = Query(50, ge=1, le=200), cursor: str | None = None):
        return await workers(request).history(wid, limit, cursor)

    @app.post("/v1/admin/workers/{worker_id}/status", response_model=WorkerActionResult)
    async def worker_status_action(req: WorkerStatusAction, request: Request, response: Response,
                                   admin: UUID = Depends(admin_worker_dep),
                                   key: str = Depends(idem_dep), wid: UUID = Depends(worker_id_path)):
        result, replayed = await workers(request).set_status(admin, wid, key, req)
        replay_hdr(response, replayed)
        return result

    @app.get("/v1/admin/routing", dependencies=[Depends(admin_dep)])
    async def routing(request: Request):
        s = svc(request)
        if s.routing_info is None:
            raise Unavailable("routing info unavailable")
        return await s.routing_info()

    return app
