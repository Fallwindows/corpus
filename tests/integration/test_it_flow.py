"""End-to-end flows through the real HTTP app against real Postgres/Redis/Redpanda/OpenSearch."""
import uuid

import pytest

from corpus.common.ids import parse_dispute_ref, parse_task_ref
from it_helpers import until

pytestmark = pytest.mark.asyncio(loop_scope="session")

COW = {"cls": "cow"}
HORSE = {"cls": "horse"}


async def claim_ok(stack, worker, project, role="labeler"):
    r = await stack.claim(worker, project, role)
    assert r.status_code == 200, r.text
    return r.json()


async def test_plain_label_approved_with_ledger_and_events(stack):
    p = await stack.make_project()
    w = await stack.make_worker("standard")
    a = await stack.seed_asset(p)
    lease = await claim_ok(stack, w, p)
    assert lease["task_ref"] == a["task_ref"] and lease["kind"] == "label"
    assert lease["lease_token"] == 1 and lease["schema_id"] == "classify"
    assert lease["asset"]["thumb_url"].startswith("http")
    assert lease["label_under_review"] is None
    r = await stack.submit(w, lease, COW)
    assert r.status_code == 200 and r.json()["next_state"] == "approved"
    assert await stack.task_state(a["task_ref"]) == "approved"
    led = await stack.rows("SELECT entry_type, worker_id FROM work_ledger WHERE task_id=$1", a["task_id"])
    assert [(x["entry_type"], x["worker_id"]) for _, x in led] == [("approved", w)]
    # the task's rows live on exactly the owning shard
    owner = await stack.svc.router.shard_for_bucket(a["bucket"])
    rows = await stack.rows("SELECT 1 FROM tasks WHERE task_id=$1", a["task_id"])
    assert [s for s, _ in rows] == [owner]
    # outbox -> redpanda -> read model
    # eventually consistent read model: wait for the FINAL state, not just the doc's existence
    async def approved_doc():
        docs = await stack.os_search("tasks", {"term": {"task_id": str(a["task_id"])}})
        return [d for d in docs if d.get("state") == "approved" and d.get("work_approved") is True]
    await until(approved_doc, what="approved task doc in OpenSearch")


async def test_double_label_agreement(stack):
    p = await stack.make_project(double=1.0)
    a_, b_ = await stack.make_worker(), await stack.make_worker()
    asset = await stack.seed_asset(p)
    l1 = await claim_ok(stack, a_, p)
    r1 = await stack.submit(a_, l1, COW)
    assert r1.json()["next_state"] == "in_consensus"
    # labeler A can never get the double-label task for their own work
    assert (await stack.claim(a_, p)).status_code == 204
    l2 = await claim_ok(stack, b_, p)
    assert l2["kind"] == "double_label" and l2["label_under_review"] is None      # blind
    assert l2["asset"]["asset_id"] == l1["asset"]["asset_id"]
    assert parse_task_ref(l2["task_ref"])[0] == asset["bucket"]                    # same bucket/shard
    r2 = await stack.submit(b_, l2, {"cls": "cow"})
    assert r2.status_code == 200 and r2.json()["next_state"] == "approved"
    assert await stack.task_state(l1["task_ref"]) == "approved"
    led = await stack.rows("SELECT worker_id FROM work_ledger WHERE entry_type='approved' AND task_id = ANY($1::uuid[])",
                           [parse_task_ref(l1["task_ref"])[1], parse_task_ref(l2["task_ref"])[1]])
    assert {x["worker_id"] for _, x in led} >= {a_, b_}
    pair = await stack.rows("SELECT agreed, first_worker_id, second_worker_id, comparer FROM consensus_pairs "
                            "WHERE asset_id=$1", asset["asset_id"])
    assert len(pair) == 1 and pair[0][1]["agreed"] is True
    assert pair[0][1]["first_worker_id"] != pair[0][1]["second_worker_id"]
    assert pair[0][1]["comparer"].startswith("classify_exact")
    assert await stack.open_disputes() == [] or all(
        d["asset_id"] != str(asset["asset_id"]) for d in await stack.open_disputes())


