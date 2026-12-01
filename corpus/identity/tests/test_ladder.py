from __future__ import annotations

import asyncio
import uuid
from collections import Counter

import pytest

from corpus.common.db import Pools
from corpus.common.errors import NotFound
from corpus.contracts.interfaces import CreateWorker, Ladder, StatusCache, WorkerStatus
from corpus.identity import PgLadder, RedisStatusCache, recheck_task_id
from corpus.identity.tests.conftest import ev

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def feed(ladder, events, times=1):
    for _ in range(times):
        for e in events:
            await ladder.handle_event(e)


async def drive(ladder, max_steps=500, until=None):
    for _ in range(max_steps):
        n = await ladder.run_sagas_once()
        if until is not None and await until():
            return
        if n == 0:
            return
    raise AssertionError("saga did not settle")


async def saga_rows(env, worker):
    return await env.pools.identity.fetch(
        "SELECT * FROM sagas WHERE worker_id=$1 ORDER BY created_at", worker)


async def rechecks_for(env, worker_tasks):
    parents = [t for t, _ in worker_tasks]
    return await env.tasks_of("kind='recheck' AND parent_task_id = ANY($1::uuid[])", parents)


def spot_fail(worker, bucket=0):
    return ev("DisputeResolved", bucket, dispute_id=uuid.uuid4(), dispute_ref="d",
              task_id=uuid.uuid4(), kind="review_rejected", resolution="reject",
              resolved_by=uuid.uuid4(), labeler_id=worker, label_id=uuid.uuid4())


def check_pass(worker):
    return ev("ReviewRecorded", 0, review_id=uuid.uuid4(), review_task_id=uuid.uuid4(),
              reviewed_task_id=uuid.uuid4(), label_id=uuid.uuid4(), reviewer_id=uuid.uuid4(),
              labeler_id=worker, decision="approve", is_recheck=False)


# ------------------------------------------------------------------------- basics


async def test_protocols_and_workers(env):
    assert isinstance(env.ladder, Ladder)
    assert isinstance(env.ladder.cache, StatusCache)
    w = await env.worker(WorkerStatus.TRIAL)
    v = await env.ladder.get_worker(w)
    assert v.status == WorkerStatus.TRIAL and v.status_version == 1
    # create is idempotent
    v2 = await env.ladder.create_worker(CreateWorker(worker_id=w, display_name="other"))
    assert v2 == v
    with pytest.raises(NotFound):
        await env.ladder.get_worker(uuid.uuid4())


async def test_trial_pass_fail_and_replay(env):
    a, b = await env.worker(WorkerStatus.TRIAL), await env.worker(WorkerStatus.TRIAL)
    golds = [ev("GoldScored", 1, task_id=uuid.uuid4(), label_id=uuid.uuid4(), worker_id=a,
                project_id=env.project, passed=True, score=1.0) for _ in range(100)]
    await feed(env.ladder, golds[:99])
    assert (await env.ladder.get_worker(a)).status == WorkerStatus.TRIAL
    await feed(env.ladder, golds[99:])
    va = await env.ladder.get_worker(a)
    assert (va.status, va.trial_passes, va.status_version) == (WorkerStatus.STANDARD, 100, 2)
    await feed(env.ladder, golds, times=2)  # replay everything twice
    assert await env.ladder.get_worker(a) == va

    bev = [ev("GoldScored", 1, task_id=uuid.uuid4(), label_id=uuid.uuid4(), worker_id=b,
              project_id=env.project, passed=p, score=1.0) for p in [True] * 5 + [False]]
    await feed(env.ladder, bev)
    vb = await env.ladder.get_worker(b)
    assert (vb.status, vb.trial_passes) == (WorkerStatus.TRIAL_FAILED, 5)
    await feed(env.ladder, bev, times=2)
    assert await env.ladder.get_worker(b) == vb

    changes = [e for e in env.published if e.aggregate_id in (a, b)]
    assert [e.payload["to"] for e in changes] == ["standard", "trial_failed"]
    n = await env.pools.identity.fetchval(
        "SELECT count(*) FROM score_events WHERE worker_id=$1 AND kind='gold_pass'", a)
    assert n == 100


