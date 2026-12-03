"""One test per openapi route / documented status code, against the REAL services (no fakes)."""
import uuid
from pathlib import Path

import httpx
import pytest
import yaml

from corpus.api.app import create_app
from corpus.common.ids import dispute_ref, parse_task_ref, task_ref
from corpus.common.testing import temp_cluster
from it_helpers import until

pytestmark = pytest.mark.asyncio(loop_scope="session")

OPENAPI = yaml.safe_load((Path(__file__).resolve().parents[2] / "docs/contracts/openapi.yaml").read_text())
COW = {"cls": "cow"}


def err(r, status, code):
    assert r.status_code == status, r.text
    b = r.json()
    assert set(b) == {"error"} and b["error"]["code"] == code and isinstance(b["error"]["message"], str)


async def leased(stack, p=None, worker=None, **kw):
    p = p or await stack.make_project(**kw)
    w = worker or await stack.make_worker()
    await stack.seed_asset(p)
    r = await stack.claim(w, p)
    assert r.status_code == 200, r.text
    return p, w, r.json()


async def test_openapi_documented_routes_exist_in_real_app(stack):
    paths = {r.path for r in stack.app.routes}
    assert set(OPENAPI["paths"]) <= paths


# --------------------------------------------------------------------------- ops
async def test_healthz_200(stack):
    r = await stack.call("GET", "/healthz")
    assert r.status_code == 200


async def test_readyz_200(stack):
    r = await stack.call("GET", "/readyz")
    assert r.status_code == 200


async def test_metrics_200_counts_requests_by_route_and_shard(stack):
    p, w, lease = await leased(stack)
    await stack.submit(w, lease, COW)
    m = await stack.call("GET", "/metrics")
    assert m.status_code == 200 and m.headers["content-type"].startswith("text/plain")
    assert 'route="/v1/tasks/{task_ref}/submit"' in m.text and "corpus_api_request_seconds" in m.text
    shard = await stack.svc.router.shard_for_bucket(parse_task_ref(lease["task_ref"])[0])
    assert f'shard="{shard}"' in m.text


async def test_readyz_503_and_shard_down_503s():
    async with temp_cluster(n_shards=1) as c:
        cfg = c.settings()
        app = create_app(settings=cfg)
        life = app.router.lifespan_context(app)
        await life.__aenter__()
        try:
            cl = httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                   base_url="http://t")
            svc = app.state.services
            wid = uuid.uuid4()
            r = await cl.post("/v1/admin/workers", headers={"X-Admin": "1"},
                              json={"worker_id": str(wid), "display_name": "w", "status": "standard"})
            assert r.status_code == 200
            from corpus.common.projects import create_project
            from corpus.contracts.interfaces import ProjectConfig
            pid = uuid.uuid4()
            await create_project(svc.pools.identity, ProjectConfig(
                project_id=pid, name="x", schema_id="classify", schema_version=1, comparer="classify_exact"))
            await svc.pools.identity.execute("UPDATE shards SET dsn='postgresql://corpus:corpus@127.0.0.1:1/x'")
            await svc.pools.reload_shards()
            for sid in list(svc.pools._shards):                         # drop already-open pools
                await svc.pools._shards.pop(sid).close()
            err(await cl.get("/readyz"), 503, "UNAVAILABLE")
            r = await cl.post("/v1/tasks/claim", headers={"X-Worker-Id": str(wid)},
                              json={"project_id": str(pid)})
            err(r, 503, "UNAVAILABLE")
            assert r.headers.get("retry-after")
            ref = task_ref(7, uuid.uuid4())
            r = await cl.post(f"/v1/tasks/{ref}/submit", headers={"X-Worker-Id": str(wid), "Idempotency-Key": "k"},
                              json={"lease_token": 1, "schema_id": "classify", "schema_version": 1,
                                    "payload": COW})
            err(r, 503, "UNAVAILABLE")
            await cl.aclose()
        finally:
            await life.__aexit__(None, None, None)