async def test_double_label_disagreement_dispute_admin_resolve_and_readmodel(stack):
    p = await stack.make_project(double=1.0)
    a_, b_, admin = await stack.make_worker(), await stack.make_worker(), uuid.uuid4()
    asset = await stack.seed_asset(p)
    l1 = await claim_ok(stack, a_, p)
    await stack.submit(a_, l1, COW)
    l2 = await claim_ok(stack, b_, p)
    r2 = await stack.submit(b_, l2, HORSE)
    assert r2.json()["next_state"] == "disputed"
    assert await stack.task_state(l1["task_ref"]) == "disputed"

    ds = [d for d in await stack.open_disputes() if d["asset_id"] == str(asset["asset_id"])]
    assert len(ds) == 2 and {d["kind"] for d in ds} == {"consensus_disagreement"}
    assert {d["task_ref"] for d in ds} == {l1["task_ref"], l2["task_ref"]}
    assert {d["labeler_id"] for d in ds} == {str(a_), str(b_)}
    assert all(d["state"] == "open" and d["dispute_ref"].startswith("d") for d in ds)
    # nothing was reassigned automatically
    assert (await stack.claim(await stack.make_worker(), p)).status_code == 204

    # the read model sees both open disputes via outbox -> relay -> consumer
    ids = {str(parse_dispute_ref(d["dispute_ref"])[1]) for d in ds}

    async def os_open():
        docs = await stack.os_search("disputes", {"terms": {"dispute_id": list(ids)}})
        return len(docs) == 2 and all(x["state"] == "open" for x in docs)
    await until(os_open, what="2 open dispute docs")

    by_task = {d["task_ref"]: d for d in ds}
    ok = await stack.resolve(admin, by_task[l1["task_ref"]]["dispute_ref"], "approve")
    bad = await stack.resolve(admin, by_task[l2["task_ref"]]["dispute_ref"], "reject")
    assert ok.json()["task_state"] == "approved" and bad.json()["task_state"] == "rejected"
    assert await stack.task_state(l1["task_ref"]) == "approved"
    assert await stack.task_state(l2["task_ref"]) == "rejected"
    led = await stack.rows("SELECT worker_id, entry_type FROM work_ledger WHERE task_id = ANY($1::uuid[])",
                           [parse_task_ref(l1["task_ref"])[1], parse_task_ref(l2["task_ref"])[1]])
    assert [(x["worker_id"], x["entry_type"]) for _, x in led] == [(a_, "approved")]
    ex = await stack.rows("SELECT e.reason FROM export_exclusions e JOIN label_versions l USING (label_id) "
                          "WHERE l.task_id = ANY($1::uuid[])",
                          [parse_task_ref(l1["task_ref"])[1], parse_task_ref(l2["task_ref"])[1]])
    assert [x["reason"] for _, x in ex] == ["admin_rejected"]
    assert not [d for d in await stack.open_disputes() if d["asset_id"] == str(asset["asset_id"])]

    async def os_resolved():
        docs = await stack.os_search("disputes", {"terms": {"dispute_id": list(ids)}})
        return len(docs) == 2 and all(x["state"] == "resolved" for x in docs)
    await until(os_resolved, what="resolved docs")
    # replay of the resolve with the same key is idempotent; a different key hits INVALID_STATE
    again = await stack.resolve(admin, by_task[l2["task_ref"]]["dispute_ref"], "reject")
    assert again.status_code == 409 and again.json()["error"]["code"] == "INVALID_STATE"


