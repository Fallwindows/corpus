"""FINDING-304 (readiness must not couple the fleet to one shard / identity) and FINDING-305
(connection death mid-request → 503 UNAVAILABLE + Retry-After, never 500)."""
from __future__ import annotations

import asyncio
import time
import uuid

import asyncpg
import httpx
import pytest

import corpus.common.db as dbmod
from corpus.api.app import create_app, pools_ready
from corpus.api.fakes import make_fake_services
from corpus.common.config import Settings
from corpus.common.db import Pools

# ------------------------------------------------------------------ fakes for 304


class FakePool:
    def __init__(self, behavior: str = "ok"):
        self.behavior = behavior   # ok | hang | raise
        self.calls = 0

    async def fetchval(self, sql: str):
        self.calls += 1
        if self.behavior == "hang":
            await asyncio.sleep(3600)
        if self.behavior == "raise":
            raise asyncpg.CannotConnectNowError("the database system is starting up")
        return 1


class FakeIdentity(FakePool):
    async def fetch(self, sql: str):
        if self.behavior == "hang":
            await asyncio.sleep(3600)
        if self.behavior == "raise":
            raise ConnectionRefusedError("identity down")
        return []


class FakePools:
    """Mimics corpus.common.db.Pools: identity, reload_shards(), shard_ids(), shard(sid)."""

    def __init__(self, shards: dict[str, FakePool], identity: str = "ok"):
        self.identity = FakeIdentity(identity)
        self._pools = shards
        self.reloads = 0

    async def reload_shards(self):
        self.reloads += 1
        await self.identity.fetch("SELECT shard_id, dsn FROM shards")
        return {s: "dsn" for s in self._pools}

    def shard_ids(self):
        return sorted(self._pools)

    async def shard(self, sid: str):
        return self._pools[sid]


async def _ready(pools, timeout_s=0.3) -> tuple[bool, float]:
    t0 = time.perf_counter()
    ok = await pools_ready(pools, timeout_s=timeout_s)
    return ok, time.perf_counter() - t0


async def test_ready_when_shard0_hangs_and_shard1_answers():
    pools = FakePools({"shard-0": FakePool("hang"), "shard-1": FakePool("ok"),
                       "shard-2": FakePool("hang")})
    for _ in range(3):    # every rotation of the probe order
        ok, dt = await _ready(pools, timeout_s=2.0)
        assert ok and dt < 1.0, dt   # first success wins; does not wait for the hung shard


async def test_ready_when_shard0_raises_and_shard1_answers():
    pools = FakePools({"shard-0": FakePool("raise"), "shard-1": FakePool("ok")})
    ok, _ = await _ready(pools)
    assert ok


async def test_not_ready_when_every_shard_hangs_bounded_time():
    pools = FakePools({f"shard-{i}": FakePool("hang") for i in range(4)})
    ok, dt = await _ready(pools, timeout_s=0.2)
    assert not ok and dt < 0.8, dt   # one per-shard timeout (concurrent), not 4 sequential


@pytest.mark.parametrize("identity", ["hang", "raise"])
async def test_identity_down_does_not_fail_readiness(identity):
    pools = FakePools({"shard-0": FakePool("ok"), "shard-1": FakePool("hang")}, identity=identity)
    ok, dt = await _ready(pools, timeout_s=0.2)
    assert ok and dt < 0.6, dt
    assert pools.identity.calls == 0   # identity SELECT 1 is no longer part of readiness


async def test_no_shards_known_is_not_ready():
    assert not (await _ready(FakePools({})))[0]


async def test_cold_pod_hung_create_pool_does_not_block_forever(monkeypatch):
    """Real Pools: shard pools are created lazily under ONE lock. With shard-0's create_pool hung
    on a cold pod, the rotating probe order must still let shard-1 get created within
    len(shards) consecutive probes."""
    created: list[str] = []

    async def fake_create_pool(dsn, cfg=None, **kw):
        if "shard0" in dsn:
            await asyncio.sleep(3600)
        created.append(dsn)
        return FakePool("ok")

    monkeypatch.setattr(dbmod, "create_pool", fake_create_pool)
    pools = Pools("postgresql://unused@127.0.0.1:16531/x", Settings())
    pools._dsns = {"shard-0": "postgresql://h/shard0", "shard-1": "postgresql://h/shard1"}
    # identity is None → reload_shards fails → readiness keeps the cached list
    results = [await pools_ready(pools, timeout_s=0.2) for _ in range(2)]
    assert any(results), results
    assert created == ["postgresql://h/shard1"]
    assert await pools_ready(pools, timeout_s=0.2)   # warm now: the existing pool answers at once