async def test_worker_task_index(env):
    w = await env.worker()
    e = ev("LabelSubmitted", 77, task_id=uuid.uuid4(), task_ref="t", label_id=uuid.uuid4(),
           worker_id=w, kind="label", project_id=env.project, asset_id=uuid.uuid4(),
           next_state="approved", created_at="2026-01-01T00:00:00+00:00")
    await feed(env.ladder, [e], times=3)
    rows = await env.pools.identity.fetch("SELECT * FROM worker_task_index WHERE worker_id=$1", w)
    assert len(rows) == 1 and rows[0]["bucket"] == 77


async def test_status_cache_ttl_and_invalidate(env):
    cache = RedisStatusCache(env.pools.identity, env.redis, env.cluster.settings())
    w = await env.worker()
    assert (await cache.get(w)).status == WorkerStatus.STANDARD
    ttl = await env.redis.ttl(cache.key(w))
    assert 0 < ttl <= 5
    await env.pools.identity.execute("UPDATE workers SET status='cut_off' WHERE worker_id=$1", w)
    assert (await cache.get(w)).status == WorkerStatus.STANDARD  # cached
    await cache.invalidate(w)
    assert (await cache.get(w)).status == WorkerStatus.CUT_OFF
    # a ladder status change deletes the key
    w2 = await env.worker()
    assert (await cache.get(w2)).status == WorkerStatus.STANDARD
    await env.ladder.handle_event(spot_fail(w2))
    assert await env.redis.get(cache.key(w2)) is None
    c = await cache.get(w2)
    assert (c.status, c.status_version) == (WorkerStatus.PROBATION, 2)
    with pytest.raises(NotFound):
        await cache.get(uuid.uuid4())
    # no redis: DB only
    assert (await RedisStatusCache(env.pools.identity, None).get(w)).status == WorkerStatus.CUT_OFF


async def test_promotion(env):
    w = await env.worker()
    await feed(env.ladder, [check_pass(w) for _ in range(199)])
    assert (await env.ladder.get_worker(w)).status == WorkerStatus.STANDARD
    await feed(env.ladder, [ev("ConsensusCompared", 0, pair_id=uuid.uuid4(), first_task_id=uuid.uuid4(),
                               second_task_id=uuid.uuid4(), first_worker_id=w,
                               second_worker_id=uuid.uuid4(), score=1.0, agreed=True,
                               comparer="x")])
    v = await env.ladder.get_worker(w)
    assert (v.status, v.checks_passed) == (WorkerStatus.REVIEWER, 200)

    # exactly 1% failures (2 of 200) promotes; 3 of 200 does not
    for failed, expect in ((2, WorkerStatus.REVIEWER), (3, WorkerStatus.STANDARD)):
        x = await env.worker()
        await env.pools.identity.execute("UPDATE workers SET checks_failed=$2 WHERE worker_id=$1",
                                         x, failed)
        await feed(env.ladder, [check_pass(x) for _ in range(200 - failed)])
        assert (await env.ladder.get_worker(x)).status == expect
    # flagged workers are never promoted
    f = await env.worker(WorkerStatus.FLAGGED)
    await feed(env.ladder, [check_pass(f) for _ in range(250)])
    v = await env.ladder.get_worker(f)
    assert v.status == WorkerStatus.FLAGGED and v.flagged


# ------------------------------------------------------------------------- probation / cut-off


async def test_saga_waits_for_not_before(env):
    lad = env.new_ladder(saga_delay_s=3600)
    w = await env.worker()
    await env.seed_labels(w, [0, 1, 2])
    await lad.handle_event(spot_fail(w))
    assert await lad.run_sagas_once() == 0
    s = (await saga_rows(env, w))[0]
    assert s["state"] == "running" and s["queued"] == 0