# --------------------------------------------------------------------------- claim
async def test_claim_200_lease_shape(stack):
    _, _, lease = await leased(stack)
    from corpus.contracts.interfaces import Lease
    L = Lease.model_validate(lease)
    assert L.kind == "label" and L.asset.media_type == "image" and L.asset.width == 96


async def test_claim_204(stack):
    p = await stack.make_project()
    w = await stack.make_worker()
    r = await stack.claim(w, p)
    assert r.status_code == 204 and r.content == b""


async def test_claim_403_for_cut_off_and_trial_failed_workers(stack):
    p = await stack.make_project()
    for st in ("cut_off", "trial_failed"):
        err(await stack.claim(await stack.make_worker(st), p), 403, "WORKER_NOT_ALLOWED")


async def test_claim_reviewer_role_requires_reviewer_status(stack):
    p = await stack.make_project()
    err(await stack.claim(await stack.make_worker("standard"), p, "reviewer"), 403, "WORKER_NOT_ALLOWED")


async def test_claim_429_after_three_leases(stack):
    p = await stack.make_project()
    w = await stack.make_worker()
    for _ in range(4):
        await stack.seed_asset(p)
    for _ in range(3):
        assert (await stack.claim(w, p)).status_code == 200
    err(await stack.claim(w, p), 429, "TOO_MANY_LEASES")


async def test_claim_unknown_project_404_and_unknown_worker_404(stack):
    w = await stack.make_worker()
    err(await stack.claim(w, uuid.uuid4()), 404, "NOT_FOUND")
    p = await stack.make_project()
    err(await stack.claim(uuid.uuid4(), p), 404, "NOT_FOUND")


async def test_claim_400_missing_or_bad_worker_header(stack):
    p = await stack.make_project()
    r = await stack.call("POST", "/v1/tasks/claim", key=None, json={"project_id": str(p)})
    assert r.status_code == 400 and r.json()["error"]["code"] == "BAD_REQUEST"
    r = await stack.call("POST", "/v1/tasks/claim", worker="nope", key=None, json={"project_id": str(p)})
    assert r.status_code == 400


async def test_claim_422_bad_body(stack):
    w = await stack.make_worker()
    err(await stack.call("POST", "/v1/tasks/claim", worker=w, key=None, json={"project_id": "x"}),
        422, "INVALID_PAYLOAD")


# --------------------------------------------------------------------------- submit
async def test_submit_200(stack):
    _, w, lease = await leased(stack)
    r = await stack.submit(w, lease, COW)
    assert r.status_code == 200
    assert set(r.json()) == {"label_id", "task_ref", "next_state", "late"}
    assert r.json()["late"] is False


async def test_submit_403_when_status_changed_to_cut_off(stack):
    _, w, lease = await leased(stack)
    await stack.pools.identity.execute("UPDATE workers SET status='cut_off' WHERE worker_id=$1", w)
    await stack.redis.delete(f"{stack.cfg.redis_prefix}wstatus:{w}")
    err(await stack.submit(w, lease, COW), 403, "WORKER_NOT_ALLOWED")
    assert await stack.task_state(lease["task_ref"]) == "leased"


async def test_submit_404_unknown_task_and_malformed_ref(stack):
    w = await stack.make_worker()
    body = {"lease_token": 1, "schema_id": "classify", "schema_version": 1, "payload": COW}
    err(await stack.call("POST", f"/v1/tasks/{task_ref(5, uuid.uuid4())}/submit", worker=w, json=body),
        404, "NOT_FOUND")
    err(await stack.call("POST", "/v1/tasks/nonsense/submit", worker=w, json=body), 404, "NOT_FOUND")


async def test_submit_409_lease_expired(stack):
    _, w, lease = await leased(stack)
    await stack.expire_lease(lease["task_ref"])
    err(await stack.submit(w, lease, COW), 409, "LEASE_EXPIRED")


