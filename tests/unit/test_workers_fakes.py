"""The in-memory fakes of the step 7 / 8 routes obey the same rules as the real services, over HTTP
(the web fake APIs and the examples file mirror these answers)."""
import json
import uuid
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from corpus.api.app import create_app
from corpus.api.fakes import make_fake_services
from corpus.common.config import Settings
from corpus.common.ids import task_ref
from corpus.contracts.interfaces import (AssetView, FeedbackDetail, FeedbackLabel, FeedbackReason,
                                         ProjectBrief, ReviewerSummary, WorkerStatus)

pytestmark = pytest.mark.asyncio(loop_scope="session")
EX = json.loads((Path(__file__).resolve().parents[2] / "docs/contracts/workers-feedback-examples.json").read_text())
ADMIN, LABELER = str(uuid.uuid4()), uuid.uuid4()


@pytest.fixture
def env():
    svc = make_fake_services()
    app = create_app(Settings(), services=svc)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t")
    return svc, client


def h(key="k", worker=ADMIN, admin=True):
    out = {"X-Worker-Id": str(worker)}
    if key:
        out["Idempotency-Key"] = key
    if admin:
        out["X-Admin"] = "1"
    return out


def code(r, status, c):
    assert r.status_code == status, r.text
    assert r.json()["error"]["code"] == c


async def test_status_action_rules(env):
    svc, c = env
    w = svc.workers.add_worker(name="Tom", status=WorkerStatus.STANDARD)
    body = {"action": "probation", "expected_status_version": 1, "note": "n"}
    code(await c.post(f"/v1/admin/workers/{w}/status", json=body, headers=h(admin=False)), 403, "WORKER_NOT_ALLOWED")
    code(await c.post(f"/v1/admin/workers/{w}/status", json=body, headers=h(worker=w)), 403, "WORKER_NOT_ALLOWED")
    code(await c.post(f"/v1/admin/workers/{w}/status", json={**body, "note": ""}, headers=h()), 422, "INVALID_PAYLOAD")
    code(await c.post(f"/v1/admin/workers/{w}/status", json={**body, "expected_status_version": 9}, headers=h()), 409, "INVALID_STATE")
    code(await c.post(f"/v1/admin/workers/{w}/status", json={**body, "action": "reinstate"}, headers=h()), 409, "INVALID_STATE")
    r = await c.post(f"/v1/admin/workers/{w}/status", json=body, headers=h("a"))
    assert r.status_code == 200
    assert r.json()["to_status"] == "probation" and r.json()["saga"]["kind"] == "probation_recheck"
    rep = await c.post(f"/v1/admin/workers/{w}/status", json=body, headers=h("a"))
    assert rep.headers["idempotent-replay"] == "true" and rep.json() == r.json()
    code(await c.post(f"/v1/admin/workers/{w}/status", json={**body, "action": "cut_off"}, headers=h("a")), 409, "IDEMPOTENCY_CONFLICT")
    cut = await c.post(f"/v1/admin/workers/{w}/status", json={**body, "action": "cut_off", "expected_status_version": 2}, headers=h("b"))
    assert cut.json()["saga"]["kind"] == "cutoff_recheck"
    back = await c.post(f"/v1/admin/workers/{w}/status", json={**body, "action": "reinstate", "expected_status_version": 3}, headers=h("c"))
    assert back.json()["worker"]["flagged"] is True and "stays rejected" in back.json()["message"]
    hist = (await c.get(f"/v1/admin/workers/{w}/history", headers=h(None))).json()
    assert [e["action"] for e in hist["items"]] == ["reinstate", "cut_off", "probation"]


async def test_reinstate_failed_trial_needs_fresh_gold(env):
    svc, c = env
    w = svc.workers.add_worker(status=WorkerStatus.TRIAL_FAILED)
    svc.workers.unseen_gold = 5
    body = {"action": "reinstate", "expected_status_version": 1, "note": "n"}
    code(await c.post(f"/v1/admin/workers/{w}/status", json=body, headers=h("g1")), 409, "NOT_ENOUGH_GOLD")
    svc.workers.unseen_gold = 40
    r = await c.post(f"/v1/admin/workers/{w}/status", json=body, headers=h("g2"))
    assert r.status_code == 200 and r.json()["to_status"] == "trial" and r.json()["worker"]["trial_passes"] == 0


async def test_list_detail_and_paging(env):
    svc, c = env
    ids = [svc.workers.add_worker(name=f"w{i}", country="MX" if i % 2 else "CO") for i in range(5)]
    rv = svc.workers.add_worker(name="Rita", status=WorkerStatus.REVIEWER,
                                reviewer=ReviewerSummary(calls=30, upheld=22, overturned=8, upheld_rate=0.73,
                                                         last100_calls=30, last100_upheld_rate=0.73, below_threshold=True))
    page = (await c.get("/v1/admin/workers", params={"limit": 2, "country": "CO"}, headers=h(None))).json()
    assert len(page["items"]) == 2 and page["next_cursor"]
    nxt = (await c.get("/v1/admin/workers", params={"limit": 2, "country": "CO", "cursor": page["next_cursor"]}, headers=h(None))).json()
    assert nxt["next_cursor"] is None and len(nxt["items"]) == 1
    d = (await c.get(f"/v1/admin/workers/{rv}", headers=h(None))).json()
    assert d["reviewer"]["below_threshold"] and d["allowed_actions"] == ["probation", "cut_off", "demote"]
    code(await c.get("/v1/admin/workers", params={"country": "FR"}, headers=h(None)), 422, "INVALID_PAYLOAD")
    code(await c.get(f"/v1/admin/workers/{uuid.uuid4()}", headers=h(None)), 404, "NOT_FOUND")
    assert ids