async def test_spot_check_review_approve_and_reject_flow(stack):
    p = await stack.make_project(spot=1.0)
    lab, rev, admin = await stack.make_worker(), await stack.make_worker("reviewer"), uuid.uuid4()
    a1, a2 = await stack.seed_asset(p), await stack.seed_asset(p)
    l1 = await claim_ok(stack, lab, p)
    l2 = await claim_ok(stack, lab, p)
    for lease in (l1, l2):
        r = await stack.submit(lab, lease, COW)
        assert r.json()["next_state"] == "in_review"
    # labeler is not a reviewer and may not claim reviews
    assert (await stack.claim(lab, p, "reviewer")).status_code == 403
    rv1 = await claim_ok(stack, rev, p, "reviewer")
    rv2 = await claim_ok(stack, rev, p, "reviewer")
    assert rv1["kind"] == "review" and rv1["label_under_review"] == COW
    assert "worker" not in str(rv1["label_under_review"]).lower()      # labeler identity not revealed
    first = {l1["task_ref"]: l1, l2["task_ref"]: l2}
    res = []
    for lease, decision in ((rv1, "approve"), (rv2, "reject")):
        r = await stack.decide(rev, lease, decision, "because")
        assert r.status_code == 200, r.text
        res.append(r.json())
    approved, rejected = res
    assert approved["reviewed_task_state"] == "approved" and approved["dispute_ref"] is None
    assert rejected["reviewed_task_state"] == "disputed" and rejected["dispute_ref"]
    assert await stack.task_state(approved["reviewed_task_ref"]) == "approved"
    assert await stack.task_state(rejected["reviewed_task_ref"]) == "disputed"
    # rejected work waits for the admin, not auto-reassigned
    assert (await stack.claim(rev, p, "reviewer")).status_code == 204
    ds = [d for d in await stack.open_disputes(kind="review_rejected")
          if d["task_ref"] == rejected["reviewed_task_ref"]]
    assert len(ds) == 1 and ds[0]["labeler_id"] == str(lab)
    r = await stack.resolve(admin, rejected["dispute_ref"], "reject")
    assert r.json()["task_state"] == "rejected"
    led = await stack.rows("SELECT task_id FROM work_ledger WHERE task_id = ANY($1::uuid[]) "
                           "AND entry_type='approved'", [parse_task_ref(l1["task_ref"])[1], parse_task_ref(l2["task_ref"])[1]])
    assert len(led) == 1                       # only the approved one is paid
    # labeler passes the (admin-confirmed) check failure -> ladder: probation
    await until(lambda: _status_is(stack, lab, "probation"), what="probation after confirmed bad label")
    me = await stack.call("GET", "/v1/workers/me", worker=lab)
    assert me.json()["status"] == "probation" and me.json()["checks_failed"] == 1


async def _status_is(stack, wid, status):
    return await stack.worker_status(wid) == status


async def test_reviewer_never_reviews_own_label(stack):
    p = await stack.make_project(spot=1.0)
    rev = await stack.make_worker("reviewer")
    await stack.seed_asset(p)
    lease = await claim_ok(stack, rev, p)
    r = await stack.submit(rev, lease, COW)
    assert r.json()["next_state"] == "in_review"
    assert (await stack.claim(rev, p, "reviewer")).status_code == 204
    other = await stack.make_worker("reviewer")
    assert (await stack.claim(other, p, "reviewer")).status_code == 200


async def test_trial_gold_path_passes_after_trial_size_gold_and_promotes(stack):
    p = await stack.make_project(trial=4)
    w = await stack.make_worker("trial")
    for b in (0, 1, 2, 3):                        # one gold asset on each of the 4 shards
        await stack.seed_asset(p, bucket=b, gold=COW)
    await stack.seed_asset(p, bucket=5)           # an ordinary label task: trial worker must not get it
    done = 0
    shards = set()
    while done < 4:
        lease = await claim_ok(stack, w, p)
        assert lease["kind"] == "gold"
        shards.add(await stack.svc.router.shard_for_bucket(parse_task_ref(lease["task_ref"])[0]))
        r = await stack.submit(w, lease, COW)
        assert r.status_code == 200 and r.json()["next_state"] == "approved"
        done += 1
    assert len(shards) == 4
    await until(lambda: _status_is(stack, w, "standard"), what="trial pass -> standard")
    me = (await stack.call("GET", "/v1/workers/me", worker=w)).json()
    assert me["trial_passes"] == 4
    # gold never enters the ledger
    assert not await stack.rows("SELECT 1 FROM work_ledger WHERE worker_id=$1", w)
    # once standard, the worker now receives ordinary label tasks
    await stack.redis.delete(f"{stack.cfg.redis_prefix}wstatus:{w}")
    lease = await claim_ok(stack, w, p)
    assert lease["kind"] == "label"