async def test_submit_409_lease_mismatch_wrong_token_and_wrong_worker(stack):
    p, w, lease = await leased(stack)
    err(await stack.submit(w, lease, COW, token=99), 409, "LEASE_MISMATCH")
    other = await stack.make_worker()
    err(await stack.submit(other, lease, COW), 409, "LEASE_MISMATCH")


async def test_submit_409_invalid_state_after_submission(stack):
    _, w, lease = await leased(stack)
    assert (await stack.submit(w, lease, COW)).status_code == 200
    err(await stack.submit(w, lease, COW), 409, "INVALID_STATE")          # new idempotency key


async def test_submit_409_idempotency_conflict(stack):
    _, w, lease = await leased(stack)
    assert (await stack.submit(w, lease, COW, key="kk")).status_code == 200
    err(await stack.submit(w, lease, {"cls": "horse"}, key="kk"), 409, "IDEMPOTENCY_CONFLICT")


async def test_submit_422_invalid_payloads_leave_task_leased(stack):
    _, w, lease = await leased(stack)
    for bad in ({}, {"cls": ""}, {"cls": "a", "extra": 1}, {"cls": 5}):
        err(await stack.submit(w, lease, bad), 422, "INVALID_PAYLOAD")
    assert await stack.task_state(lease["task_ref"]) == "leased"
    r = await stack.call("POST", f"/v1/tasks/{lease['task_ref']}/submit", worker=w, json={
        "lease_token": lease["lease_token"], "schema_id": "bbox", "schema_version": 1, "payload": {"boxes": []}})
    err(r, 422, "INVALID_PAYLOAD")                                              # wrong schema for project
    assert (await stack.submit(w, lease, COW)).status_code == 200


async def test_submit_400_missing_idempotency_key(stack):
    _, w, lease = await leased(stack)
    r = await stack.submit(w, lease, COW, key=None)
    assert r.status_code == 400 and r.json()["error"]["code"] == "BAD_REQUEST"


async def test_submit_noncanonical_ref_is_404_not_500(stack):
    w = await stack.make_worker()
    ref = "t-01" + uuid.uuid4().hex
    r = await stack.call("POST", f"/v1/tasks/{ref}/submit", worker=w, json={
        "lease_token": 1, "schema_id": "classify", "schema_version": 1, "payload": COW})
    err(r, 404, "NOT_FOUND")


# --------------------------------------------------------------------------- release
async def test_release_200_requeues_and_replays(stack):
    p, w, lease = await leased(stack)
    r = await stack.call("POST", f"/v1/tasks/{lease['task_ref']}/release", worker=w, key="rel",
                         json={"lease_token": lease["lease_token"]})
    assert r.status_code == 200
    assert await stack.task_state(lease["task_ref"]) == "queued"
    r2 = await stack.call("POST", f"/v1/tasks/{lease['task_ref']}/release", worker=w, key="rel",
                          json={"lease_token": lease["lease_token"]})
    assert r2.status_code == 200
    # a different worker can now take it, with a higher token
    w2 = await stack.make_worker()
    assert (await stack.claim(w2, p)).json()["lease_token"] == 2


async def test_release_409_lease_mismatch_and_invalid_state(stack):
    _, w, lease = await leased(stack)
    err(await stack.call("POST", f"/v1/tasks/{lease['task_ref']}/release", worker=w,
                         json={"lease_token": 42}), 409, "LEASE_MISMATCH")
    err(await stack.call("POST", f"/v1/tasks/{lease['task_ref']}/release", worker=await stack.make_worker(),
                         json={"lease_token": 1}), 409, "LEASE_MISMATCH")
    await stack.submit(w, lease, COW)
    err(await stack.call("POST", f"/v1/tasks/{lease['task_ref']}/release", worker=w,
                         json={"lease_token": 1}), 409, "INVALID_STATE")


