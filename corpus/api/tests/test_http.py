"""HTTP-layer tests with in-memory fakes (httpx ASGI transport)."""
from __future__ import annotations

import uuid

import httpx
import pytest

from corpus.api.app import create_app, presign_lease
from corpus.api.fakes import make_fake_services
from corpus.common.config import Settings
from corpus.common.errors import ErrorCode, Unavailable, WrongShard
from corpus.common.ids import task_ref

W = str(uuid.uuid4())
ADMIN = {"X-Worker-Id": W, "X-Admin": "1"}


def H(key: str | None = None, worker: str | None = W, **extra) -> dict:
    h = dict(extra)
    if worker:
        h["X-Worker-Id"] = worker
    if key:
        h["Idempotency-Key"] = key
    return h


@pytest.fixture
def svc():
    return make_fake_services()


@pytest.fixture
async def client(svc):
    app = create_app(Settings(resource_prefix="t"), services=svc)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                 base_url="http://t") as c:
        c.app = app
        yield c


def submit_body(lease, **kw):
    return {"lease_token": lease.lease_token, "schema_id": "bbox", "schema_version": 1,
            "payload": {"boxes": []}, **kw}


async def claim(client, svc, **kw):
    lease = svc.engine.add_task(**kw)
    r = await client.post("/v1/tasks/claim", json={"project_id": str(lease.project_id)}, headers=H())
    return lease, r


def err(r):
    return r.json()["error"]["code"]


# ------------------------------------------------------------------ ops


async def test_health_ready_metrics(client):
    assert (await client.get("/healthz")).json() == {"status": "ok"}
    assert (await client.get("/readyz")).status_code == 200
    m = await client.get("/metrics")
    assert m.status_code == 200 and "corpus_api_requests_total" in m.text


async def test_ready_503_when_not_ready(svc):
    async def no() -> bool:
        return False
    svc.ready = no
    app = create_app(services=svc)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/readyz")
    assert r.status_code == 503 and err(r) == "UNAVAILABLE"


async def test_ready_503_once_shutting_down(svc):
    app = create_app(services=svc)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.get("/readyz")).status_code == 200
        app.state.shutting_down = True
        r = await c.get("/readyz")
        assert r.status_code == 503 and err(r) == "UNAVAILABLE"
        assert (await c.get("/healthz")).status_code == 200   # liveness unaffected


def test_sigterm_sets_shutdown_flag_and_chains():
    import signal
    from corpus.api.app import _flag_shutdown_on_sigterm
    seen = []
    old = signal.signal(signal.SIGTERM, lambda *a: seen.append(1))
    try:
        app = create_app()
        _flag_shutdown_on_sigterm(app)
        signal.raise_signal(signal.SIGTERM)
        assert app.state.shutting_down is True and seen == [1]
    finally:
        signal.signal(signal.SIGTERM, old)


async def test_metrics_count_routes_and_shards(client, svc):
    lease, r = await claim(client, svc, bucket=5)
    assert r.status_code == 200
    await client.post(f"/v1/tasks/{lease.task_ref}/submit", json=submit_body(lease), headers=H("k1"))
    await client.post(f"/v1/tasks/{lease.task_ref}/submit", json=submit_body(lease), headers=H())  # 400
    text = (await client.get("/metrics")).text
    def has(*parts):
        return any(all(p in ln for p in parts) for ln in text.splitlines())
    assert has('route="/v1/tasks/{task_ref}/submit"', 'status="200"', 'shard="shard-1"')
    assert has('route="/v1/tasks/{task_ref}/submit"', 'status="400"')
    assert has('route="/v1/tasks/claim"', 'status="200"', 'shard="shard-1"')
    assert "corpus_api_request_seconds_bucket" in text
    assert 'corpus_api_errors_total{code="BAD_REQUEST"}' in text


# ------------------------------------------------------------------ claim


async def test_claim_ok_and_204(client, svc):
    lease, r = await claim(client, svc)
    assert r.status_code == 200
    body = r.json()
    assert body["task_ref"] == lease.task_ref and body["lease_token"] == 1
    assert svc.engine.last_claim[0] == uuid.UUID(W) and svc.engine.last_claim[1].role == "labeler"
    r = await client.post("/v1/tasks/claim", json={"project_id": str(uuid.uuid4())}, headers=H())
    assert r.status_code == 204 and r.content == b""


