"""API error-body shape / status mapping via the in-memory fakes (openapi.yaml, behavior.md 11)."""
import uuid

import httpx
import pytest
import yaml
from pathlib import Path

from corpus.api.app import create_app
from corpus.api.fakes import make_fake_services
from corpus.common import errors
from corpus.common.config import Settings
from corpus.common.ids import dispute_ref, task_ref
from corpus.contracts.interfaces import DisputeKind, TaskKind

pytestmark = pytest.mark.asyncio(loop_scope="session")

OPENAPI = yaml.safe_load((Path(__file__).resolve().parents[2] / "docs/contracts/openapi.yaml").read_text())
W = str(uuid.uuid4())


def hdr(key="k1", worker=W, admin=False):
    h = {}
    if key is not None:
        h["Idempotency-Key"] = key
    if worker is not None:
        h["X-Worker-Id"] = worker
    if admin:
        h["X-Admin"] = "1"
    return h


@pytest.fixture
def env():
    svc = make_fake_services()
    app = create_app(Settings(), services=svc)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                               base_url="http://t")
    return svc, client


def check_err(r, status, code):
    assert r.status_code == status, r.text
    body = r.json()
    assert set(body) == {"error"} and set(body["error"]) == {"code", "message"}
    assert body["error"]["code"] == code and isinstance(body["error"]["message"], str)


SUBMIT = {"lease_token": 1, "schema_id": "bbox", "schema_version": 1, "payload": {"boxes": []}}


async def test_openapi_routes_all_exist(env):
    _, c = env
    app_paths = {r.path for r in c._transport.app.routes}
    for p in OPENAPI["paths"]:
        assert p in app_paths, p


async def test_health_ready_metrics(env):
    _, c = env
    assert (await c.get("/healthz")).json() == {"status": "ok"}
    assert (await c.get("/readyz")).status_code == 200
    m = await c.get("/metrics")
    assert m.status_code == 200 and "corpus_api_requests_total" in m.text


async def test_readyz_503_error_shape(env):
    svc, c = env

    async def no():
        return False
    svc.ready = no
    r = await c.get("/readyz")
    check_err(r, 503, "UNAVAILABLE")


async def test_claim_204_when_empty(env):
    _, c = env
    r = await c.post("/v1/tasks/claim", json={"project_id": str(uuid.uuid4())}, headers=hdr(None))
    assert r.status_code == 204 and r.content == b""


@pytest.mark.parametrize("hs,code", [
    ({"Idempotency-Key": "k"}, "BAD_REQUEST"),                                 # missing worker
    ({"Idempotency-Key": "k", "X-Worker-Id": "not-a-uuid"}, "BAD_REQUEST"),
    ({"X-Worker-Id": W}, "BAD_REQUEST"),                                       # missing key
    ({"X-Worker-Id": W, "Idempotency-Key": "x" * 129}, "BAD_REQUEST"),
])
async def test_header_errors_400(env, hs, code):
    _, c = env
    ref = task_ref(1, uuid.uuid4())
    check_err(await c.post(f"/v1/tasks/{ref}/submit", json=SUBMIT, headers=hs), 400, code)


async def test_idempotency_key_length_bounds_ok(env):
    svc, c = env
    for k in ("a", "a" * 128):
        lease = svc.engine.add_task()
        await c.post("/v1/tasks/claim", json={"project_id": str(lease.project_id)}, headers=hdr(None))
        r = await c.post(f"/v1/tasks/{lease.task_ref}/submit", json=SUBMIT, headers=hdr(k))
        assert r.status_code == 200


@pytest.mark.parametrize("exc,status,code", [
    (errors.NotFound("x"), 404, "NOT_FOUND"), (errors.InvalidState("x"), 409, "INVALID_STATE"),
    (errors.LeaseExpired("x"), 409, "LEASE_EXPIRED"), (errors.LeaseMismatch("x"), 409, "LEASE_MISMATCH"),
    (errors.IdempotencyConflict("x"), 409, "IDEMPOTENCY_CONFLICT"),
    (errors.WorkerNotAllowed("x"), 403, "WORKER_NOT_ALLOWED"),
    (errors.TooManyLeases("x"), 429, "TOO_MANY_LEASES"), (errors.InvalidPayload("x"), 422, "INVALID_PAYLOAD"),
    (errors.Unavailable("x"), 503, "UNAVAILABLE"),
])
async def test_every_service_error_maps_to_contract_body(env, exc, status, code):
    svc, c = env
    ref = task_ref(3, uuid.uuid4())
    svc.engine.fail_next = exc
    r = await c.post(f"/v1/tasks/{ref}/submit", json=SUBMIT, headers=hdr())
    check_err(r, status, code)
    if status == 503:
        assert r.headers.get("retry-after")


