"""Behavioural rules from behavior.md checked end-to-end: sampling determinism, probation, robustness."""
import uuid

import pytest

from corpus.common.ids import parse_task_ref, unit_hash

pytestmark = pytest.mark.asyncio(loop_scope="session")
COW = {"cls": "cow"}


async def test_followup_decision_matches_deterministic_sampling_formula(stack):
    """behavior.md 4.6: u < double_label_rate -> in_consensus; elif u2 < spot_check_rate -> in_review;
    else approved - computed from the returned label_id alone."""
    p = await stack.make_project(double=0.4, spot=0.4)
    w = await stack.make_worker()
    seen = set()
    for i in range(40):
        await stack.seed_asset(p, bucket=i % 16)
        r = await stack.claim(w, p)
        lease = r.json()
        res = (await stack.submit(w, lease, COW)).json()
        lid = uuid.UUID(res["label_id"])
        u, u2 = unit_hash(lid.bytes), unit_hash(lid.bytes + b"spot")
        want = "in_consensus" if u < 0.4 else "in_review" if u2 < 0.4 else "approved"
        assert res["next_state"] == want, (u, u2)
        seen.add(want)
    assert seen == {"in_consensus", "in_review", "approved"}           # all three branches exercised


async def test_probation_worker_every_new_label_is_reviewed(stack):
    p = await stack.make_project(double=0.0, spot=0.0)
    w = await stack.make_worker("probation")
    for _ in range(3):
        await stack.seed_asset(p)
        lease = (await stack.claim(w, p)).json()
        assert (await stack.submit(w, lease, COW)).json()["next_state"] == "in_review"
    led = await stack.rows("SELECT 1 FROM work_ledger WHERE worker_id=$1", w)
    assert not led                                                    # nothing paid before review


async def test_lease_slot_freed_by_submit_and_release(stack):
    p = await stack.make_project()
    w = await stack.make_worker()
    for _ in range(5):
        await stack.seed_asset(p)
    leases = [(await stack.claim(w, p)).json() for _ in range(3)]
    assert (await stack.claim(w, p)).status_code == 429
    await stack.submit(w, leases[0], COW)
    assert (await stack.claim(w, p)).status_code == 200
    assert (await stack.claim(w, p)).status_code == 429
    await stack.call("POST", f"/v1/tasks/{leases[1]['task_ref']}/release", worker=w,
                     json={"lease_token": leases[1]["lease_token"]})
    assert (await stack.claim(w, p)).status_code == 200


async def test_blind_review_does_not_reveal_labeler(stack):
    p = await stack.make_project(spot=1.0)
    lab, rev = await stack.make_worker(), await stack.make_worker("reviewer")
    await stack.seed_asset(p)
    await stack.submit(lab, (await stack.claim(lab, p)).json(), COW)
    r = await stack.claim(rev, p, "reviewer")
    assert str(lab) not in r.text


async def test_weird_submit_bodies_never_5xx(stack):
    p = await stack.make_project(schema="bbox")
    w = await stack.make_worker()
    await stack.seed_asset(p)
    lease = (await stack.claim(w, p)).json()
    ref = lease["task_ref"]
    box = '{"x":1,"y":1,"w":2,"h":2,"cls":"cow"}'
    raw = [
        '{"lease_token":1,"schema_id":"bbox","schema_version":1,"payload":{"boxes":[{"x":NaN,"y":1,"w":2,"h":2,"cls":"a"}]}}',
        '{"lease_token":1,"schema_id":"bbox","schema_version":1,"payload":{"boxes":[{"x":1e999,"y":1,"w":2,"h":2,"cls":"a"}]}}',
        '{"lease_token":1,"schema_id":"bbox","schema_version":1,"payload":{"boxes":[{"x":1,"y":1,"w":2,"h":2,"cls":"a\\u0000"}]}}',
        '{"lease_token":1,"schema_id":"bbox","schema_version":1,"payload":{"boxes":[{"x":123456789012345678901234567890,"y":1,"w":2,"h":2,"cls":"a"}]}}',
        '{"lease_token":99999999999999999999999,"schema_id":"bbox","schema_version":1,"payload":{"boxes":[]}}',
        '{"lease_token":1,"schema_id":"bbox","schema_version":99999999999999999999,"payload":{"boxes":[]}}',
        '{"lease_token":1,"schema_id":"bbox","schema_version":1,"payload":[]}',
        '{"lease_token":1,"schema_id":"bbox","schema_version":1,"payload":null}',
        '{"lease_token":1,"schema_id":"bbox","schema_version":1}',
        '[]', 'null', '', '{', '{"lease_token":1,"schema_id":"bbox","schema_version":1,"payload":{"boxes":[' + ",".join([box] * 1001) + ']}}',
        '{"lease_token":-1,"schema_id":"bbox","schema_version":1,"payload":{"boxes":[]}}',
    ]
    for body in raw:
        r = await stack.client.post(f"/v1/tasks/{ref}/submit", content=body.encode(),
                                    headers={"X-Worker-Id": str(w), "Idempotency-Key": uuid.uuid4().hex,
                                             "Content-Type": "application/json"})
        assert 400 <= r.status_code < 500, (body[:80], r.status_code, r.text)
        assert r.json()["error"]["code"] in {"INVALID_PAYLOAD", "LEASE_MISMATCH"}, (body[:80], r.text)
    assert await stack.task_state(ref) == "leased"                    # none of that consumed the lease
    ok = await stack.submit(w, lease, {"boxes": [{"x": 1, "y": 1, "w": 2, "h": 2, "cls": "cow"}]})
    assert ok.status_code == 200