async def test_probation_all_rechecks_pass_flagged(env):
    lad = env.new_ladder(page_size=40)
    w = await env.worker(WorkerStatus.REVIEWER)
    buckets = [(i * 37) % 4096 for i in range(300)]
    labels = await env.seed_labels(w, buckets)
    in_review = await env.seed_labels(w, [5, 6, 7], state="in_review")
    fail = spot_fail(w)
    await feed(lad, [fail], times=2)
    v = await lad.get_worker(w)
    assert (v.status, v.status_version) == (WorkerStatus.PROBATION, 2)
    assert len(await saga_rows(env, w)) == 1

    await drive(lad)
    s = (await saga_rows(env, w))[0]
    assert s["state"] == "waiting_results" and s["queued"] == 300
    assert s["cursor"]["_phase"] == "verify" and all(
        s["cursor"][sid]["done"] for sid in env.pools.shard_ids())
    rcs = await rechecks_for(env, labels + in_review)
    assert len(rcs) == 300
    assert Counter(r["parent_task_id"] for r in rcs).most_common(1)[0][1] == 1
    assert {r["shard"] for r in rcs} == set(env.pools.shard_ids())
    for r in rcs:
        assert r["excluded_workers"] == [w] and r["priority"] == 21 and r["state"] == "queued"
        assert r["task_id"] == recheck_task_id(s["saga_id"], r["parent_task_id"])
    parents = await env.tasks_of("task_id = ANY($1::uuid[])", [t for t, _ in labels])
    assert {p["state"] for p in parents} == {"recheck_pending"}
    # outbox carries RecheckQueued for each
    n = 0
    for sid in env.pools.shard_ids():
        n += await (await env.pools.shard(sid)).fetchval(
            "SELECT count(*) FROM outbox WHERE event_type='RecheckQueued'")
    assert n == 300

    # running again does nothing
    assert await lad.run_sagas_once() == 0
    for r in rcs:
        await feed(lad, await env.decide_recheck(r, approve=True), times=2)
    await drive(lad)
    v = await lad.get_worker(w)
    assert (v.status, v.flagged) == (WorkerStatus.FLAGGED, True)
    s = (await saga_rows(env, w))[0]
    assert (s["state"], s["passed"], s["failed"]) == ("done", 300, 0)
    assert len(await rechecks_for(env, labels)) == 300  # nothing re-queued after passing
    tos = [e.payload["to"] for e in env.published if e.aggregate_id == w]
    assert tos == ["probation", "flagged"]
    # flagged + another failed spot check → probation again
    await lad.handle_event(spot_fail(w))
    assert (await lad.get_worker(w)).status == WorkerStatus.PROBATION