async def test_claim_reviewer_role_and_review_payload(client, svc):
    lease = svc.engine.add_task(kind="review", label_under_review={"boxes": [1]})
    r = await client.post("/v1/tasks/claim", json={"project_id": str(lease.project_id), "role": "reviewer"},
                          headers=H())
    assert r.json()["label_under_review"] == {"boxes": [1]}
    assert svc.engine.last_claim[1].role == "reviewer"


async def test_claim_errors(client, svc):
    pid = str(uuid.uuid4())
    svc.engine.banned.add(uuid.UUID(W))
    r = await client.post("/v1/tasks/claim", json={"project_id": pid}, headers=H())
    assert r.status_code == 403 and err(r) == "WORKER_NOT_ALLOWED"
    svc.engine.banned.clear()
    for _ in range(3):
        await claim(client, svc)
    svc.engine.add_task()
    r = await client.post("/v1/tasks/claim", json={"project_id": pid}, headers=H())
    assert r.status_code == 429 and err(r) == "TOO_MANY_LEASES"


async def test_claim_bad_body_422(client):
    r = await client.post("/v1/tasks/claim", json={"project_id": "nope"}, headers=H())
    assert r.status_code == 422 and err(r) == "INVALID_PAYLOAD"
    r = await client.post("/v1/tasks/claim", json={"project_id": str(uuid.uuid4()), "role": "stakeholder"}, headers=H())
    assert r.status_code == 422


async def test_claim_presigns_s3_keys(client, svc):
    _, r = await claim(client, svc, thumb="thumbs/abc.jpg", media="orig/abc")
    a = r.json()["asset"]
    for u, key in ((a["thumb_url"], "thumbs/abc.jpg"), (a["media_url"], "orig/abc")):
        assert u.startswith("http://127.0.0.1:16566/t-media/" + key)
        # decisions.md #50: the link outlives the (10-minute) lease, not the old fixed 5 minutes
        exp = int(u.split("X-Amz-Expires=")[1].split("&")[0])
        assert 600 <= exp <= 700 and "X-Amz-Signature=" in u


def test_presign_leaves_urls_alone(svc):
    lease = svc.engine.add_task(thumb="https://cdn/x.jpg")
    out = presign_lease(lease, Settings(), fn=lambda k: "SIGNED:" + k)
    assert out.asset.thumb_url == "https://cdn/x.jpg" and out.asset.media_url is None
    lease = svc.engine.add_task(media="orig/z")
    assert presign_lease(lease, Settings(), fn=lambda k: "SIGNED:" + k).asset.media_url == "SIGNED:orig/z"


# ------------------------------------------------------------------ headers


async def test_missing_or_bad_worker_id_400(client):
    r = await client.post("/v1/tasks/claim", json={"project_id": str(uuid.uuid4())})
    assert r.status_code == 400 and err(r) == "BAD_REQUEST"
    r = await client.post("/v1/tasks/claim", json={"project_id": str(uuid.uuid4())},
                          headers={"X-Worker-Id": "not-a-uuid"})
    assert r.status_code == 400
    assert (await client.get("/v1/workers/me")).status_code == 400


async def test_idempotency_key_required_and_bounded(client, svc):
    lease, _ = await claim(client, svc)
    url = f"/v1/tasks/{lease.task_ref}/submit"
    assert (await client.post(url, json=submit_body(lease), headers=H())).status_code == 400
    assert (await client.post(url, json=submit_body(lease), headers=H("x" * 129))).status_code == 400
    r = await client.post(url, json=submit_body(lease), headers=H("x" * 128))
    assert r.status_code == 200
    # release / decide / resolve also require it
    assert (await client.post(f"/v1/tasks/{lease.task_ref}/release", json={"lease_token": 1}, headers=H())
            ).status_code == 400
    assert (await client.post(f"/v1/reviews/{lease.task_ref}/decide",
                              json={"lease_token": 1, "decision": "approve"}, headers=H())).status_code == 400
    assert (await client.post("/v1/admin/disputes/dxx/resolve", json={"resolution": "approve"},
                              headers=ADMIN)).status_code == 400


# ------------------------------------------------------------------ submit


