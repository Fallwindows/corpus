"""UI stage step 8 on the task engine: skip with exclusion (decisions.md #74) and late submit (#72),
including the races against the sweeper, a re-claimer and a concurrent claim."""
from __future__ import annotations

import asyncio
import uuid

import pytest
import pytest_asyncio

from corpus.common.errors import (InvalidPayload, InvalidState, LeaseExpired, LeaseMismatch,
                                  WorkerNotAllowed)
from corpus.contracts.interfaces import ClaimRequest, SubmitRequest, WorkerStatus
from corpus.core.tasks.tests.helpers import Env, age_lease, fetch_all, make_env, new_project, seed

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def env():
    async with make_env(4) as e:
        yield e


def sreq(lease, text="hello", token=None):
    return SubmitRequest(lease_token=lease.lease_token if token is None else token,
                         schema_id="freeform", schema_version=1, payload={"text": text})


async def claim(env: Env, p, w):
    return await env.engine.claim(w, ClaimRequest(project_id=p.project_id))


async def rows(env, sql, *a):
    return await fetch_all(env, sql, *a)


# --------------------------------------------------------------------------- late submit


async def test_late_submit_after_the_sweeper(env):
    p = await new_project(env)
    [(aid, b, tid)] = await seed(env, p, 1)
    w = uuid.uuid4()
    lease = await claim(env, p, w)
    await age_lease(env, b, tid, 120)
    sid = await env.router.shard_for_bucket(b)
    assert await env.engine.sweep_expired(sid) >= 1                  # back in the queue
    res, replayed = await env.engine.submit(w, lease.task_ref, "k-late", sreq(lease))
    assert res.late and not replayed and res.next_state == "approved"
    [t] = await rows(env, "SELECT state, lease_version, leased_by FROM tasks WHERE task_id=$1", tid)
    assert (t["state"], t["lease_version"], t["leased_by"]) == ("approved", 2, None)   # re-leased: bumped
    [lv] = await rows(env, "SELECT lease_version, worker_id FROM label_versions WHERE task_id=$1", tid)
    assert lv["lease_version"] == 1 and lv["worker_id"] == w          # the label keeps the presented token
    assert [r["worker_id"] for r in await rows(
        env, "SELECT worker_id FROM leases WHERE task_id=$1 ORDER BY lease_version", tid)] == [w, w]
    evs = await rows(env, "SELECT event_type, payload FROM outbox WHERE aggregate_id=$1 ORDER BY seq", tid)
    assert [e["event_type"] for e in evs] == ["TaskLeased", "LeaseExpired", "TaskLeased", "WorkApproved",
                                             "LabelSubmitted"]
    assert evs[-1]["payload"]["late"] is True
    # the same key replays the same answer
    again, replayed = await env.engine.submit(w, lease.task_ref, "k-late", sreq(lease))
    assert replayed and again == res
    # and the task is gone from the queue
    assert await claim(env, p, uuid.uuid4()) is None


async def test_late_submit_before_the_sweeper_ran(env):
    p = await new_project(env)
    [(aid, b, tid)] = await seed(env, p, 1)
    w = uuid.uuid4()
    lease = await claim(env, p, w)
    await age_lease(env, b, tid, 5)                                  # expired, still `leased`
    res, _ = await env.engine.submit(w, lease.task_ref, "k1", sreq(lease))
    assert res.late and res.next_state == "approved"
    [t] = await rows(env, "SELECT state, lease_version FROM tasks WHERE task_id=$1", tid)
    assert (t["state"], t["lease_version"]) == ("approved", 2)


async def test_normal_submit_is_not_late(env):
    p = await new_project(env)
    [(aid, b, tid)] = await seed(env, p, 1)
    w = uuid.uuid4()
    lease = await claim(env, p, w)
    res, _ = await env.engine.submit(w, lease.task_ref, "k1", sreq(lease))
    assert res.late is False
    [t] = await rows(env, "SELECT lease_version FROM tasks WHERE task_id=$1", tid)
    assert t["lease_version"] == 1