async def test_me_timezone_and_feedback_privacy(env):
    svc, c = env
    svc.workers.add_worker(LABELER, status=WorkerStatus.STANDARD)
    svc.workers.today_counts[LABELER] = (12, 9, 1)
    ref = task_ref(5, uuid.uuid4())
    detail = FeedbackDetail.model_validate({**EX["feedback_detail_corrected"],
                                            "feedback": {**EX["feedback_detail_corrected"]["feedback"], "task_ref": ref}})
    svc.workers.add_feedback(LABELER, ref, detail=detail)
    svc.workers.add_feedback(LABELER, task_ref(5, uuid.uuid4()), source="gold", outcome="failed", severity=None)
    hw = h(None, worker=LABELER, admin=False)
    me = (await c.get("/v1/workers/me", headers=hw, params={"project_id": str(uuid.uuid4())})).json()
    assert (me["labels_today"], me["approved_today"], me["corrected_today"], me["feedback_unseen"]) == (12, 9, 1, 2)
    assert me["trial_size"] == 20
    assert (await c.post("/v1/workers/me/timezone", json={"tz": "America/Bogota"}, headers=hw)).json() == {"timezone": "America/Bogota"}
    code(await c.post("/v1/workers/me/timezone", json={"tz": "Europe/Madrid"}, headers=hw), 409, "INVALID_STATE")
    code(await c.post("/v1/workers/me/timezone", json={"tz": "Nope/Nope"}, headers=hw), 422, "INVALID_PAYLOAD")
    fb = (await c.get("/v1/workers/me/feedback", headers=hw)).json()
    assert {i["source"] for i in fb["items"]} == {"correction", "gold"}
    assert [i["has_detail"] for i in fb["items"] if i["source"] == "gold"] == [False]
    assert (await c.get(f"/v1/workers/me/feedback/{ref}", headers=hw)).status_code == 200
    code(await c.get(f"/v1/workers/me/feedback/{ref}", headers=h(None, worker=uuid.uuid4(), admin=False)), 404, "NOT_FOUND")
    gold_ref = next(i["task_ref"] for i in fb["items"] if i["source"] == "gold")
    code(await c.get(f"/v1/workers/me/feedback/{gold_ref}", headers=hw), 404, "NOT_FOUND")
    seen = (await c.post("/v1/workers/me/feedback/seen", headers=hw)).json()
    assert seen["unseen"] == 0
    assert (await c.get("/v1/workers/me", headers=hw)).json()["feedback_unseen"] == 0


async def test_reviewer_calls_are_for_reviewers(env):
    svc, c = env
    rv = svc.workers.add_worker(status=WorkerStatus.REVIEWER, reviewer=ReviewerSummary(calls=2, upheld=1, overturned=1))
    plain = svc.workers.add_worker()
    ok = await c.get("/v1/workers/me/reviewer-calls", headers=h(None, worker=rv, admin=False))
    assert ok.status_code == 200 and ok.json()["summary"]["calls"] == 2
    code(await c.get("/v1/workers/me/reviewer-calls", headers=h(None, worker=plain, admin=False)), 403, "WORKER_NOT_ALLOWED")


async def test_fake_engine_skip_and_late_submit(env):
    svc, c = env
    eng = svc.engine
    a, b = uuid.uuid4(), uuid.uuid4()
    lease = eng.add_task()
    got = (await c.post("/v1/tasks/claim", headers=h(None, worker=a, admin=False), json={"project_id": str(uuid.uuid4())})).json()
    ref = got["task_ref"]
    bad = await c.post(f"/v1/tasks/{ref}/release", headers=h("s", worker=a, admin=False),
                       json={"lease_token": 1, "skip": True, "reason": "wat"})
    code(bad, 422, "INVALID_PAYLOAD")
    ok = await c.post(f"/v1/tasks/{ref}/release", headers=h("s2", worker=a, admin=False),
                      json={"lease_token": 1, "skip": True, "reason": "image_broken"})
    assert ok.json() == {"task_ref": ref, "released": True, "skipped": True}
    assert (await c.post("/v1/tasks/claim", headers=h(None, worker=a, admin=False), json={"project_id": str(uuid.uuid4())})).status_code == 204
    assert (await c.post("/v1/tasks/claim", headers=h(None, worker=b, admin=False), json={"project_id": str(uuid.uuid4())})).status_code == 200
    # late submit: a lease that ended 2 minutes ago and was swept
    eng.add_task()
    got2 = (await c.post("/v1/tasks/claim", headers=h(None, worker=a, admin=False), json={"project_id": str(uuid.uuid4())})).json()
    eng.expire_lease(got2["task_ref"], ago=timedelta(minutes=2))
    sub = {"lease_token": got2["lease_token"], "schema_id": "bbox", "schema_version": 1, "payload": {"boxes": []}}
    r = await c.post(f"/v1/tasks/{got2['task_ref']}/submit", headers=h("late", worker=a, admin=False), json=sub)
    assert r.status_code == 200 and r.json()["late"] is True
    eng.add_task()
    got3 = (await c.post("/v1/tasks/claim", headers=h(None, worker=a, admin=False), json={"project_id": str(uuid.uuid4())})).json()
    eng.expire_lease(got3["task_ref"], ago=timedelta(minutes=45))
    r = await c.post(f"/v1/tasks/{got3['task_ref']}/submit", headers=h("old", worker=a, admin=False),
                     json={**sub, "lease_token": got3["lease_token"]})
    code(r, 409, "LEASE_EXPIRED")
    assert lease