async def test_submit_ok_replay_conflict(client, svc):
    lease, _ = await claim(client, svc)
    url = f"/v1/tasks/{lease.task_ref}/submit"
    r1 = await client.post(url, json=submit_body(lease), headers=H("k"))
    assert r1.status_code == 200 and "idempotent-replay" not in r1.headers
    assert r1.json()["next_state"] == "approved"
    r2 = await client.post(url, json=submit_body(lease), headers=H("k"))
    assert r2.status_code == 200 and r2.headers["Idempotent-Replay"] == "true"
    assert r2.json() == r1.json() and len(svc.engine.submitted) == 1
    r3 = await client.post(url, json=submit_body(lease, payload={"boxes": [1]}), headers=H("k"))
    assert r3.status_code == 409 and err(r3) == "IDEMPOTENCY_CONFLICT"


async def test_submit_error_codes(client, svc):
    lease, _ = await claim(client, svc)
    url = f"/v1/tasks/{lease.task_ref}/submit"
    r = await client.post(url, json=submit_body(lease, payload={"invalid": 1}), headers=H("a"))
    assert r.status_code == 422 and err(r) == "INVALID_PAYLOAD"
    r = await client.post(url, json=submit_body(lease, lease_token=9), headers=H("b"))
    assert r.status_code == 409 and err(r) == "LEASE_MISMATCH"
    other = str(uuid.uuid4())
    r = await client.post(url, json=submit_body(lease), headers=H("c", worker=other))
    assert r.status_code == 409 and err(r) == "LEASE_MISMATCH"
    # expired
    from datetime import datetime, timedelta, timezone
    svc.engine.leased[lease.task_ref][1].expires_at = datetime.now(timezone.utc) - timedelta(minutes=31)
    r = await client.post(url, json=submit_body(lease), headers=H("d"))
    assert r.status_code == 409 and err(r) == "LEASE_EXPIRED"
    # unknown + malformed ref
    ghost = task_ref(1, uuid.uuid4())
    r = await client.post(f"/v1/tasks/{ghost}/submit", json=submit_body(lease), headers=H("e"))
    assert r.status_code == 404 and err(r) == "NOT_FOUND"
    r = await client.post("/v1/tasks/garbage/submit", json=submit_body(lease), headers=H("f"))
    assert r.status_code == 404 and err(r) == "NOT_FOUND"
    # missing body fields
    r = await client.post(url, json={"lease_token": 1}, headers=H("g"))
    assert r.status_code == 422 and err(r) == "INVALID_PAYLOAD"


async def test_submit_invalid_state(client, svc):
    lease, _ = await claim(client, svc, kind="review")
    r = await client.post(f"/v1/tasks/{lease.task_ref}/submit", json=submit_body(lease), headers=H("a"))
    assert r.status_code == 409 and err(r) == "INVALID_STATE"


# ------------------------------------------------------------------ review / release


async def test_decide(client, svc):
    lease, _ = await claim(client, svc, kind="review")
    url = f"/v1/reviews/{lease.task_ref}/decide"
    body = {"lease_token": 1, "decision": "reject", "reason": "blurry"}
    r = await client.post(url, json=body, headers=H("r1"))
    assert r.status_code == 200
    j = r.json()
    assert j["reviewed_task_state"] == "disputed" and j["dispute_ref"].startswith("d")
    r2 = await client.post(url, json=body, headers=H("r1"))
    assert r2.headers["Idempotent-Replay"] == "true" and r2.json() == j
    r3 = await client.post(url, json={**body, "decision": "approve"}, headers=H("r1"))
    assert r3.status_code == 409 and err(r3) == "IDEMPOTENCY_CONFLICT"
    r4 = await client.post(url, json={"lease_token": 1, "decision": "maybe"}, headers=H("r2"))
    assert r4.status_code == 422
    r5 = await client.post(url, json={**body, "reason": "x" * 2001}, headers=H("r3"))
    assert r5.status_code == 422


async def test_decide_wrong_kind_and_mismatch(client, svc):
    lease, _ = await claim(client, svc, kind="label")
    r = await client.post(f"/v1/reviews/{lease.task_ref}/decide",
                          json={"lease_token": 1, "decision": "approve"}, headers=H("a"))
    assert r.status_code == 409 and err(r) == "INVALID_STATE"
    r = await client.post(f"/v1/reviews/{lease.task_ref}/decide",
                          json={"lease_token": 5, "decision": "approve"}, headers=H("b"))
    assert err(r) == "LEASE_MISMATCH"