async def test_probation_bad_then_cutoff_covers_everything(env):
    lad = env.new_ladder(page_size=26)
    w = await env.worker()
    # skew: shard-0 gets 150 labels, others 50 each (round robin bucket % 4)
    b0 = [4 * i for i in range(150)]
    other = [4 * i + 1 + (i % 3) for i in range(150)]
    labels = await env.seed_labels(w, b0 + other)
    pending = await env.seed_labels(w, [8, 9, 10, 11], state="in_review")
    await lad.handle_event(spot_fail(w))
    await drive(lad)
    s = (await saga_rows(env, w))[0]
    assert s["queued"] == 300
    rcs = await rechecks_for(env, labels)
    # two confirmed-bad rechecks, a reviewer reject still awaiting the admin
    held = rcs[2]
    for i, r in enumerate(rcs):
        if i == 2:
            await feed(lad, await env.decide_recheck(r, approve=False, admin_confirms=False))
        else:
            await feed(lad, await env.decide_recheck(r, approve=i >= 2), times=2)
    assert await lad.run_sagas_once() == 0  # one undecided → still waiting
    assert (await lad.get_worker(w)).status == WorkerStatus.PROBATION
    await feed(lad, [ev("DisputeResolved", held["bucket"], dispute_id=uuid.uuid4(), dispute_ref="d",
                        task_id=held["parent_task_id"], kind="recheck_failed", resolution="approve",
                        resolved_by=uuid.uuid4(), labeler_id=w, label_id=None)])
    await env.set_task_state(held["parent_task_id"], held["bucket"], "approved")
    # meanwhile the in-review labels finish their normal path as approved
    for t, b in pending:
        await env.set_task_state(t, b, "approved")

    # Simulate bucket moves in the cut-off saga: after 2 scan steps shards 1-3 are done,
    # shard-0 is at 52 of 151. Move a shard-0 bucket whose labels are not yet scanned to
    # shard-1 (cursor done) — only the verification pass can find it.
    await lad.run_sagas_once()  # probation outcome → cut_off + cutoff saga
    v = await lad.get_worker(w)
    assert v.status == WorkerStatus.CUT_OFF
    sagas = await saga_rows(env, w)
    assert [x["kind"] for x in sagas] == ["probation_recheck", "cutoff_recheck"]
    assert sagas[0]["state"] == "done" and (sagas[0]["passed"], sagas[0]["failed"]) == (298, 2)
    cut = sagas[1]
    await lad.run_sagas_once()
    await lad.run_sagas_once()
    cur = (await saga_rows(env, w))[1]["cursor"]
    assert cur["shard-1"]["done"] and not cur["shard-0"].get("done")
    late_bucket = b0[-1]  # created last on shard-0 → not yet scanned
    await env.move_bucket(late_bucket, "shard-1")
    # and a move in the middle of the first verification pass → that pass must repeat
    moved = []

    async def hook(s):
        if not moved:
            moved.append(1)
            await env.move_bucket(b0[-2], "shard-2")
    lad.sagas.verify_hook = hook
    for _ in range(50):  # finish the cursor scan only
        if (await saga_rows(env, w))[1]["cursor"].get("_phase") == "verify":
            break
        await lad.run_sagas_once()
    late_task = next(t for t, b in labels if b == late_bucket)
    late_rc = await env.tasks_of("kind='recheck' AND parent_task_id=$1", late_task)
    assert not any(r["task_id"] == recheck_task_id(cut["saga_id"], late_task) for r in late_rc)
    await drive(lad, until=None)
    late_rc = await env.tasks_of("kind='recheck' AND parent_task_id=$1", late_task)
    assert any(r["task_id"] == recheck_task_id(cut["saga_id"], late_task) for r in late_rc)
    cut = (await saga_rows(env, w))[1]
    assert cut["state"] == "waiting_results"
    assert cut["cursor"]["_verify_passes"] >= 2

    all_labels = labels + pending
    rcs2 = [r for r in await rechecks_for(env, all_labels)
            if r["task_id"] == recheck_task_id(cut["saga_id"], r["parent_task_id"])]
    # every label that was approved got a cut-off recheck (297 passed + 1 admin-approved + 4 late)
    assert len(rcs2) == cut["queued"] == 302
    assert len({r["parent_task_id"] for r in rcs2}) == 302
    parents = {r["parent_task_id"] for r in rcs2}
    assert (late_bucket in {r["bucket"] for r in rcs2}) and all(t in parents for t, _ in pending)
    # no task has two rechecks from the same saga anywhere
    allrc = await rechecks_for(env, all_labels)
    assert len({r["task_id"] for r in allrc}) == len(allrc)

    for r in rcs2:
        await feed(lad, await env.decide_recheck(r, approve=True))
    await drive(lad)
    cut = (await saga_rows(env, w))[1]
    assert cut["state"] == "done" and cut["cursor"]["_final_passes"] >= 1
    # I8-style: every label is rechecked or rejected
    states = await env.tasks_of("task_id = ANY($1::uuid[])", [t for t, _ in all_labels])
    assert len(states) == len(all_labels)
    rechecked = {r["parent_task_id"] for r in await rechecks_for(env, all_labels)}
    for t in states:
        assert t["state"] == "rejected" or t["task_id"] in rechecked
    assert [e.payload["to"] for e in env.published if e.aggregate_id == w] == ["probation", "cut_off"]


