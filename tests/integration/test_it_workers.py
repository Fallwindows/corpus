"""UI stage steps 7 and 8 over HTTP against the REAL services: admin worker routes, labeler feedback
(through the real outbox relay and ladder consumer), timezone, skip with exclusion and late submit."""
import uuid

import pytest

from corpus.common.db import maintenance
from corpus.common.ids import parse_task_ref
from it_helpers import until

pytestmark = pytest.mark.asyncio(loop_scope="session")

COW = {"cls": "cow"}
BOX = {"boxes": [{"x": 10, "y": 10, "w": 100, "h": 80, "cls": "cow"}]}
BOX_FIX = {"boxes": [{"x": 11, "y": 11, "w": 102, "h": 82, "cls": "cow"}]}


async def age(stack, ref: str, seconds: float) -> None:
    """Simulated clock: the task's current lease ended `seconds` ago (task row and the leases row)."""
    b, tid = parse_task_ref(ref)
    pool = await stack.shard_pool(b)
    async with pool.acquire() as c, maintenance(c):
        v = await c.fetchval("UPDATE tasks SET lease_expires_at = CASE WHEN state='leased' THEN "
                             "now() - make_interval(secs => $2) ELSE lease_expires_at END WHERE task_id=$1 "
                             "RETURNING lease_version", tid, float(seconds))
        await c.execute("UPDATE leases SET expires_at = now() - make_interval(secs => $3) "
                        "WHERE task_id=$1 AND lease_version=$2", tid, v, float(seconds))


async def sweep(stack):
    return sum([await stack.svc.engine.sweep_expired(sid) for sid in stack.pools.shard_ids()])


async def claim_ok(stack, w, p, role="labeler"):
    r = await stack.claim(w, p, role)
    assert r.status_code == 200, r.text
    return r.json()


def err(r, status, code):
    assert r.status_code == status, r.text
    assert r.json()["error"]["code"] == code, r.text


# --------------------------------------------------------------------------- late submit and skip


async def test_late_submit_over_http(stack):
    p = await stack.make_project()
    w = await stack.make_worker()
    await stack.seed_asset(p)
    lease = await claim_ok(stack, w, p)
    await age(stack, lease["task_ref"], 90)
    assert await sweep(stack) >= 1
    assert await stack.task_state(lease["task_ref"]) == "queued"
    r = await stack.submit(w, lease, COW, key="late-1")
    assert r.status_code == 200 and r.json()["late"] is True and r.json()["next_state"] == "approved"
    again = await stack.submit(w, lease, COW, key="late-1")
    assert again.headers["idempotent-replay"] == "true" and again.json() == r.json()
    row = await stack.task_row(lease["task_ref"])
    assert (row["state"], row["lease_version"]) == ("approved", 2)
    # a normal submit says late: false
    _, w2, l2 = None, await stack.make_worker(), None
    await stack.seed_asset(p)
    l2 = await claim_ok(stack, w2, p)
    ok = await stack.submit(w2, l2, COW)
    assert ok.status_code == 200 and ok.json()["late"] is False


async def test_late_submit_is_refused_after_30_minutes_or_when_someone_else_took_it(stack):
    p = await stack.make_project()
    a, b = await stack.make_worker(), await stack.make_worker()
    await stack.seed_asset(p)
    old = await claim_ok(stack, a, p)
    await age(stack, old["task_ref"], 31 * 60)
    err(await stack.submit(a, old, COW), 409, "LEASE_EXPIRED")
    await sweep(stack)
    taken = await claim_ok(stack, b, p)
    assert taken["task_ref"] == old["task_ref"] and taken["lease_token"] == old["lease_token"] + 1
    err(await stack.submit(a, old, COW), 409, "LEASE_MISMATCH")
    assert (await stack.submit(b, taken, COW)).status_code == 200