async def test_release(client, svc):
    lease, _ = await claim(client, svc)
    url = f"/v1/tasks/{lease.task_ref}/release"
    r = await client.post(url, json={"lease_token": 7}, headers=H("a"))
    assert r.status_code == 409 and err(r) == "LEASE_MISMATCH"
    r = await client.post(url, json={}, headers=H("a"))
    assert r.status_code == 422 and err(r) == "INVALID_PAYLOAD"
    r = await client.post(url, json={"lease_token": 1}, headers=H("a"))
    assert r.status_code == 200 and r.json()["released"] is True
    assert "Idempotent-Replay" not in r.headers
    assert svc.engine.released and svc.engine.queue == [lease]
    # FINDING-203: a replay of the same key + body carries Idempotent-Replay: true
    r = await client.post(url, json={"lease_token": 1}, headers=H("a"))
    assert r.status_code == 200 and r.json() == {"task_ref": lease.task_ref, "released": True}
    assert r.headers["Idempotent-Replay"] == "true"
    assert len(svc.engine.released) == 1


# ------------------------------------------------------------------ workers / admin


async def test_workers_me_and_create(client, svc):
    wid = str(uuid.uuid4())
    r = await client.get("/v1/workers/me", headers=H(worker=wid))
    assert r.status_code == 404 and err(r) == "NOT_FOUND"
    r = await client.post("/v1/admin/workers", json={"worker_id": wid, "display_name": "Ana", "country": "MX"},
                          headers={"X-Admin": "1"})
    assert r.status_code == 200 and r.json()["status"] == "trial"
    r = await client.get("/v1/workers/me", headers=H(worker=wid))
    assert r.status_code == 200 and r.json()["worker_id"] == wid and r.json()["status_version"] == 1
    r = await client.post("/v1/admin/workers", json={"worker_id": wid, "display_name": "Ana"},
                          headers={"X-Admin": "1"})
    assert r.status_code == 200  # idempotent on worker_id
    r = await client.post("/v1/admin/workers", json={"worker_id": wid, "display_name": "A", "country": "FR"},
                          headers={"X-Admin": "1"})
    assert r.status_code == 422


async def test_admin_guard(client):
    for method, url, kw in [
        ("GET", "/v1/admin/disputes", {}), ("GET", "/v1/admin/routing", {}),
        ("POST", "/v1/admin/workers", {"json": {"worker_id": W, "display_name": "x"}}),
        ("POST", "/v1/admin/disputes/dabc/resolve", {"json": {"resolution": "approve"}}),
    ]:
        r = await client.request(method, url, headers=H("k"), **kw)
        assert r.status_code == 403 and err(r) == "WORKER_NOT_ALLOWED", url
        r = await client.request(method, url, headers=H("k", **{"X-Admin": "0"}), **kw)
        assert r.status_code == 403, url


async def test_disputes_list_and_resolve(client, svc):
    d1 = svc.admin.add_dispute(kind="review_rejected")
    svc.admin.add_dispute(kind="gold_failed")
    r = await client.get("/v1/admin/disputes", headers={"X-Admin": "1"})
    assert r.status_code == 200 and len(r.json()) == 2
    r = await client.get("/v1/admin/disputes?kind=gold_failed&limit=5", headers={"X-Admin": "1"})
    assert [d["kind"] for d in r.json()] == ["gold_failed"] and svc.admin.last_list == (5, "gold_failed")
    assert (await client.get("/v1/admin/disputes?kind=bogus", headers={"X-Admin": "1"})).status_code == 422
    assert (await client.get("/v1/admin/disputes?limit=0", headers={"X-Admin": "1"})).status_code == 422

    url = f"/v1/admin/disputes/{d1.dispute_ref}/resolve"
    body = {"resolution": "reject", "note": "bad"}
    r = await client.post(url, json=body, headers=H("a", **{"X-Admin": "1"}))
    assert r.status_code == 200 and r.json()["task_state"] == "rejected"
    r = await client.post(url, json=body, headers=H("a", **{"X-Admin": "1"}))
    assert r.headers["Idempotent-Replay"] == "true"
    r = await client.post(url, json=body, headers=H("b", **{"X-Admin": "1"}))
    assert r.status_code == 409 and err(r) == "INVALID_STATE"
    r = await client.post(url, json={"resolution": "approve"}, headers=H("a", **{"X-Admin": "1"}))
    assert err(r) == "IDEMPOTENCY_CONFLICT"
    r = await client.post("/v1/admin/disputes/dzzz/resolve", json=body, headers=H("c", **{"X-Admin": "1"}))
    assert r.status_code == 404
    # admin resolve needs a worker id
    r = await client.post(url, json=body, headers={"X-Admin": "1", "Idempotency-Key": "z"})
    assert r.status_code == 400