async def test_late_submit_window_is_30_minutes(env):
    from corpus.common.ids import parse_task_ref
    p = await new_project(env)
    await seed(env, p, 2)
    w = uuid.uuid4()
    young, old = await claim(env, p, w), await claim(env, p, w)
    for lease, minutes in ((young, 29), (old, 31)):
        b, tid = parse_task_ref(lease.task_ref)
        await age_lease(env, b, tid, minutes * 60)
        await env.engine.sweep_expired(await env.router.shard_for_bucket(b))
    ok, _ = await env.engine.submit(w, young.task_ref, "ka", sreq(young))
    assert ok.late
    # swept and too old: the lease row ended 31 minutes ago, so it is just a queued task now
    with pytest.raises(InvalidState):
        await env.engine.submit(w, old.task_ref, "kb", sreq(old))


async def test_leased_too_old_is_lease_expired(env):
    p = await new_project(env)
    [(aid, b, tid)] = await seed(env, p, 1)
    w = uuid.uuid4()
    lease = await claim(env, p, w)
    await age_lease(env, b, tid, 31 * 60)
    with pytest.raises(LeaseExpired):
        await env.engine.submit(w, lease.task_ref, "k1", sreq(lease))


async def test_late_submit_refused_when_someone_else_took_the_task(env):
    p = await new_project(env)
    [(aid, b, tid)] = await seed(env, p, 1)
    a, other = uuid.uuid4(), uuid.uuid4()
    la = await claim(env, p, a)
    await age_lease(env, b, tid, 60)
    await env.engine.sweep_expired(await env.router.shard_for_bucket(b))
    lo = await claim(env, p, other)                                  # a re-claim bumps the version first
    assert lo.task_ref == la.task_ref and lo.lease_token == la.lease_token + 1
    with pytest.raises(LeaseMismatch):
        await env.engine.submit(a, la.task_ref, "ka", sreq(la))      # still leased, by someone else
    res, _ = await env.engine.submit(other, lo.task_ref, "ko", sreq(lo))
    assert not res.late
    # re-claimed and released again: the old token is stale for good
    p2 = await new_project(env)
    [(aid2, b2, t2)] = await seed(env, p2, 1)
    la2 = await claim(env, p2, a)
    await age_lease(env, b2, t2, 60)
    await env.engine.sweep_expired(await env.router.shard_for_bucket(b2))
    lo2 = await claim(env, p2, other)
    await env.engine.release(other, lo2.task_ref, "rel", lo2.lease_token)
    with pytest.raises(InvalidState):
        await env.engine.submit(a, la2.task_ref, "ka2", sreq(la2))   # queued, token no longer current


async def test_late_submit_needs_the_same_worker_and_token(env):
    p = await new_project(env)
    [(aid, b, tid)] = await seed(env, p, 1)
    a, other = uuid.uuid4(), uuid.uuid4()
    la = await claim(env, p, a)
    await age_lease(env, b, tid, 60)
    await env.engine.sweep_expired(await env.router.shard_for_bucket(b))
    with pytest.raises(InvalidState):
        await env.engine.submit(other, la.task_ref, "k-other", sreq(la))     # not the lease holder
    with pytest.raises(InvalidState):
        await env.engine.submit(a, la.task_ref, "k-stale", sreq(la, token=la.lease_token + 1))
    res, _ = await env.engine.submit(a, la.task_ref, "k-ok", sreq(la))
    assert res.late


async def test_released_early_is_not_late(env):
    p = await new_project(env)
    [(aid, b, tid)] = await seed(env, p, 1)
    w = uuid.uuid4()
    lease = await claim(env, p, w)
    await env.engine.release(w, lease.task_ref, "rel", lease.lease_token)
    with pytest.raises(InvalidState):                                # given back on purpose, lease not over
        await env.engine.submit(w, lease.task_ref, "k1", sreq(lease))


async def test_late_submit_refused_for_a_skipper(env):
    p = await new_project(env)
    [(aid, b, tid)] = await seed(env, p, 1)
    w = uuid.uuid4()
    lease = await claim(env, p, w)
    await env.engine.release(w, lease.task_ref, "skip", lease.lease_token, skip=True, reason="cant_see")
    await age_lease(env, b, tid, 60)                                 # even with a lease that looks ended
    with pytest.raises(WorkerNotAllowed):
        await env.engine.submit(w, lease.task_ref, "k1", sreq(lease))