async def test_odd_headers_are_client_errors(stack):
    p = await stack.make_project()
    w = await stack.make_worker()
    await stack.seed_asset(p)
    lease = (await stack.claim(w, p)).json()
    body = {"lease_token": 1, "schema_id": "classify", "schema_version": 1, "payload": COW}
    for key in ("", "x" * 129, "k" * 5000):
        r = await stack.call("POST", f"/v1/tasks/{lease['task_ref']}/submit", worker=w, key=key or None, json=body)
        assert r.status_code == 400 and r.json()["error"]["code"] == "BAD_REQUEST", (len(key), r.text)
    for key in ("has space", "%00", "'; DROP TABLE tasks;--", "a" * 128):
        r = await stack.call("POST", f"/v1/tasks/{lease['task_ref']}/submit", worker=w,
                             key=key, json=body)
        assert r.status_code < 500, (key, r.status_code, r.text)


async def test_audit_trail_is_ordered_per_aggregate_in_outbox(stack):
    p = await stack.make_project(double=1.0)
    a, b = await stack.make_worker(), await stack.make_worker()
    await stack.seed_asset(p)
    la = (await stack.claim(a, p)).json()
    await stack.submit(a, la, COW)
    lb = (await stack.claim(b, p)).json()
    await stack.submit(b, lb, COW)
    tid = parse_task_ref(la["task_ref"])[1]
    ev = [x["event_type"] for _, x in await stack.rows(
        "SELECT event_type FROM outbox WHERE aggregate_id=$1 ORDER BY seq", tid)]
    assert ev[:2] == ["TaskCreated", "TaskLeased"] and ev[-2:] == ["LabelSubmitted", "WorkApproved"] \
        and "DoubleLabelRequested" in ev
    types = [x["event_type"] for _, x in await stack.rows(
        "SELECT event_type FROM outbox WHERE bucket=$1", parse_task_ref(la["task_ref"])[0]) ]
    assert "ConsensusCompared" in types and types.count("WorkApproved") >= 2


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="FINDING-102: PgLadder is built without a publisher (api.app.build_services, "
                   "cli.cmd_ladder), so WorkerStatusChanged is never published to the events topic")
async def test_status_change_publishes_worker_status_changed_event(stack):
    """behavior.md 7: every status change publishes WorkerStatusChanged (events.json)."""
    from corpus.events.tests.helpers import Collector
    p = await stack.make_project(trial=1)
    w = await stack.make_worker("trial")
    await stack.seed_asset(p, bucket=1, gold=COW)
    lease = (await stack.claim(w, p)).json()
    await stack.submit(w, lease, COW)
    from it_helpers import until
    await until(lambda: _standard(stack, w), what="standard")
    async with Collector(stack.cfg) as col:
        async def seen():
            return [e for e in col.events if e.event_type == "WorkerStatusChanged"
                    and e.payload.get("worker_id") == str(w)]
        got = await until(seen, timeout=15, what="WorkerStatusChanged on the topic")
    assert got[0].payload["from"] == "trial" and got[0].payload["to"] == "standard"
    assert got[0].shard_id == "identity" and got[0].bucket == -1


async def _standard(stack, w):
    return await stack.worker_status(w) == "standard"