async def test_routing(client):
    r = await client.get("/v1/admin/routing", headers={"X-Admin": "1"})
    assert r.status_code == 200
    assert r.json()["routing_version"] == 1 and r.json()["shards"][0]["buckets"] == 4096


# ------------------------------------------------------------------ error mapping


@pytest.mark.parametrize("exc,status,code", [
    (Unavailable("shard down"), 503, "UNAVAILABLE"),
    (WrongShard("x"), 503, "UNAVAILABLE"),
    (RuntimeError("boom secret"), 500, "INTERNAL"),
    # FINDING-202: a raw connection error escaping a service is retryable, not INTERNAL
    (ConnectionRefusedError("identity secret"), 503, "UNAVAILABLE"),
])
async def test_error_mapping(client, svc, exc, status, code):
    svc.engine.fail_next = exc
    r = await client.post("/v1/tasks/claim", json={"project_id": str(uuid.uuid4())}, headers=H())
    assert r.status_code == status and err(r) == code
    assert "secret" not in r.text and "WRONG_SHARD" not in r.text
    if status == 503:
        assert r.headers["Retry-After"] == "1"
    # next call fine
    assert (await client.post("/v1/tasks/claim", json={"project_id": str(uuid.uuid4())}, headers=H())
            ).status_code == 204


def test_every_error_code_has_http_mapping():
    from corpus.common.errors import HTTP_STATUS
    assert set(HTTP_STATUS) == set(ErrorCode)


async def test_all_openapi_routes_exist(client):
    import re
    spec = open("docs/contracts/openapi.yaml").read()
    paths = re.findall(r"^  (/[^:\s]+):", spec, re.M)
    have = {r.path for r in client.app.routes}
    assert paths and set(paths) <= have, set(paths) - have


async def test_services_unset_returns_503():
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/v1/tasks/claim", json={"project_id": str(uuid.uuid4())}, headers=H())
        assert r.status_code == 503 and err(r) == "UNAVAILABLE"
        assert (await c.get("/readyz")).status_code == 503
        assert (await c.get("/healthz")).status_code == 200


async def test_identity_unreachable_on_status_miss_is_503():
    """FINDING-202: status-cache miss with the identity DB down → 503 UNAVAILABLE + Retry-After
    (submit and decide), not 500."""
    import asyncpg

    from corpus.core.review import PgReviewService
    from corpus.core.tasks import PgTaskEngine
    from corpus.identity import RedisStatusCache

    class DummyRouter:   # never reached: the status read fails first
        redis = None

        async def with_bucket(self, bucket, fn):
            return await fn(None, "s0")

    class DummyPools:
        identity = object()

    dead = await asyncpg.create_pool("postgresql://x:y@127.0.0.1:1/x", min_size=0, max_size=1)
    try:
        cache = RedisStatusCache(dead, None)
        from corpus.common.errors import Unavailable as U
        with pytest.raises(U):
            await cache.get(uuid.uuid4())
        svc = make_fake_services()
        svc.engine = PgTaskEngine(DummyPools(), DummyRouter(), cache)
        svc.reviews = PgReviewService(DummyPools(), DummyRouter(), cache)
        app = create_app(Settings(resource_prefix="t"), services=svc)
        ref = task_ref(5, uuid.uuid4())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(f"/v1/tasks/{ref}/submit", headers=H("k1"), json={
                "lease_token": 1, "schema_id": "freeform", "schema_version": 1,
                "payload": {"text": "a"}})
            assert r.status_code == 503 and err(r) == "UNAVAILABLE", r.text
            assert r.headers["Retry-After"] == "1"
            r = await c.post(f"/v1/reviews/{ref}/decide", headers=H("k2"),
                             json={"lease_token": 1, "decision": "approve"})
            assert r.status_code == 503 and err(r) == "UNAVAILABLE", r.text
            assert r.headers["Retry-After"] == "1"
    finally:
        await dead.close()


async def test_every_503_carries_retry_after(svc):
    """Even a 503 produced outside `_err` gets Retry-After (behavior.md §11)."""
    from fastapi import Response as R
    app = create_app(Settings(resource_prefix="t"), services=svc)
    app.add_api_route("/__t503", lambda: R(status_code=503))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/__t503")
        assert r.status_code == 503 and r.headers["Retry-After"] == "1"