async def test_readyz_http_ready_with_one_hung_shard():
    svc = make_fake_services()
    pools = FakePools({"shard-0": FakePool("hang"), "shard-1": FakePool("ok")}, identity="hang")
    svc.ready = lambda: pools_ready(pools)
    app = create_app(Settings(resource_prefix="t"), services=svc)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/readyz")
        assert r.status_code == 200, r.text
        assert (await c.get("/healthz")).json() == {"status": "ok"}   # liveness stays local


# ------------------------------------------------------------------ 305: HTTP mapping


def _with_context(outer: BaseException, inner: BaseException, cause: bool = False) -> BaseException:
    if cause:
        outer.__cause__ = inner
    else:
        outer.__context__ = inner
    return outer


DEATH = [
    asyncpg.AdminShutdownError("terminating connection due to unexpected postmaster exit"),
    asyncpg.CrashShutdownError("crash"),
    asyncpg.ConnectionDoesNotExistError("connection was closed in the middle of operation"),
    asyncpg.ConnectionFailureError("x"),
    asyncpg.PostgresConnectionError("x"),
    asyncpg.CannotConnectNowError("the database system is starting up"),
    asyncpg.InterfaceError("cannot call Transaction.__aexit__(): the underlying connection is closed"),
    asyncpg.InterfaceError("connection is closed"),
    asyncpg.InternalClientError("cannot switch to state 12; another operation (2) is in progress"),
    _with_context(asyncpg.InterfaceError("weird"),
                  asyncpg.AdminShutdownError("terminating connection")),
    _with_context(asyncpg.InternalClientError("weird"), ConnectionResetError("reset"), cause=True),
    ConnectionResetError("reset by peer"),
    ConnectionRefusedError("refused"),
    BrokenPipeError("pipe"),
    OSError("no route to host"),
    TimeoutError("connect timed out"),
    asyncio.TimeoutError(),
]

NOT_DEATH = [
    RuntimeError("boom"),
    KeyError("x"),
    asyncpg.DataError("invalid input for query argument $1"),            # InterfaceError subclass
    asyncpg.InterfaceError("cannot perform operation: another operation is in progress"),
    asyncpg.InternalClientError("PoolConnectionHolder.acquire() called twice"),
    _with_context(KeyError("bug while handling"), ConnectionResetError("reset")),
    asyncpg.QueryCanceledError("canceling statement due to user request"),
]


@pytest.fixture
async def faulty():
    svc = make_fake_services()
    app = create_app(Settings(resource_prefix="t"), services=svc)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                 base_url="http://t") as c:
        yield svc, c


def _hdr(**kw):
    return {"X-Worker-Id": str(uuid.uuid4()), "Idempotency-Key": "k1", **kw}


@pytest.mark.parametrize("exc", DEATH, ids=lambda e: f"{type(e).__name__}:{str(e)[:30]}")
async def test_connection_death_is_503_retry_after(faulty, exc):
    svc, c = faulty
    svc.engine.fail_next = exc
    r = await c.post("/v1/tasks/claim", json={"project_id": str(uuid.uuid4())}, headers=_hdr())
    assert r.status_code == 503, r.text
    assert r.json()["error"]["code"] == "UNAVAILABLE"
    assert r.headers["Retry-After"] == "1"


@pytest.mark.parametrize("exc", NOT_DEATH, ids=lambda e: f"{type(e).__name__}:{str(e)[:30]}")
async def test_programming_errors_stay_500(faulty, exc):
    svc, c = faulty
    svc.engine.fail_next = exc
    r = await c.post("/v1/tasks/claim", json={"project_id": str(uuid.uuid4())}, headers=_hdr())
    assert r.status_code == 500 and r.json()["error"]["code"] == "INTERNAL", r.text


async def test_connection_death_on_submit_and_release(faulty):
    from corpus.common.ids import task_ref
    svc, c = faulty
    ref = task_ref(7, uuid.uuid4())
    svc.engine.fail_next = asyncpg.InterfaceError(
        "cannot call Transaction.__aexit__(): the underlying connection is closed")
    r = await c.post(f"/v1/tasks/{ref}/submit", headers=_hdr(),
                     json={"lease_token": 1, "schema_id": "bbox", "schema_version": 1,
                           "payload": {"boxes": []}})
    assert r.status_code == 503 and r.headers["Retry-After"] == "1", r.text
    svc.engine.fail_next = asyncpg.InternalClientError("cannot switch to state 12; another operation (2) is in progress")
    r = await c.post(f"/v1/tasks/{ref}/release", headers=_hdr(), json={"lease_token": 1})
    assert r.status_code == 503 and r.headers["Retry-After"] == "1", r.text