async def test_concurrent_saga_runners_no_duplicates(env):
    w = await env.worker()
    labels = await env.seed_labels(w, [(i * 13) % 4096 for i in range(200)])
    await env.ladder.handle_event(spot_fail(w))
    pools2 = await Pools(env.cluster.identity_dsn, env.cluster.settings()).start()
    try:
        l1 = env.new_ladder(page_size=7)
        l2 = env.new_ladder(pools2, page_size=7)
        for _ in range(200):
            n = await asyncio.gather(l1.run_sagas_once(), l2.run_sagas_once(),
                                     l1.run_sagas_once(), l2.run_sagas_once())
            if (await saga_rows(env, w))[0]["state"] == "waiting_results":
                break
        s = (await saga_rows(env, w))[0]
        assert s["state"] == "waiting_results" and s["queued"] == 200
        rcs = await rechecks_for(env, labels)
        assert len(rcs) == 200 and len({r["parent_task_id"] for r in rcs}) == 200

        # race the per-task queue transaction itself (state-transition guard, no saga lock)
        w2 = await env.worker()
        [(t, b)] = await env.seed_labels(w2, [42])
        sid = uuid.uuid4()
        res = await asyncio.gather(*[
            (l1 if i % 2 else l2).sagas.queue_recheck(sid, w2, t, b) for i in range(10)])
        assert sum(res) == 1
        assert len(await rechecks_for(env, [(t, b)])) == 1
    finally:
        await pools2.close()


async def test_check_fail_outside_spot_statuses(env):
    t = await env.worker(WorkerStatus.TRIAL)
    c = await env.worker(WorkerStatus.CUT_OFF)
    for w in (t, c):
        await feed(env.ladder, [spot_fail(w)])
        assert len(await saga_rows(env, w)) == 0
    assert (await env.ladder.get_worker(c)).status == WorkerStatus.CUT_OFF
    # unknown worker: skipped, no crash
    await env.ladder.handle_event(spot_fail(uuid.uuid4()))


async def test_run_forever_stops(env):
    stop = asyncio.Event()
    task = asyncio.create_task(env.ladder.run_forever(stop))
    await asyncio.sleep(0.2)
    stop.set()
    await asyncio.wait_for(task, 3)


async def test_exactly_one_bad_cuts_off_and_final_pass_queues_late_approval(env):
    lad = env.new_ladder(page_size=16)
    w = await env.worker()
    labels = await env.seed_labels(w, [i * 3 for i in range(40)])
    [(late_t, late_b)] = await env.seed_labels(w, [999], state="in_review")
    await lad.handle_event(spot_fail(w))
    await drive(lad)
    rcs = await rechecks_for(env, labels)
    assert len(rcs) == 40
    for i, r in enumerate(rcs):
        await feed(lad, await env.decide_recheck(r, approve=i != 0))  # exactly ONE confirmed bad
    await drive(lad)
    assert (await lad.get_worker(w)).status == WorkerStatus.CUT_OFF
    cut = (await saga_rows(env, w))[1]
    assert cut["kind"] == "cutoff_recheck" and cut["state"] == "waiting_results"
    assert cut["queued"] == 39  # the in_review label keeps its normal path

    def mine(rows):
        return [r for r in rows if r["task_id"] == recheck_task_id(cut["saga_id"], r["parent_task_id"])]
    assert mine(await rechecks_for(env, [(late_t, late_b)])) == []
    rcs2 = mine(await rechecks_for(env, labels))
    for r in rcs2[:-1]:
        await feed(lad, await env.decide_recheck(r, approve=True))
    await env.set_task_state(late_t, late_b, "approved")  # its review approved it
    await feed(lad, await env.decide_recheck(rcs2[-1], approve=True))
    await drive(lad)
    cut = (await saga_rows(env, w))[1]
    assert cut["state"] == "waiting_results" and cut["queued"] == 40
    [late_rc] = mine(await rechecks_for(env, [(late_t, late_b)]))
    await feed(lad, await env.decide_recheck(late_rc, approve=True))
    await drive(lad)
    cut = (await saga_rows(env, w))[1]
    assert (cut["state"], cut["passed"], cut["queued"]) == ("done", 40, 40)