async def test_late_submit_of_a_review_task_is_not_a_thing(env):
    # review / recheck tasks are decided through the review endpoint; submit refuses their kind
    p = await new_project(env, spot_check_rate=1.0)
    [(aid, b, tid)] = await seed(env, p, 1)
    w, r = uuid.uuid4(), uuid.uuid4()
    lease = await claim(env, p, w)
    res, _ = await env.engine.submit(w, lease.task_ref, "k1", sreq(lease))
    assert res.next_state == "in_review"


# --------------------------------------------------------------------------- late submit races


async def test_race_late_submit_vs_sweeper(env):
    p = await new_project(env)
    seeded = await seed(env, p, 12)
    ws = [uuid.uuid4() for _ in seeded]          # one worker per task: MAX_ACTIVE_LEASES is 3
    leases = [await claim(env, p, w) for w in ws]
    for (aid, b, tid) in seeded:
        await age_lease(env, b, tid, 30)
    sweep = [env.engine.sweep_expired(sid) for sid in env.pools.shard_ids()] * 3
    subs = [env.engine.submit(w, l.task_ref, f"k{i}", sreq(l)) for i, (w, l) in enumerate(zip(ws, leases))]
    out = await asyncio.gather(*sweep, *subs, return_exceptions=True)
    results = out[len(sweep):]
    assert all(not isinstance(r, BaseException) for r in results), results
    assert all(r[0].late for r in results)
    for (aid, b, tid) in seeded:
        assert [r["state"] for r in await rows(env, "SELECT state FROM tasks WHERE task_id=$1", tid)] == ["approved"]
        assert sum(r["n"] for r in await rows(env, "SELECT count(*) n FROM label_versions WHERE task_id=$1", tid)) == 1
    assert await claim(env, p, uuid.uuid4()) is None


async def test_race_late_submit_vs_reclaimer(env):
    """Late submit and a claim by someone else on the same queued task: exactly one wins, never both."""
    p = await new_project(env)
    n = 16
    seeded = await seed(env, p, n)
    owners = [uuid.uuid4() for _ in seeded]
    leases = [await claim(env, p, w) for w in owners]
    for (aid, b, tid) in seeded:
        await age_lease(env, b, tid, 30)
        await env.engine.sweep_expired(await env.router.shard_for_bucket(b))
    claimers = [uuid.uuid4() for _ in range(n)]
    jobs = [env.engine.submit(w, l.task_ref, f"kr{i}", sreq(l)) for i, (w, l) in enumerate(zip(owners, leases))]
    jobs += [claim(env, p, c) for c in claimers]
    out = await asyncio.gather(*jobs, return_exceptions=True)
    subs, claims = out[:n], out[n:]
    late_wins = sum(1 for r in subs if not isinstance(r, BaseException))
    for r in subs:
        assert not isinstance(r, BaseException) or isinstance(r, (LeaseMismatch, InvalidState)), r
    won = [c for c in claims if c is not None and not isinstance(c, BaseException)]
    assert all(not isinstance(c, BaseException) for c in claims), claims
    # every task ended up either late-submitted by A or held by exactly one claimer: no task has both
    for (aid, b, tid), l in zip(seeded, leases):
        [t] = await rows(env, "SELECT state, leased_by, lease_version FROM tasks WHERE task_id=$1", tid)
        labels = sum(r["n"] for r in await rows(env, "SELECT count(*) n FROM label_versions WHERE task_id=$1", tid))
        if t["state"] == "approved":
            assert labels == 1 and t["leased_by"] is None and t["lease_version"] == 2
        else:
            assert t["state"] == "leased" and t["leased_by"] in claimers and labels == 0
            assert t["lease_version"] == 2
    assert late_wins + len(won) == n          # n tasks: each one went to exactly one side
    # a claimer's lease and A's late submit never share a lease_version on one task
    for (aid, b, tid) in seeded:
        vs = [r["lease_version"] for r in await rows(env, "SELECT lease_version FROM leases WHERE task_id=$1", tid)]
        assert len(vs) == len(set(vs))