async def test_skip_over_http_excludes_the_worker(stack):
    p = await stack.make_project()
    a, b = await stack.make_worker(), await stack.make_worker()
    await stack.seed_asset(p)
    lease = await claim_ok(stack, a, p)
    ref = lease["task_ref"]
    bad = await stack.call("POST", f"/v1/tasks/{ref}/release", worker=a,
                           json={"lease_token": lease["lease_token"], "skip": True, "reason": "nope"})
    err(bad, 422, "INVALID_PAYLOAD")
    err(await stack.call("POST", f"/v1/tasks/{ref}/release", worker=a,
                         json={"lease_token": lease["lease_token"], "skip": "yes"}), 422, "INVALID_PAYLOAD")
    r = await stack.call("POST", f"/v1/tasks/{ref}/release", worker=a, key="skip-1",
                         json={"lease_token": lease["lease_token"], "skip": True, "reason": "cant_see"})
    assert r.status_code == 200 and r.json() == {"task_ref": ref, "released": True, "skipped": True}
    r2 = await stack.call("POST", f"/v1/tasks/{ref}/release", worker=a, key="skip-1",
                          json={"lease_token": lease["lease_token"], "skip": True, "reason": "cant_see"})
    assert r2.headers["idempotent-replay"] == "true"
    assert (await stack.claim(a, p)).status_code == 204                   # never again
    got = await claim_ok(stack, b, p)
    assert got["task_ref"] == ref
    ev = await stack.rows("SELECT event_type FROM outbox WHERE aggregate_id=$1 ORDER BY seq", parse_task_ref(ref)[1])
    assert [x["event_type"] for _, x in ev][-3:] == ["LeaseExpired", "TaskSkipped", "TaskLeased"]
    # a plain release keeps its old answer
    await stack.seed_asset(p)
    l3 = await claim_ok(stack, b, p)
    rel = await stack.call("POST", f"/v1/tasks/{l3['task_ref']}/release", worker=b,
                           json={"lease_token": l3["lease_token"]})
    assert rel.json() == {"task_ref": l3["task_ref"], "released": True}


# --------------------------------------------------------------------------- admin worker routes


async def test_admin_worker_routes_end_to_end(stack):
    admin, w = await stack.make_worker(), await stack.make_worker()
    h = {"admin": True}
    page = await stack.call("GET", "/v1/admin/workers", key=None, params={"q": str(w)}, **h)
    assert page.status_code == 200 and [i["worker_id"] for i in page.json()["items"]] == [str(w)]
    err(await stack.call("GET", "/v1/admin/workers", key=None), 403, "WORKER_NOT_ALLOWED")
    err(await stack.call("GET", "/v1/admin/workers", key=None, params={"status": "wat"}, **h), 422, "INVALID_PAYLOAD")
    d = await stack.call("GET", f"/v1/admin/workers/{w}", key=None, **h)
    assert d.status_code == 200 and d.json()["allowed_actions"] == ["probation", "cut_off", "promote"]
    err(await stack.call("GET", f"/v1/admin/workers/{uuid.uuid4()}", key=None, **h), 404, "NOT_FOUND")
    err(await stack.call("GET", "/v1/admin/workers/not-a-uuid", key=None, **h), 404, "NOT_FOUND")
    v = d.json()["status_version"]
    body = {"action": "probation", "expected_status_version": v, "note": "spot check failed twice"}
    no_key = await stack.call("POST", f"/v1/admin/workers/{w}/status", worker=admin, key=None, json=body, **h)
    assert no_key.status_code == 400
    err(await stack.call("POST", f"/v1/admin/workers/{w}/status", worker=w, json=body, **h), 403, "WORKER_NOT_ALLOWED")
    err(await stack.call("POST", f"/v1/admin/workers/{w}/status", worker=admin, key="s0", json={**body, "note": ""}, **h),
        422, "INVALID_PAYLOAD")
    r = await stack.call("POST", f"/v1/admin/workers/{w}/status", worker=admin, key="s1", json=body, **h)
    assert r.status_code == 200, r.text
    out = r.json()
    assert (out["from_status"], out["to_status"]) == ("standard", "probation") and out["saga"]["kind"] == "probation_recheck"
    assert out["worker"]["status_version"] == v + 1
    rep = await stack.call("POST", f"/v1/admin/workers/{w}/status", worker=admin, key="s1", json=body, **h)
    assert rep.status_code == 200 and rep.headers["idempotent-replay"] == "true" and rep.json()["message"] == out["message"]
    err(await stack.call("POST", f"/v1/admin/workers/{w}/status", worker=admin, key="s2", json=body, **h), 409, "INVALID_STATE")
    assert await stack.worker_status(w) == "probation"
    hist = await stack.call("GET", f"/v1/admin/workers/{w}/history", key=None, **h)
    ov = [e for e in hist.json()["items"] if e["kind"] == "admin_override"]
    assert len(ov) == 1 and ov[0]["note"] == "spot check failed twice" and ov[0]["admin_id"] == str(admin)
    # the WorkerStatusChanged event went through the (lazy) publisher without breaking the request
    # the labeler sees the new status at once (cache dropped)
    me = await stack.call("GET", "/v1/workers/me", worker=w, key=None)
    assert me.status_code == 200 and me.json()["status"] == "probation"
    # a probation worker is not offered review work; cut_off is allowed from probation, reinstate comes back
    v2 = out["worker"]["status_version"]
    cut = await stack.call("POST", f"/v1/admin/workers/{w}/status", worker=admin, key="s3", **h,
                           json={"action": "cut_off", "expected_status_version": v2, "note": "fraud"})
    assert cut.status_code == 200 and cut.json()["saga"]["kind"] == "cutoff_recheck"
    back = await stack.call("POST", f"/v1/admin/workers/{w}/status", worker=admin, key="s4", **h,
                            json={"action": "reinstate", "expected_status_version": v2 + 1, "note": "appeal"})
    assert back.status_code == 200 and back.json()["worker"]["flagged"] is True
    assert "stays rejected" in back.json()["message"]