async def test_crash_mid_page_and_resume_from_cursor(env):
    w = await env.worker()
    labels = await env.seed_labels(w, [i * 5 for i in range(60)])
    await env.ladder.handle_event(spot_fail(w))

    # crash after 5 shard commits inside one page: the identity cursor update rolls back
    lad = env.new_ladder(page_size=50)
    real = lad.sagas.queue_recheck
    done = []

    async def crashing(*a):
        if len(done) >= 5:
            raise RuntimeError("simulated crash")
        ok = await real(*a)
        done.append(ok)
        return ok
    lad.sagas.queue_recheck = crashing
    with pytest.raises(RuntimeError):
        await lad.run_sagas_once()
    s = (await saga_rows(env, w))[0]
    assert s["cursor"] == {} and s["queued"] == 0
    assert len(await rechecks_for(env, labels)) == 5  # committed on the shards

    # step by step with "restarts": each fresh instance continues from the stored cursor
    per_shard = {}
    for sid in env.pools.shard_ids():
        rows = await (await env.pools.shard(sid)).fetch(
            "SELECT label_id, created_at FROM label_versions WHERE worker_id=$1", w)
        per_shard[sid] = sorted(rows, key=lambda r: (r["created_at"], r["label_id"]))
    for k in (1, 2):
        await env.new_ladder(page_size=4).run_sagas_once()
        cur = (await saga_rows(env, w))[0]["cursor"]
        for sid, rows in per_shard.items():
            assert cur[sid]["last_label_id"] == str(rows[4 * k - 1]["label_id"])
    await drive(env.new_ladder(page_size=4))
    s = (await saga_rows(env, w))[0]
    rcs = await rechecks_for(env, labels)
    assert s["state"] == "waiting_results" and s["queued"] == len(rcs) == 60
    assert len({r["parent_task_id"] for r in rcs}) == 60


# ------------------------------------------------------------------------- orchestrator rulings


def resolved(worker, task, bucket, resolution="reject", kind="review_rejected"):
    return ev("DisputeResolved", bucket, dispute_id=uuid.uuid4(), dispute_ref="d", task_id=task,
              kind=kind, resolution=resolution, resolved_by=uuid.uuid4(), labeler_id=worker,
              label_id=uuid.uuid4())


async def _probation_with_labels(env, lad, n=6):
    """Worker on probation with n approved (pre-probation) labels, saga scanned to waiting."""
    w = await env.worker()
    labels = await env.seed_labels(w, [i * 7 for i in range(n)])
    old_review = await env.seed_labels(w, [500], state="in_review")  # submitted BEFORE probation
    await lad.handle_event(spot_fail(w))
    await drive(lad)
    return w, labels, old_review


