"""Corpus API: the composition root (wiring.md). Stateless FastAPI over the service protocols.

    uvicorn corpus.api.app:create_app --factory --port 16800

`create_app(settings, services=...)` accepts a pre-built `Services` (tests inject fakes); without it
the lifespan calls `build_services(settings)`, which imports the Pg* implementations lazily.
"""
from __future__ import annotations

import asyncio
import itertools
import logging
import os
import signal
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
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
from corpus.contracts.interfaces import (AdminService, ClaimRequest, CreateWorker, DisputeKind,
                                         DisputeView, Lease, Ladder, ReviewRequest, ReviewResult,
                                         ReviewService, ResolveRequest, ResolveResult, SubmitRequest,
                                         SubmitResult, TaskEngine, WorkerStatusView)
from corpus.core.routing.router import map_db_error

log = logging.getLogger("corpus.api")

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
    from corpus.core.review import PgAdminService, PgReviewService   # review-consensus
    from corpus.identity import PgLadder                              # ladder-identity

    pools, redis, router, cache, engine, close = await build_engine_stack(cfg)
    reviews = PgReviewService(pools, router, cache, cfg)
    os_client = None
    if os.environ.get("CORPUS_API_OPENSEARCH") == "1":
        from opensearchpy import AsyncOpenSearch
        os_client = AsyncOpenSearch(hosts=[cfg.opensearch_url])
    admin = PgAdminService(pools, router, os_client, cfg)
    ladder = PgLadder(pools, router, redis, cfg)
    svc = Services(engine=engine, reviews=reviews, admin=admin, ladder=ladder, router=router,
                   pools=pools, redis=redis, closers=[close])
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

_S3 = None


def _s3(cfg: Settings):
    global _S3
    if _S3 is None:
        import boto3
        from botocore.config import Config
        _S3 = boto3.client(
            "s3", endpoint_url=cfg.aws_endpoint, region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
            aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_ID", "test"),
            aws_secret_access_key=os.environ.get("AWS_SECRET_ACCESS_KEY", "test"),
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"}))
    return _S3


def presign(key: str, cfg: Settings | None = None) -> str:
    """5-minute presigned GET for `key` in bucket `{resource_prefix}-media` (LocalStack)."""
    cfg = cfg or default_settings()
    return _s3(cfg).generate_presigned_url(
        "get_object", Params={"Bucket": f"{cfg.resource_prefix}-media", "Key": key},
        ExpiresIn=PRESIGN_EXPIRY_S)


def presign_lease(lease: Lease, cfg: Settings, fn: Callable[[str], str] | None = None) -> Lease:
    """The engine puts S3 keys (e.g. 'thumbs/<sha>.jpg') in AssetView.thumb_url / media_url;
    anything that is not already an http(s) URL is treated as a key and replaced by a signed URL."""
    fn = fn or (lambda k: presign(k, cfg))
    updates = {f: fn(v) for f in ("thumb_url", "media_url")
               if (v := getattr(lease.asset, f)) and not v.startswith(("http://", "https://"))}
    if not updates:
        return lease
    return lease.model_copy(update={"asset": lease.asset.model_copy(update=updates)})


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

    @app.post("/v1/tasks/{task_ref}/release")
    async def release(body: dict[str, Any], request: Request, response: Response,
                      wid: UUID = Depends(worker_id_dep), key: str = Depends(idem_dep),
                      task_ref: str = Depends(task_ref_dep)):
        token = body.get("lease_token")
        if not isinstance(token, int) or isinstance(token, bool):
            raise CorpusError("lease_token (integer) required", ErrorCode.INVALID_PAYLOAD)
        request.state.shard = await shard_label(request, task_ref)
        replayed = await svc(request).engine.release(wid, task_ref, key, token)
        replay_hdr(response, bool(replayed))   # FINDING-203
        return {"task_ref": task_ref, "released": True}

    @app.get("/v1/workers/me", response_model=WorkerStatusView)
    async def me(request: Request, wid: UUID = Depends(worker_id_dep)):
        return await svc(request).ladder.get_worker(wid)

    # ---- admin routes ----
    @app.get("/v1/admin/disputes", response_model=list[DisputeView],
             dependencies=[Depends(admin_dep)])
    async def disputes(request: Request, limit: int = Query(50, ge=1, le=1000),
                       kind: DisputeKind | None = None):
        return await svc(request).admin.list_open_disputes(limit, kind)

    @app.post("/v1/admin/disputes/{dispute_ref}/resolve", response_model=ResolveResult)
    async def resolve(dispute_ref: str, req: ResolveRequest, request: Request, response: Response,
                      wid: UUID = Depends(admin_worker_dep), key: str = Depends(idem_dep)):
        result, replayed = await svc(request).admin.resolve(wid, dispute_ref, key, req)
        replay_hdr(response, replayed)
        return result

    @app.post("/v1/admin/workers", response_model=WorkerStatusView, dependencies=[Depends(admin_dep)])
    async def create_worker(req: CreateWorker, request: Request):
        return await svc(request).ladder.create_worker(req)

    @app.get("/v1/admin/routing", dependencies=[Depends(admin_dep)])
    async def routing(request: Request):
        s = svc(request)
        if s.routing_info is None:
            raise Unavailable("routing info unavailable")
        return await s.routing_info()

    return app