# --------------------------------------------------------------------------- decide
async def _review_setup(stack):
    p = await stack.make_project(spot=1.0)
    lab, rev = await stack.make_worker(), await stack.make_worker("reviewer")
    await stack.seed_asset(p)
    l = (await stack.claim(lab, p)).json()
    await stack.submit(lab, l, COW)
    rl = (await stack.claim(rev, p, "reviewer")).json()
    return p, lab, rev, rl


async def test_decide_200_approve_and_reject(stack):
    _, _, rev, rl = await _review_setup(stack)
    r = await stack.decide(rev, rl, "approve", key="d")
    assert r.status_code == 200 and r.json()["reviewed_task_state"] == "approved"
    r2 = await stack.decide(rev, rl, "approve", key="d")
    assert r2.status_code == 200 and r2.headers["idempotent-replay"] == "true" and r2.json() == r.json()
    _, _, rev2, rl2 = await _review_setup(stack)
    r = await stack.decide(rev2, rl2, "reject", reason="no")
    assert r.json()["reviewed_task_state"] == "disputed" and r.json()["dispute_ref"]


async def test_decide_403_for_non_reviewer(stack):
    _, lab, rev, rl = await _review_setup(stack)
    err(await stack.decide(lab, rl, "approve"), 403, "WORKER_NOT_ALLOWED")


async def test_decide_409_lease_mismatch_invalid_state_conflict(stack):
    _, _, rev, rl = await _review_setup(stack)
    err(await stack.call("POST", f"/v1/reviews/{rl['task_ref']}/decide", worker=rev,
                         json={"lease_token": 77, "decision": "approve"}), 409, "LEASE_MISMATCH")
    assert (await stack.decide(rev, rl, "approve", key="same")).status_code == 200
    err(await stack.decide(rev, rl, "reject", key="same"), 409, "IDEMPOTENCY_CONFLICT")
    err(await stack.decide(rev, rl, "approve"), 409, "INVALID_STATE")
    # a label task is not decidable through the review endpoint
    p, w, lease = await leased(stack)
    err(await stack.decide(await stack.make_worker("reviewer"), lease, "approve"), 409, "INVALID_STATE")


async def test_decide_409_lease_expired(stack):
    _, _, rev, rl = await _review_setup(stack)
    await stack.expire_lease(rl["task_ref"])
    err(await stack.decide(rev, rl, "approve"), 409, "LEASE_EXPIRED")


async def test_decide_404_unknown_task(stack):
    rev = await stack.make_worker("reviewer")
    err(await stack.call("POST", f"/v1/reviews/{task_ref(9, uuid.uuid4())}/decide", worker=rev,
                         json={"lease_token": 1, "decision": "approve"}), 404, "NOT_FOUND")


async def test_decide_422_bad_decision(stack):
    _, _, rev, rl = await _review_setup(stack)
    err(await stack.call("POST", f"/v1/reviews/{rl['task_ref']}/decide", worker=rev,
                         json={"lease_token": 1, "decision": "meh"}), 422, "INVALID_PAYLOAD")


# --------------------------------------------------------------------------- workers/me
async def test_workers_me_200_and_404(stack):
    w = await stack.make_worker("trial", country="CO")
    r = await stack.call("GET", "/v1/workers/me", worker=w)
    assert r.status_code == 200
    from corpus.contracts.interfaces import WorkerStatusView
    v = WorkerStatusView.model_validate(r.json())
    assert v.status == "trial" and v.status_version == 1 and not v.flagged and v.trial_passes == 0
    err(await stack.call("GET", "/v1/workers/me", worker=uuid.uuid4()), 404, "NOT_FOUND")