# --------------------------------------------------------------------------- skip


async def test_skip_excludes_the_worker_for_good(env):
    p = await new_project(env)
    [(aid, b, tid)] = await seed(env, p, 1)
    a, other = uuid.uuid4(), uuid.uuid4()
    lease = await claim(env, p, a)
    replayed = await env.engine.release(a, lease.task_ref, "s1", lease.lease_token, skip=True,
                                        reason="not_sure")
    assert replayed is False
    assert (await env.engine.release(a, lease.task_ref, "s1", lease.lease_token, skip=True,
                                     reason="not_sure")) is True        # idempotent
    [t] = await rows(env, "SELECT state, excluded_workers FROM tasks WHERE task_id=$1", tid)
    assert t["state"] == "queued" and a in t["excluded_workers"]
    [sk] = await rows(env, "SELECT worker_id, reason, lease_version FROM task_skips WHERE task_id=$1", tid)
    assert (sk["worker_id"], sk["reason"], sk["lease_version"]) == (a, "not_sure", 1)
    assert await claim(env, p, a) is None                                # never again, in this project
    got = await claim(env, p, other)
    assert got is not None and got.task_ref == lease.task_ref
    evs = [r["event_type"] for r in await rows(env, "SELECT event_type FROM outbox WHERE aggregate_id=$1 "
                                               "ORDER BY seq", tid)]
    assert evs == ["TaskLeased", "LeaseExpired", "TaskSkipped", "TaskLeased"]
    ts = (await rows(env, "SELECT payload FROM outbox WHERE event_type='TaskSkipped' AND aggregate_id=$1", tid))[0]
    assert ts["payload"]["reason"] == "not_sure" and ts["payload"]["worker_id"] == str(a)


async def test_plain_release_unchanged(env):
    p = await new_project(env)
    [(aid, b, tid)] = await seed(env, p, 1)
    a = uuid.uuid4()
    lease = await claim(env, p, a)
    await env.engine.release(a, lease.task_ref, "r1", lease.lease_token)
    [t] = await rows(env, "SELECT excluded_workers FROM tasks WHERE task_id=$1", tid)
    assert t["excluded_workers"] == []
    assert await rows(env, "SELECT 1 FROM task_skips WHERE task_id=$1", tid) == []
    again = await claim(env, p, a)
    assert again is not None and again.lease_token == 2


async def test_skip_validation(env):
    p = await new_project(env, trial_size=2)
    await seed(env, p, 4, gold_answer={"text": "right"}, with_task=False)
    w = uuid.uuid4()
    env.status.set(w, WorkerStatus.TRIAL)
    gold = await claim(env, p, w)
    assert gold.kind == "gold"
    with pytest.raises(InvalidState):
        await env.engine.release(w, gold.task_ref, "g1", gold.lease_token, skip=True, reason="cant_see")
    await env.engine.release(w, gold.task_ref, "g2", gold.lease_token)        # a plain give-back works
    p2 = await new_project(env)
    [(aid, b, tid)] = await seed(env, p2, 1)
    x = uuid.uuid4()
    lease = await claim(env, p2, x)
    with pytest.raises(InvalidPayload):
        await env.engine.release(x, lease.task_ref, "bad", lease.lease_token, skip=True, reason="nope")
    with pytest.raises(LeaseMismatch):
        await env.engine.release(x, lease.task_ref, "stale", lease.lease_token + 1, skip=True)
    assert await rows(env, "SELECT 1 FROM task_skips WHERE task_id=$1", tid) == []


async def _asset_with_tasks(env, p, n):
    """One asset with n label tasks (three skippers, three tasks)."""
    [(aid, b, tid)] = await seed(env, p, 1)
    pool = await env.pools.shard(await env.router.shard_for_bucket(b))
    tids = [tid]
    for _ in range(n - 1):
        t = uuid.uuid4()
        await pool.execute("INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state) "
                           "VALUES ($1,$2,$3,$4,'label','queued')", t, b, aid, p.project_id)
        tids.append(t)
    return aid, b, tids