async def test_ruling_probation_time_rejection_counts_as_additional_bad(env):
    from datetime import datetime, timedelta, timezone
    lad = env.new_ladder()
    later = datetime.now(timezone.utc) + timedelta(seconds=5)

    # A: a label submitted WHILE on probation, confirmed bad → cut_off even with all rechecks passing
    a, labels, old = await _probation_with_labels(env, lad)
    [(new_t, new_b)] = await env.seed_labels(a, [600], state="in_review", start=later)
    await env.set_task_state(new_t, new_b, "disputed", "rejected")
    await feed(lad, [resolved(a, new_t, new_b)], times=2)
    fact = await env.pools.identity.fetchrow(
        "SELECT detail FROM score_events WHERE worker_id=$1 AND kind='check_fail' AND task_id=$2",
        a, new_t)
    saga = (await saga_rows(env, a))[0]
    assert fact["detail"]["probation_saga"] == str(saga["saga_id"])
    for r in await rechecks_for(env, labels):
        await feed(lad, await env.decide_recheck(r, approve=True))
    await drive(lad)
    assert (await lad.get_worker(a)).status == WorkerStatus.CUT_OFF
    assert (await saga_rows(env, a))[0]["failed"] == 0  # cut off by the probation-time label alone

    # B: a confirmed rejection of a label submitted BEFORE probation does not count → flagged
    b, labels_b, old_b = await _probation_with_labels(env, lad)
    [(ot, ob)] = old_b
    await env.set_task_state(ot, ob, "disputed", "rejected")
    await feed(lad, [resolved(b, ot, ob)])
    fact = await env.pools.identity.fetchrow(
        "SELECT detail FROM score_events WHERE worker_id=$1 AND kind='check_fail' AND task_id=$2",
        b, ot)
    assert "probation_saga" not in fact["detail"]
    for r in await rechecks_for(env, labels_b):
        await feed(lad, await env.decide_recheck(r, approve=True))
    await drive(lad)
    v = await lad.get_worker(b)
    assert (v.status, v.flagged) == (WorkerStatus.FLAGGED, True)


async def test_ruling_gold_labels_never_rechecked(env):
    lad = env.new_ladder(page_size=5)
    w = await env.worker()
    labels = await env.seed_labels(w, [i * 11 for i in range(12)])
    golds = await env.seed_labels(w, [i * 13 + 1 for i in range(8)], kind="gold")
    await lad.handle_event(spot_fail(w))
    await drive(lad)
    assert (await saga_rows(env, w))[0]["queued"] == 12
    assert await rechecks_for(env, golds) == []
    rcs = await rechecks_for(env, labels)
    for i, r in enumerate(rcs):
        await feed(lad, await env.decide_recheck(r, approve=i != 0))
    await drive(lad)
    assert (await lad.get_worker(w)).status == WorkerStatus.CUT_OFF
    cut = (await saga_rows(env, w))[1]
    assert cut["queued"] == 11  # every non-gold approved label again; never gold
    assert await rechecks_for(env, golds) == []
    gold_states = await env.tasks_of("task_id = ANY($1::uuid[])", [t for t, _ in golds])
    assert {g["state"] for g in gold_states} == {"approved"}
    # the guard in the queue transaction itself refuses gold too
    assert await lad.sagas.queue_recheck(cut["saga_id"], w, *golds[0]) is False


async def test_ruling_late_approval_after_cutoff_done_is_rechecked(env):
    lad = env.new_ladder()
    w = await env.worker()
    labels = await env.seed_labels(w, [3, 4, 5])
    pending = await env.seed_labels(w, [6, 7], state="in_review")
    await lad.handle_event(spot_fail(w))
    await drive(lad)
    for i, r in enumerate(await rechecks_for(env, labels)):
        await feed(lad, await env.decide_recheck(r, approve=i != 0))
    await drive(lad)
    assert (await lad.get_worker(w)).status == WorkerStatus.CUT_OFF
    cut = (await saga_rows(env, w))[1]
    mine = lambda rows: [r for r in rows if r["task_id"] == recheck_task_id(cut["saga_id"], r["parent_task_id"])]
    for r in mine(await rechecks_for(env, labels)):
        await feed(lad, await env.decide_recheck(r, approve=True))
    await drive(lad)
    cut = (await saga_rows(env, w))[1]
    assert cut["state"] == "done" and cut["queued"] == 2
    assert mine(await rechecks_for(env, pending)) == []

    # the two pending labels finish their normal path as approved after the saga is done
    (t1, b1), (t2, b2) = pending
    await env.set_task_state(t1, b1, "approved")
    await env.set_task_state(t2, b2, "disputed", "approved")
    events = [ev("WorkApproved", b1, task_id=t1, worker_id=w, entry_id=uuid.uuid4()),
              resolved(w, t2, b2, resolution="approve", kind="review_rejected")]
    await feed(lad, events, times=2)  # replay is idempotent
    late = mine(await rechecks_for(env, pending))
    assert sorted(r["parent_task_id"] for r in late) == sorted([t1, t2])
    assert (await saga_rows(env, w))[1]["queued"] == 4
    # their results are attributed to the finished cutoff saga
    for r in late:
        await feed(lad, await env.decide_recheck(r, approve=True))
    cut = (await saga_rows(env, w))[1]
    assert (cut["state"], cut["passed"], cut["queued"]) == ("done", 4, 4)

    # approvals for a non-cut-off worker do nothing
    other = await env.worker()
    [(t3, b3)] = await env.seed_labels(other, [8])
    await lad.handle_event(ev("WorkApproved", b3, task_id=t3, worker_id=other, entry_id=uuid.uuid4()))
    assert await rechecks_for(env, [(t3, b3)]) == []