# --------------------------------------------------------------------------- admin
async def test_admin_workers_200_idempotent_on_worker_id(stack):
    w = uuid.uuid4()
    body = {"worker_id": str(w), "display_name": "A", "country": "MX", "status": "reviewer"}
    r1 = await stack.call("POST", "/v1/admin/workers", admin=True, key=None, json=body)
    r2 = await stack.call("POST", "/v1/admin/workers", admin=True, key=None,
                          json={**body, "display_name": "B", "status": "trial"})
    assert r1.status_code == r2.status_code == 200
    assert r2.json()["status"] == "reviewer"                    # first write wins
    err(await stack.call("POST", "/v1/admin/workers", key=None, json=body), 403, "WORKER_NOT_ALLOWED")


async def test_admin_routing_200_four_shards_1024_buckets_each(stack):
    r = await stack.call("GET", "/v1/admin/routing", admin=True)
    assert r.status_code == 200
    j = r.json()
    assert len(j["shards"]) == 4 and all(s["buckets"] == 1024 and s["state"] == "active" for s in j["shards"])
    assert j["routing_version"] >= 1 and j["migrations_in_flight"] == []
    err(await stack.call("GET", "/v1/admin/routing"), 403, "WORKER_NOT_ALLOWED")


async def test_admin_disputes_200_filters_and_limits(stack):
    p = await stack.make_project(double=1.0)
    a, b = await stack.make_worker(), await stack.make_worker()
    await stack.seed_asset(p)
    la = (await stack.claim(a, p)).json()
    await stack.submit(a, la, COW)
    lb = (await stack.claim(b, p)).json()
    await stack.submit(b, lb, {"cls": "horse"})
    mine = [d for d in await stack.open_disputes() if d["task_ref"] in (la["task_ref"], lb["task_ref"])]
    assert len(mine) == 2
    from corpus.contracts.interfaces import DisputeView
    for d in mine:
        DisputeView.model_validate(d)
    assert len(await stack.open_disputes(limit=1)) == 1
    assert all(d["kind"] == "gold_failed" for d in await stack.open_disputes(kind="gold_failed"))
    err(await stack.call("GET", "/v1/admin/disputes", admin=True, params={"kind": "zzz"}), 422, "INVALID_PAYLOAD")
    err(await stack.call("GET", "/v1/admin/disputes"), 403, "WORKER_NOT_ALLOWED")


async def test_admin_resolve_200_409_404(stack):
    p = await stack.make_project(double=1.0)
    a, b, adm = await stack.make_worker(), await stack.make_worker(), uuid.uuid4()
    await stack.seed_asset(p)
    la = (await stack.claim(a, p)).json()
    await stack.submit(a, la, COW)
    lb = (await stack.claim(b, p)).json()
    await stack.submit(b, lb, {"cls": "horse"})
    d = next(x for x in await stack.open_disputes() if x["task_ref"] == la["task_ref"])
    r1 = await stack.resolve(adm, d["dispute_ref"], "approve", key="rk")
    assert r1.status_code == 200 and r1.json()["task_state"] == "approved"
    r2 = await stack.resolve(adm, d["dispute_ref"], "approve", key="rk")
    assert r2.status_code == 200 and r2.headers["idempotent-replay"] == "true"
    err(await stack.resolve(adm, d["dispute_ref"], "reject", key="rk"), 409, "IDEMPOTENCY_CONFLICT")
    err(await stack.resolve(adm, d["dispute_ref"], "reject"), 409, "INVALID_STATE")
    err(await stack.resolve(adm, dispute_ref(parse_task_ref(la["task_ref"])[0], uuid.uuid4()), "approve"),
        404, "NOT_FOUND")
    err(await stack.resolve(adm, "garbage", "approve"), 404, "NOT_FOUND")
    err(await stack.call("POST", f"/v1/admin/disputes/{d['dispute_ref']}/resolve", worker=adm, json={"resolution": "approve"}),
        403, "WORKER_NOT_ALLOWED")
    err(await stack.call("POST", f"/v1/admin/disputes/{d['dispute_ref']}/resolve", worker=adm, admin=True,
                         json={"resolution": "maybe"}), 422, "INVALID_PAYLOAD")