async def test_wrong_shard_never_leaks(env):
    svc, c = env
    svc.engine.fail_next = errors.WrongShard("x")
    r = await c.post(f"/v1/tasks/{task_ref(3, uuid.uuid4())}/submit", json=SUBMIT, headers=hdr())
    check_err(r, 503, "UNAVAILABLE")
    assert "WRONG_SHARD" not in r.text


async def test_unhandled_exception_is_500_with_body(env):
    svc, c = env
    svc.engine.fail_next = RuntimeError("boom")
    r = await c.post("/v1/tasks/claim", json={"project_id": str(uuid.uuid4())}, headers=hdr(None))
    check_err(r, 500, "INTERNAL")
    assert "boom" not in r.text


async def test_bad_task_ref_is_404_not_500(env):
    _, c = env
    for ref in ("garbage", "t123", "t" + "z" * 35, "d" + "0" * 35):
        check_err(await c.post(f"/v1/tasks/{ref}/submit", json=SUBMIT, headers=hdr()), 404, "NOT_FOUND")


async def test_body_validation_is_422_invalid_payload(env):
    _, c = env
    ref = task_ref(1, uuid.uuid4())
    check_err(await c.post(f"/v1/tasks/{ref}/submit", json={"lease_token": "x"}, headers=hdr()),
              422, "INVALID_PAYLOAD")
    check_err(await c.post("/v1/tasks/claim", json={}, headers=hdr(None)), 422, "INVALID_PAYLOAD")
    check_err(await c.post("/v1/tasks/claim", json={"project_id": str(uuid.uuid4()), "role": "stakeholder"},
                           headers=hdr(None)), 422, "INVALID_PAYLOAD")
    check_err(await c.post(f"/v1/tasks/{ref}/release", json={"lease_token": "7"}, headers=hdr()),
              422, "INVALID_PAYLOAD")
    check_err(await c.post(f"/v1/tasks/{ref}/release", json={"lease_token": True}, headers=hdr()),
              422, "INVALID_PAYLOAD")


async def test_admin_routes_require_admin_header(env):
    svc, c = env
    check_err(await c.get("/v1/admin/disputes"), 403, "WORKER_NOT_ALLOWED")
    check_err(await c.get("/v1/admin/routing"), 403, "WORKER_NOT_ALLOWED")
    check_err(await c.post("/v1/admin/workers", json={"worker_id": W, "display_name": "x"}),
              403, "WORKER_NOT_ALLOWED")
    d = svc.admin.add_dispute()
    check_err(await c.post(f"/v1/admin/disputes/{d.dispute_ref}/resolve", json={"resolution": "approve"},
                           headers=hdr()), 403, "WORKER_NOT_ALLOWED")
    r = await c.get("/v1/admin/disputes", headers={"X-Admin": "0"})
    check_err(r, 403, "WORKER_NOT_ALLOWED")


async def test_submit_replay_header_and_conflict(env):
    svc, c = env
    lease = svc.engine.add_task()
    await c.post("/v1/tasks/claim", json={"project_id": str(lease.project_id)}, headers=hdr(None))
    r1 = await c.post(f"/v1/tasks/{lease.task_ref}/submit", json=SUBMIT, headers=hdr("same"))
    assert r1.status_code == 200 and "idempotent-replay" not in r1.headers
    r2 = await c.post(f"/v1/tasks/{lease.task_ref}/submit", json=SUBMIT, headers=hdr("same"))
    assert r2.status_code == 200 and r2.headers["idempotent-replay"] == "true" and r2.json() == r1.json()
    r3 = await c.post(f"/v1/tasks/{lease.task_ref}/submit",
                      json={**SUBMIT, "payload": {"boxes": [{"x": 1}]}}, headers=hdr("same"))
    check_err(r3, 409, "IDEMPOTENCY_CONFLICT")


async def test_lease_limit_429_and_release(env):
    svc, c = env
    leases = [svc.engine.add_task() for _ in range(4)]
    got = []
    for _ in range(3):
        r = await c.post("/v1/tasks/claim", json={"project_id": str(leases[0].project_id)}, headers=hdr(None))
        assert r.status_code == 200
        got.append(r.json())
    check_err(await c.post("/v1/tasks/claim", json={"project_id": str(leases[0].project_id)},
                           headers=hdr(None)), 429, "TOO_MANY_LEASES")
    rel = await c.post(f"/v1/tasks/{got[0]['task_ref']}/release", json={"lease_token": got[0]["lease_token"]},
                       headers=hdr("rel"))
    assert rel.status_code == 200
    check_err(await c.post(f"/v1/tasks/{got[1]['task_ref']}/release", json={"lease_token": 99},
                           headers=hdr("rel2")), 409, "LEASE_MISMATCH")