# ------------------------------------------------------------------------- FINDING-200


async def test_finding200_outcome_waits_for_open_probation_time_review(env):
    """Rechecks all pass while a probation-time label sits in an open dispute: the outcome must
    wait; the admin's later reject is an additional bad → cut_off (not flagged → probation)."""
    from datetime import datetime, timedelta, timezone
    lad = env.new_ladder()
    later = datetime.now(timezone.utc) + timedelta(seconds=5)
    w, labels, _old = await _probation_with_labels(env, lad)
    [(t, b)] = await env.seed_labels(w, [600], state="in_review", start=later)
    await env.set_task_state(t, b, "disputed")
    for r in await rechecks_for(env, labels):
        await feed(lad, await env.decide_recheck(r, approve=True))
    await drive(lad)
    assert (await lad.get_worker(w)).status == WorkerStatus.PROBATION
    assert (await saga_rows(env, w))[0]["state"] == "waiting_results"
    await env.set_task_state(t, b, "rejected")
    await feed(lad, [resolved(w, t, b)])
    await drive(lad)
    assert (await lad.get_worker(w)).status == WorkerStatus.CUT_OFF
    sagas = await saga_rows(env, w)
    assert [(s["kind"], s["state"]) for s in sagas][0] == ("probation_recheck", "done")
    assert sagas[1]["kind"] == "cutoff_recheck"


async def test_finding200_open_probation_time_review_approved_then_flagged(env):
    from datetime import datetime, timedelta, timezone
    lad = env.new_ladder()
    later = datetime.now(timezone.utc) + timedelta(seconds=5)
    w, labels, _old = await _probation_with_labels(env, lad)
    [(t, b)] = await env.seed_labels(w, [601], state="in_review", start=later)
    for r in await rechecks_for(env, labels):
        await feed(lad, await env.decide_recheck(r, approve=True))
    await drive(lad)
    assert (await lad.get_worker(w)).status == WorkerStatus.PROBATION
    await env.set_task_state(t, b, "approved")
    await drive(lad)
    v = await lad.get_worker(w)
    assert (v.status, v.flagged) == (WorkerStatus.FLAGGED, True)


async def test_finding200_outcome_waits_for_unconsumed_rejection_fact(env):
    """The shard already shows the probation-time label `rejected` but the ladder has not consumed
    the DisputeResolved yet (outbox lag): the outcome must wait for the fact."""
    from datetime import datetime, timedelta, timezone
    lad = env.new_ladder()
    later = datetime.now(timezone.utc) + timedelta(seconds=5)
    w, labels, _old = await _probation_with_labels(env, lad)
    [(t, b)] = await env.seed_labels(w, [602], state="in_review", start=later)
    await env.set_task_state(t, b, "disputed", "rejected")
    for r in await rechecks_for(env, labels):
        await feed(lad, await env.decide_recheck(r, approve=True))
    await drive(lad)
    assert (await lad.get_worker(w)).status == WorkerStatus.PROBATION
    await feed(lad, [resolved(w, t, b)], times=2)
    await drive(lad)
    assert (await lad.get_worker(w)).status == WorkerStatus.CUT_OFF