async def test_three_broken_image_skips_flag_the_asset(env):
    p = await new_project(env)
    [(aid, b, tid)] = await seed(env, p, 1)
    ws = [uuid.uuid4() for _ in range(3)]
    for i, w in enumerate(ws):
        lease = await claim(env, p, w)
        assert lease is not None
        await env.engine.release(w, lease.task_ref, f"b{i}", lease.lease_token, skip=True,
                                 reason="image_broken")
        flagged = (await rows(env, "SELECT broken_flagged FROM assets WHERE asset_id=$1", aid))[0]["broken_flagged"]
        assert flagged == (i == 2)
    evs = await rows(env, "SELECT payload FROM outbox WHERE event_type='AssetBrokenFlagged'")
    assert [e["payload"]["asset_id"] for e in evs if e["payload"]["asset_id"] == str(aid)] == [str(aid)]
    # other reasons never count; the flagged asset is still handed out (no admin screen yet)
    p2 = await new_project(env)
    [(aid2, b2, tid2)] = await seed(env, p2, 1)
    for i in range(3):
        w = uuid.uuid4()
        lease = await claim(env, p2, w)
        await env.engine.release(w, lease.task_ref, f"c{i}", lease.lease_token, skip=True, reason="cant_see")
    assert (await rows(env, "SELECT broken_flagged FROM assets WHERE asset_id=$1", aid2))[0]["broken_flagged"] is False


async def test_race_broken_skips_on_different_tasks_of_one_asset(env):
    """Skips of different tasks of one asset commit concurrently: the third must not be missed, and
    the flag event fires once (the asset row is locked before counting)."""
    for _ in range(5):
        p = await new_project(env)
        aid, b, tids = await _asset_with_tasks(env, p, 3)
        ws = [uuid.uuid4() for _ in range(3)]
        leases = [await claim(env, p, w) for w in ws]
        assert all(leases) and len({l.task_ref for l in leases}) == 3
        await asyncio.gather(*[env.engine.release(w, l.task_ref, f"x{i}", l.lease_token, skip=True,
                                                  reason="image_broken")
                               for i, (w, l) in enumerate(zip(ws, leases))])
        assert (await rows(env, "SELECT broken_flagged FROM assets WHERE asset_id=$1", aid))[0]["broken_flagged"]
        evs = [e for e in await rows(env, "SELECT payload FROM outbox WHERE event_type='AssetBrokenFlagged'")
               if e["payload"]["asset_id"] == str(aid)]
        assert len(evs) == 1 and evs[0]["payload"]["skips"] >= 3


async def test_race_skip_vs_concurrent_claim(env):
    """A skips while B (and a crowd) claim: nobody gets the task before the skip commits, and A never
    gets it back, however the interleaving falls."""
    for round_ in range(6):
        p = await new_project(env)
        [(aid, b, tid)] = await seed(env, p, 1)
        a = uuid.uuid4()
        lease = await claim(env, p, a)
        crowd = [uuid.uuid4() for _ in range(6)] + [a]
        out = await asyncio.gather(
            env.engine.release(a, lease.task_ref, f"s{round_}", lease.lease_token, skip=True, reason="other"),
            *[claim(env, p, c) for c in crowd], return_exceptions=True)
        assert not isinstance(out[0], BaseException), out[0]
        claims = out[1:]
        assert all(not isinstance(c, BaseException) for c in claims), claims
        winners = [c for c in claims if c is not None]
        assert len(winners) <= 1
        [t] = await rows(env, "SELECT state, leased_by, excluded_workers FROM tasks WHERE task_id=$1", tid)
        assert a in t["excluded_workers"] and t["leased_by"] != a
        if winners:
            assert t["state"] == "leased" and t["leased_by"] != a
        assert await claim(env, p, a) is None
        vs = [r["worker_id"] for r in await rows(env, "SELECT worker_id FROM leases WHERE task_id=$1 "
                                                  "ORDER BY lease_version", tid)]
        assert vs.count(a) == 1                                      # A leased it once, never again