async def test_trial_gold_fail_goes_to_dispute_and_trial_failed(stack):
    p = await stack.make_project(trial=2)
    w = await stack.make_worker("trial")
    for b in (4, 5):
        await stack.seed_asset(p, bucket=b, gold=COW)
    lease = await claim_ok(stack, w, p)
    r = await stack.submit(w, lease, HORSE)
    assert r.json()["next_state"] == "disputed"
    ds = [d for d in await stack.open_disputes(kind="gold_failed") if d["labeler_id"] == str(w)]
    assert len(ds) == 1
    await until(lambda: _status_is(stack, w, "trial_failed"), what="trial_failed")
    assert (await stack.claim(w, p)).status_code == 403
    r = await stack.call("POST", f"/v1/tasks/{lease['task_ref']}/submit", worker=w, json={
        "lease_token": 1, "schema_id": "classify", "schema_version": 1, "payload": COW})
    assert r.status_code in (403, 409)


async def test_trial_with_too_few_gold_assets_cannot_finish(stack):
    p = await stack.make_project(trial=5)
    w = await stack.make_worker("trial")
    for b in (6, 7):
        await stack.seed_asset(p, bucket=b, gold=COW)
    assert (await stack.claim(w, p)).status_code == 204


async def test_gold_tasks_are_per_worker_trial_size_and_never_repeat(stack):
    p = await stack.make_project(trial=6)
    ws = [await stack.make_worker("trial") for _ in range(2)]
    for i in range(7):
        await stack.seed_asset(p, bucket=8 + i, gold=COW)
    for w in ws:
        seen = [(await claim_ok(stack, w, p))["task_ref"] for _ in range(3)]
        assert len(set(seen)) == 3
        rows = await stack.rows("SELECT asset_id FROM tasks WHERE project_id=$1 AND assigned_worker=$2 "
                                "AND kind='gold'", p, w)
        assert len(rows) == 6 and len({r["asset_id"] for _, r in rows}) == 6      # trial_size, distinct


async def test_idempotent_submit_replay_through_http(stack):
    p = await stack.make_project()
    w = await stack.make_worker()
    await stack.seed_asset(p)
    lease = await claim_ok(stack, w, p)
    r1 = await stack.submit(w, lease, COW, key="k-same")
    r2 = await stack.submit(w, lease, COW, key="k-same")
    assert r1.status_code == r2.status_code == 200 and r1.json() == r2.json()
    assert r2.headers["idempotent-replay"] == "true" and "idempotent-replay" not in r1.headers
    r3 = await stack.submit(w, lease, HORSE, key="k-same")
    assert r3.status_code == 409 and r3.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    n = await stack.rows("SELECT count(*) AS n FROM label_versions WHERE task_id=$1",
                         parse_task_ref(lease["task_ref"])[1])
    assert sum(x["n"] for _, x in n) == 1
    led = await stack.rows("SELECT count(*) AS n FROM work_ledger WHERE task_id=$1",
                           parse_task_ref(lease["task_ref"])[1])
    assert sum(x["n"] for _, x in led) == 1


async def test_expired_lease_rejected_then_sweeper_requeues_and_old_token_dead(stack):
    p = await stack.make_project()
    w1, w2 = await stack.make_worker(), await stack.make_worker()
    await stack.seed_asset(p)
    lease = await claim_ok(stack, w1, p)
    await stack.expire_lease(lease["task_ref"])
    r = await stack.submit(w1, lease, COW)
    assert r.status_code == 409 and r.json()["error"]["code"] == "LEASE_EXPIRED"
    n = 0
    for sid in stack.pools.shard_ids():
        n += await stack.svc.engine.sweep_expired(sid)
    assert n >= 1
    assert await stack.task_state(lease["task_ref"]) == "queued"
    l2 = await claim_ok(stack, w2, p)
    assert l2["task_ref"] == lease["task_ref"] and l2["lease_token"] == 2
    old = await stack.submit(w1, lease, COW)
    assert old.status_code == 409 and old.json()["error"]["code"] == "LEASE_MISMATCH"
    assert (await stack.submit(w2, l2, COW)).status_code == 200
    # the event stream carries LeaseExpired for the sweep
    ev = await stack.rows("SELECT event_type FROM outbox WHERE aggregate_id=$1 ORDER BY seq",
                          parse_task_ref(lease["task_ref"])[1])
    types = [x["event_type"] for _, x in ev]
    assert types[:3] == ["TaskCreated", "TaskLeased", "LeaseExpired"]


async def _drained(stack):
    return await stack.unpublished() == 0