# --------------------------------------------------------------------------- feedback end to end


async def test_feedback_flow_through_the_real_consumer(stack):
    p = await stack.make_project("bbox", spot=1.0)
    labeler, reviewer = await stack.make_worker(), await stack.make_worker("reviewer")
    for _ in range(2):
        await stack.seed_asset(p)
    t1 = await claim_ok(stack, labeler, p)
    t2 = await claim_ok(stack, labeler, p)
    for lease in (t1, t2):
        r = await stack.submit(labeler, lease, BOX)
        assert r.status_code == 200 and r.json()["next_state"] == "in_review", r.text
    for lease, decision in ((await claim_ok(stack, reviewer, p, "reviewer"), "approve"),
                            (await claim_ok(stack, reviewer, p, "reviewer"), "fix")):
        body = {"lease_token": lease["lease_token"], "decision": decision, "reason": "box_too_tight: a bit more"}
        if decision == "fix":
            body["corrected_payload"] = BOX_FIX
        r = await stack.call("POST", f"/v1/reviews/{lease['task_ref']}/decide", worker=reviewer, json=body)
        assert r.status_code == 200, r.text

    async def got():
        r = await stack.call("GET", "/v1/workers/me/feedback", worker=labeler, key=None)
        return r.json() if len(r.json()["items"]) >= 2 else None
    fb = await until(got, what="two feedback rows from the ladder consumer")
    kinds = sorted((i["source"], i["outcome"], i["severity"]) for i in fb["items"])
    assert kinds == [("correction", "corrected", "minor"), ("review", "approved", None)]
    assert fb["unseen"] == 2 and fb["corrections_unseen"] == 1
    assert "reviewer" not in str(fb)
    fixed = next(i for i in fb["items"] if i["outcome"] == "corrected")
    d = await stack.call("GET", f"/v1/workers/me/feedback/{fixed['task_ref']}", worker=labeler, key=None)
    assert d.status_code == 200, d.text
    j = d.json()
    assert j["original"]["payload"] == BOX and j["corrected"]["payload"] == BOX_FIX
    assert j["reason"] == {"chips": ["box_too_tight"], "note": "a bit more"}
    assert j["asset"]["thumb_url"].startswith("http") and j["project"]["classes"] == [] or j["project"]["name"]
    assert str(reviewer) not in d.text
    err(await stack.call("GET", f"/v1/workers/me/feedback/{fixed['task_ref']}", worker=reviewer, key=None), 404, "NOT_FOUND")
    me = await stack.call("GET", "/v1/workers/me", worker=labeler, key=None, params={"project_id": str(p)})
    mj = me.json()
    assert mj["trial_size"] == 3 and mj["labels_today"] == 2 and mj["corrected_today"] == 1
    assert mj["feedback_unseen"] == 2 and mj["corrections_unseen"] == 1
    seen = await stack.call("POST", "/v1/workers/me/feedback/seen", worker=labeler, key=None)
    assert seen.status_code == 200 and seen.json()["unseen"] == 0
    assert (await stack.call("GET", "/v1/workers/me", worker=labeler, key=None)).json()["feedback_unseen"] == 0
    # timezone: set once, validated
    tz = await stack.call("POST", "/v1/workers/me/timezone", worker=labeler, key=None, json={"tz": "America/Bogota"})
    assert tz.status_code == 200 and tz.json() == {"timezone": "America/Bogota"}
    err(await stack.call("POST", "/v1/workers/me/timezone", worker=labeler, key=None, json={"tz": "Europe/Madrid"}), 409, "INVALID_STATE")
    err(await stack.call("POST", "/v1/workers/me/timezone", worker=labeler, key=None, json={"tz": "Mars/Phobos"}), 422, "INVALID_PAYLOAD")
    assert (await stack.call("GET", "/v1/workers/me", worker=labeler, key=None)).json()["timezone"] == "America/Bogota"
    err(await stack.call("GET", "/v1/workers/me", worker=labeler, key=None, params={"project_id": str(uuid.uuid4())}), 404, "NOT_FOUND")
    # reviewer calls: a reviewer without graded calls has an empty list, a plain labeler is refused
    rc = await stack.call("GET", "/v1/workers/me/reviewer-calls", worker=reviewer, key=None)
    assert rc.status_code == 200 and rc.json()["items"] == []
    err(await stack.call("GET", "/v1/workers/me/reviewer-calls", worker=labeler, key=None), 403, "WORKER_NOT_ALLOWED")