async def test_claim_presigns_s3_keys_and_keeps_urls(env):
    svc, c = env
    svc.engine.add_task(thumb="thumbs/abc.jpg", media="https://cdn.example/x.mp4")
    r = await c.post("/v1/tasks/claim", json={"project_id": str(uuid.uuid4())}, headers=hdr(None))
    a = r.json()["asset"]
    assert a["thumb_url"].startswith("http") and "thumbs/abc.jpg" in a["thumb_url"]
    assert "Signature" in a["thumb_url"] or "X-Amz" in a["thumb_url"]
    assert a["media_url"] == "https://cdn.example/x.mp4"


async def test_disputes_list_filters_and_limits(env):
    svc, c = env
    for k in (DisputeKind.REVIEW_REJECTED, DisputeKind.GOLD_FAILED, DisputeKind.GOLD_FAILED):
        svc.admin.add_dispute(k)
    h = {"X-Admin": "1"}
    assert len((await c.get("/v1/admin/disputes", headers=h)).json()) == 3
    assert len((await c.get("/v1/admin/disputes?kind=gold_failed", headers=h)).json()) == 2
    assert len((await c.get("/v1/admin/disputes?limit=1", headers=h)).json()) == 1
    for q in ("limit=0", "limit=1001", "kind=bogus", "limit=x"):
        check_err(await c.get(f"/v1/admin/disputes?{q}", headers=h), 422, "INVALID_PAYLOAD")


async def test_resolve_404_and_state_errors(env):
    svc, c = env
    h = hdr("r1", admin=True)
    check_err(await c.post(f"/v1/admin/disputes/{dispute_ref(1, uuid.uuid4())}/resolve",
                           json={"resolution": "approve"}, headers=h), 404, "NOT_FOUND")
    d = svc.admin.add_dispute()
    ok = await c.post(f"/v1/admin/disputes/{d.dispute_ref}/resolve", json={"resolution": "reject"}, headers=h)
    assert ok.status_code == 200 and ok.json()["task_state"] == "rejected"
    check_err(await c.post(f"/v1/admin/disputes/{d.dispute_ref}/resolve", json={"resolution": "approve"},
                           headers=hdr("r2", admin=True)), 409, "INVALID_STATE")


async def test_create_worker_and_me(env):
    _, c = env
    w = str(uuid.uuid4())
    r = await c.post("/v1/admin/workers", json={"worker_id": w, "display_name": "Ana", "country": "MX"},
                     headers={"X-Admin": "1"})
    assert r.status_code == 200 and r.json()["status"] == "trial"
    assert (await c.get("/v1/workers/me", headers={"X-Worker-Id": w})).json()["worker_id"] == w
    check_err(await c.get("/v1/workers/me", headers={"X-Worker-Id": str(uuid.uuid4())}), 404, "NOT_FOUND")
    check_err(await c.post("/v1/admin/workers", json={"worker_id": w, "display_name": "A", "country": "FR"},
                           headers={"X-Admin": "1"}), 422, "INVALID_PAYLOAD")


async def test_review_decide_paths(env):
    svc, c = env
    rl = svc.engine.add_task(kind=TaskKind.REVIEW, label_under_review={"cls": "x"})
    got = (await c.post("/v1/tasks/claim", json={"project_id": str(rl.project_id), "role": "reviewer"},
                        headers=hdr(None))).json()
    assert got["label_under_review"] == {"cls": "x"}
    r = await c.post(f"/v1/reviews/{got['task_ref']}/decide",
                     json={"lease_token": got["lease_token"], "decision": "reject", "reason": "blurry"},
                     headers=hdr("d1"))
    assert r.status_code == 200 and r.json()["dispute_ref"].startswith("d")
    check_err(await c.post(f"/v1/reviews/{got['task_ref']}/decide",
                           json={"lease_token": 1, "decision": "maybe"}, headers=hdr("d2")), 422, "INVALID_PAYLOAD")
    check_err(await c.post(f"/v1/reviews/{got['task_ref']}/decide",
                           json={"lease_token": 1, "decision": "approve", "reason": "x" * 2001},
                           headers=hdr("d3")), 422, "INVALID_PAYLOAD")


async def test_routing_endpoint_shape(env):
    _, c = env
    j = (await c.get("/v1/admin/routing", headers={"X-Admin": "1"})).json()
    assert {"routing_version", "shards", "migrations_in_flight"} <= set(j)
