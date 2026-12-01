"""Integration tests: PgReviewService / PgAdminService on a 4-shard temp cluster."""
from __future__ import annotations

import asyncio
import itertools
import uuid

import asyncpg
import pytest

from corpus.common.db import Pools
from corpus.common.errors import (
    IdempotencyConflict, InvalidState, LeaseExpired, LeaseMismatch, NotFound, WorkerNotAllowed,
)
from corpus.common.ids import task_ref
from corpus.common.testing import temp_cluster
from corpus.contracts.interfaces import (
    AdminService, Decision, DisputeKind, ResolveRequest, ReviewRequest, ReviewService, TaskState,
    WorkerStatus,
)
from corpus.core.review import PgAdminService, PgReviewService
from corpus.core.review.tests.helpers import (
    FakeRouter, FakeStatusCache, assert_payload_shape, events_for, seed_dispute, seed_review,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

_buckets = itertools.count(101)  # consecutive buckets => round-robin over all 4 shards


def nb() -> int:
    return next(_buckets) % 4096


def reviewer(env) -> uuid.UUID:
    w = uuid.uuid4()
    env.cache.set(w, WorkerStatus.REVIEWER)
    return w


def key() -> str:
    return uuid.uuid4().hex


async def task_state(pool, task_id):
    return await pool.fetchval("SELECT state FROM tasks WHERE task_id=$1", task_id)


async def ledger(pool, task_id):
    return sorted(r["entry_type"] for r in
                  await pool.fetch("SELECT entry_type FROM work_ledger WHERE task_id=$1", task_id))


async def test_protocols(env):
    assert isinstance(env.review, ReviewService)
    assert isinstance(env.admin, AdminService)


# --------------------------------------------------------------------------- review: approve / reject


async def test_approve(env):
    r, l = reviewer(env), uuid.uuid4()
    s = await seed_review(env.pools, env.router, bucket=nb(), labeler=l, reviewer=r)
    res, replayed = await env.review.decide(r, s.review_ref, key(), ReviewRequest(
        lease_token=s.lease_version, decision=Decision.APPROVE))
    assert not replayed
    assert res.reviewed_task_state == TaskState.APPROVED and res.dispute_ref is None
    assert res.task_ref == s.review_ref and res.reviewed_task_ref == s.parent_ref
    assert await task_state(s.pool, s.parent_id) == "approved"
    assert await task_state(s.pool, s.review_task_id) == "approved"
    assert await s.pool.fetchval("SELECT leased_by FROM tasks WHERE task_id=$1", s.review_task_id) is None
    assert await ledger(s.pool, s.parent_id) == ["approved"]
    rv = await s.pool.fetchrow("SELECT * FROM reviews WHERE review_task_id=$1", s.review_task_id)
    assert rv["review_id"] == res.review_id and rv["decision"] == "approve" and not rv["is_recheck"]
    assert rv["labeler_id"] == l and rv["reviewer_id"] == r
    evs = await events_for(s.pool, s.parent_id)
    types = [e["event_type"] for e in evs]
    assert types == ["ReviewRecorded", "WorkApproved"]
    for e in evs:
        assert_payload_shape(e["event_type"], e["payload"])
    wa = evs[1]["payload"]
    assert wa["worker_id"] == str(l) and wa["task_id"] == str(s.parent_id)
    # labeler identity is never revealed to the reviewer
    assert str(l) not in res.model_dump_json()


async def test_reject_opens_dispute_never_reassigned(env):
    r, l = reviewer(env), uuid.uuid4()
    s = await seed_review(env.pools, env.router, bucket=nb(), labeler=l, reviewer=r)
    n_tasks = await s.pool.fetchval("SELECT count(*) FROM tasks WHERE asset_id=$1", s.asset_id)
    res, _ = await env.review.decide(r, s.review_ref, key(), ReviewRequest(
        lease_token=s.lease_version, decision=Decision.REJECT, reason="wrong class"))
    assert res.reviewed_task_state == TaskState.DISPUTED and res.dispute_ref
    assert str(l) not in res.model_dump_json()
    assert await task_state(s.pool, s.parent_id) == "disputed"
    d = await s.pool.fetchrow("SELECT * FROM disputes WHERE task_id=$1", s.parent_id)
    assert d["kind"] == "review_rejected" and d["state"] == "open" and d["ref_id"] == res.review_id
    assert await ledger(s.pool, s.parent_id) == []
    assert await s.pool.fetchval("SELECT count(*) FROM export_exclusions WHERE label_id=$1", s.label_id) == 0
    # never reassigned: no new task for the asset, the parent waits for the admin
    assert await s.pool.fetchval("SELECT count(*) FROM tasks WHERE asset_id=$1", s.asset_id) == n_tasks
    evs = await events_for(s.pool, s.parent_id)
    assert [e["event_type"] for e in evs] == ["ReviewRecorded", "DisputeOpened"]
    for e in evs:
        assert_payload_shape(e["event_type"], e["payload"])
    assert evs[1]["payload"]["dispute_ref"] == res.dispute_ref


# --------------------------------------------------------------------------- rechecks


async def test_recheck_approve_no_new_ledger(env):
    r, l = reviewer(env), uuid.uuid4()
    s = await seed_review(env.pools, env.router, bucket=nb(), labeler=l, reviewer=r, kind="recheck")
    res, _ = await env.review.decide(r, s.review_ref, key(), ReviewRequest(
        lease_token=s.lease_version, decision=Decision.APPROVE))
    assert res.reviewed_task_state == TaskState.APPROVED
    assert await task_state(s.pool, s.parent_id) == "approved"
    assert await ledger(s.pool, s.parent_id) == ["approved"]  # the pre-existing one only
    assert await s.pool.fetchval("SELECT is_recheck FROM reviews WHERE review_id=$1", res.review_id)
    evs = await events_for(s.pool, s.parent_id)
    assert [e["event_type"] for e in evs] == ["ReviewRecorded"]
    assert evs[0]["payload"]["is_recheck"] is True


async def test_recheck_reject_reverses_and_excludes(env):
    r, l = reviewer(env), uuid.uuid4()
    s = await seed_review(env.pools, env.router, bucket=nb(), labeler=l, reviewer=r, kind="recheck")
    res, _ = await env.review.decide(r, s.review_ref, key(), ReviewRequest(
        lease_token=s.lease_version, decision=Decision.REJECT))
    assert res.reviewed_task_state == TaskState.DISPUTED
    assert await task_state(s.pool, s.parent_id) == "disputed"
    assert await ledger(s.pool, s.parent_id) == ["approved", "reversal"]
    assert await s.pool.fetchval(
        "SELECT reason FROM export_exclusions WHERE label_id=$1", s.label_id) == "recheck_failed"
    d = await s.pool.fetchrow("SELECT * FROM disputes WHERE task_id=$1 AND state='open'", s.parent_id)
    assert d["kind"] == "recheck_failed" and d["ref_id"] == res.review_id
    evs = await events_for(s.pool, s.parent_id)
    assert sorted(e["event_type"] for e in evs) == ["DisputeOpened", "ReviewRecorded", "WorkReversed"]
    for e in evs:
        assert_payload_shape(e["event_type"], e["payload"])

    # ... then the admin confirms the rejection: no second reversal, exclusion kept as is.
    admin = uuid.uuid4()
    rr, _ = await env.admin.resolve(admin, res.dispute_ref, key(), ResolveRequest(resolution=Decision.REJECT))
    assert rr.task_state == TaskState.REJECTED
    assert await task_state(s.pool, s.parent_id) == "rejected"
    assert await ledger(s.pool, s.parent_id) == ["approved", "reversal"]
    assert await s.pool.fetchval("SELECT count(*) FROM export_exclusions WHERE label_id=$1", s.label_id) == 1
    dr = (await events_for(s.pool, d["dispute_id"]))[-1]
    assert dr["event_type"] == "DisputeResolved"
    assert_payload_shape("DisputeResolved", dr["payload"])
    assert dr["payload"]["labeler_id"] == str(l) and dr["payload"]["kind"] == "recheck_failed"


async def test_recheck_reject_then_admin_approve(env):
    r, l = reviewer(env), uuid.uuid4()
    s = await seed_review(env.pools, env.router, bucket=nb(), labeler=l, reviewer=r, kind="recheck")
    res, _ = await env.review.decide(r, s.review_ref, key(), ReviewRequest(
        lease_token=s.lease_version, decision=Decision.REJECT))
    rr, _ = await env.admin.resolve(uuid.uuid4(), res.dispute_ref, key(),
                                    ResolveRequest(resolution=Decision.APPROVE))
    assert rr.task_state == TaskState.APPROVED
    # v0 keeps the reversal; the approved row is never duplicated
    assert await ledger(s.pool, s.parent_id) == ["approved", "reversal"]


# --------------------------------------------------------------------------- permission checks


async def test_reviewer_equals_labeler_blocked_app_and_db(env):
    l = reviewer(env)  # a reviewer-status worker leased a review of their OWN label
    s = await seed_review(env.pools, env.router, bucket=nb(), labeler=l, reviewer=l, excluded=[])
    with pytest.raises(WorkerNotAllowed):
        await env.review.decide(l, s.review_ref, key(), ReviewRequest(
            lease_token=s.lease_version, decision=Decision.APPROVE))
    assert await s.pool.fetchval("SELECT count(*) FROM reviews WHERE review_task_id=$1", s.review_task_id) == 0
    assert await task_state(s.pool, s.parent_id) == "in_review"
    # the DB CHECK backs it up
    with pytest.raises(asyncpg.CheckViolationError):
        await s.pool.execute(
            "INSERT INTO reviews (review_id, review_task_id, reviewed_task_id, label_id, bucket, reviewer_id, "
            "labeler_id, decision, idempotency_key) VALUES ($1,$2,$3,$4,$5,$6,$6,'approve','k')",
            uuid.uuid4(), s.review_task_id, s.parent_id, s.label_id, s.bucket, l)


async def test_excluded_worker_blocked(env):
    l = reviewer(env)
    s = await seed_review(env.pools, env.router, bucket=nb(), labeler=l, reviewer=l)  # excluded = {l}
    with pytest.raises(WorkerNotAllowed) as ei:
        await env.review.decide(l, s.review_ref, key(), ReviewRequest(
            lease_token=s.lease_version, decision=Decision.APPROVE))
    assert str(l) not in str(ei.value)


@pytest.mark.parametrize("status", [WorkerStatus.STANDARD, WorkerStatus.FLAGGED, WorkerStatus.PROBATION,
                                    WorkerStatus.TRIAL, WorkerStatus.CUT_OFF])
async def test_non_reviewer_status_blocked(env, status):
    r, l = uuid.uuid4(), uuid.uuid4()
    env.cache.set(r, status)
    s = await seed_review(env.pools, env.router, bucket=nb(), labeler=l, reviewer=r)
    with pytest.raises(WorkerNotAllowed):
        await env.review.decide(r, s.review_ref, key(), ReviewRequest(
            lease_token=s.lease_version, decision=Decision.APPROVE))
    assert await task_state(s.pool, s.review_task_id) == "leased"


async def test_lease_checks(env):
    r, other, l = reviewer(env), reviewer(env), uuid.uuid4()
    s = await seed_review(env.pools, env.router, bucket=nb(), labeler=l, reviewer=r)
    approve = lambda tok: ReviewRequest(lease_token=tok, decision=Decision.APPROVE)  # noqa: E731
    with pytest.raises(LeaseMismatch):
        await env.review.decide(r, s.review_ref, key(), approve(s.lease_version - 1))
    with pytest.raises(LeaseMismatch):
        await env.review.decide(other, s.review_ref, key(), approve(s.lease_version))
    expired = await seed_review(env.pools, env.router, bucket=nb(), labeler=l, reviewer=r, lease_offset_s=-5)
    with pytest.raises(LeaseExpired):
        await env.review.decide(r, expired.review_ref, key(), approve(expired.lease_version))
    queued = await seed_review(env.pools, env.router, bucket=nb(), labeler=l, reviewer=r, review_state="queued")
    with pytest.raises(InvalidState):
        await env.review.decide(r, queued.review_ref, key(), approve(queued.lease_version))
    # a label task's ref is not a review task
    with pytest.raises(InvalidState):
        await env.review.decide(r, s.parent_ref, key(), approve(1))
    with pytest.raises(NotFound):
        await env.review.decide(r, task_ref(s.bucket, uuid.uuid4()), key(), approve(1))
    with pytest.raises(NotFound):
        await env.review.decide(r, "garbage", key(), approve(1))
    # nothing was written by any of the failures
    assert await s.pool.fetchval("SELECT count(*) FROM reviews WHERE reviewed_task_id=$1", s.parent_id) == 0


async def test_parent_not_in_review_is_invalid_state(env):
    r, l = reviewer(env), uuid.uuid4()
    s = await seed_review(env.pools, env.router, bucket=nb(), labeler=l, reviewer=r)
    await s.pool.execute("UPDATE tasks SET state='cancelled' WHERE task_id=$1", s.parent_id)
    with pytest.raises(InvalidState):
        await env.review.decide(r, s.review_ref, key(), ReviewRequest(
            lease_token=s.lease_version, decision=Decision.APPROVE))


# --------------------------------------------------------------------------- idempotency / races


async def test_idempotent_replay_and_conflict(env):
    r, l = reviewer(env), uuid.uuid4()
    s = await seed_review(env.pools, env.router, bucket=nb(), labeler=l, reviewer=r)
    k = key()
    req = ReviewRequest(lease_token=s.lease_version, decision=Decision.REJECT, reason="x")
    first, rp1 = await env.review.decide(r, s.review_ref, k, req)
    # replay still works after the reviewer lost reviewer status
    env.cache.set(r, WorkerStatus.STANDARD)
    again, rp2 = await env.review.decide(r, s.review_ref, k, req)
    assert (rp1, rp2) == (False, True) and again == first
    with pytest.raises(IdempotencyConflict):
        await env.review.decide(r, s.review_ref, k, ReviewRequest(
            lease_token=s.lease_version, decision=Decision.APPROVE))
    assert await s.pool.fetchval("SELECT count(*) FROM reviews WHERE review_task_id=$1", s.review_task_id) == 1
    assert await s.pool.fetchval("SELECT count(*) FROM disputes WHERE task_id=$1", s.parent_id) == 1


async def test_concurrent_double_decide_different_keys(env):
    r, l = reviewer(env), uuid.uuid4()
    for _ in range(5):
        s = await seed_review(env.pools, env.router, bucket=nb(), labeler=l, reviewer=r)
        reqs = [ReviewRequest(lease_token=s.lease_version, decision=d)
                for d in (Decision.APPROVE, Decision.REJECT, Decision.APPROVE, Decision.REJECT)]
        out = await asyncio.gather(*(env.review.decide(r, s.review_ref, key(), q) for q in reqs),
                                   return_exceptions=True)
        ok = [o for o in out if not isinstance(o, Exception)]
        errs = [o for o in out if isinstance(o, Exception)]
        assert len(ok) == 1 and all(isinstance(e, InvalidState) for e in errs), out
        assert await s.pool.fetchval(
            "SELECT count(*) FROM reviews WHERE review_task_id=$1", s.review_task_id) == 1
        assert len(await ledger(s.pool, s.parent_id)) <= 1


async def test_concurrent_same_key_replays(env):
    r, l = reviewer(env), uuid.uuid4()
    for _ in range(5):
        s = await seed_review(env.pools, env.router, bucket=nb(), labeler=l, reviewer=r)
        k = key()
        req = ReviewRequest(lease_token=s.lease_version, decision=Decision.APPROVE)
        out = await asyncio.gather(*(env.review.decide(r, s.review_ref, k, req) for _ in range(4)))
        assert len({o[0].model_dump_json() for o in out}) == 1
        assert sorted(o[1] for o in out) == [False, True, True, True]
        assert await s.pool.fetchval(
            "SELECT count(*) FROM reviews WHERE review_task_id=$1", s.review_task_id) == 1
        assert await ledger(s.pool, s.parent_id) == ["approved"]


# --------------------------------------------------------------------------- admin


async def test_admin_approve(env):
    l = uuid.uuid4()
    s = await seed_dispute(env.pools, env.router, bucket=nb(), labeler=l)
    admin = uuid.uuid4()
    res, rp = await env.admin.resolve(admin, s.dispute_ref, key(),
                                      ResolveRequest(resolution=Decision.APPROVE, note="fine"))
    assert not rp and res.task_state == TaskState.APPROVED and res.task_ref == s.task_ref
    assert await task_state(s.pool, s.task_id) == "approved"
    assert await ledger(s.pool, s.task_id) == ["approved"]
    d = await s.pool.fetchrow("SELECT * FROM disputes WHERE dispute_id=$1", s.dispute_id)
    assert (d["state"], d["resolution"], d["resolved_by"], d["resolution_note"]) == ("resolved", "approve", admin, "fine")
    assert d["resolved_at"] is not None
    evs = await events_for(s.pool, s.task_id)
    assert sorted(e["event_type"] for e in evs) == ["DisputeResolved", "WorkApproved"]
    for e in evs:
        assert_payload_shape(e["event_type"], e["payload"])


async def test_admin_reject(env):
    l = uuid.uuid4()
    s = await seed_dispute(env.pools, env.router, bucket=nb(), labeler=l, dispute_kind="review_rejected")
    res, _ = await env.admin.resolve(uuid.uuid4(), s.dispute_ref, key(),
                                     ResolveRequest(resolution=Decision.REJECT))
    assert res.task_state == TaskState.REJECTED
    assert await task_state(s.pool, s.task_id) == "rejected"
    assert await ledger(s.pool, s.task_id) == []  # never paid -> nothing to reverse
    assert await s.pool.fetchval(
        "SELECT reason FROM export_exclusions WHERE label_id=$1", s.label_id) == "admin_rejected"
    evs = await events_for(s.pool, s.dispute_id)
    assert [e["event_type"] for e in evs] == ["DisputeResolved"]
    p = evs[0]["payload"]
    assert p["resolution"] == "reject" and p["labeler_id"] == str(l) and p["label_id"] == str(s.label_id)


async def test_admin_reject_paid_work_reverses_once(env):
    l = uuid.uuid4()
    s = await seed_dispute(env.pools, env.router, bucket=nb(), labeler=l, paid=True)
    await env.admin.resolve(uuid.uuid4(), s.dispute_ref, key(), ResolveRequest(resolution=Decision.REJECT))
    assert await ledger(s.pool, s.task_id) == ["approved", "reversal"]


async def test_admin_resolve_twice_and_replay(env):
    l = uuid.uuid4()
    s = await seed_dispute(env.pools, env.router, bucket=nb(), labeler=l)
    admin, k = uuid.uuid4(), key()
    req = ResolveRequest(resolution=Decision.APPROVE)
    first, _ = await env.admin.resolve(admin, s.dispute_ref, k, req)
    again, rp = await env.admin.resolve(admin, s.dispute_ref, k, req)
    assert rp and again == first
    with pytest.raises(IdempotencyConflict):
        await env.admin.resolve(admin, s.dispute_ref, k, ResolveRequest(resolution=Decision.REJECT))
    with pytest.raises(InvalidState):
        await env.admin.resolve(admin, s.dispute_ref, key(), req)
    with pytest.raises(InvalidState):
        await env.admin.resolve(uuid.uuid4(), s.dispute_ref, key(), ResolveRequest(resolution=Decision.REJECT))
    assert await ledger(s.pool, s.task_id) == ["approved"]
    with pytest.raises(NotFound):
        await env.admin.resolve(admin, "dzzz" + uuid.uuid4().hex, key(), req)


async def test_admin_concurrent_resolve(env):
    l = uuid.uuid4()
    s = await seed_dispute(env.pools, env.router, bucket=nb(), labeler=l)
    out = await asyncio.gather(*(env.admin.resolve(uuid.uuid4(), s.dispute_ref, key(),
                                                   ResolveRequest(resolution=d))
                                 for d in (Decision.APPROVE, Decision.REJECT) * 3), return_exceptions=True)
    ok = [o for o in out if not isinstance(o, Exception)]
    assert len(ok) == 1 and all(isinstance(o, InvalidState) for o in out if isinstance(o, Exception))
    assert len(await ledger(s.pool, s.task_id)) <= 1


async def test_admin_gold_dispute_never_ledgered(env):
    l = uuid.uuid4()
    s = await seed_dispute(env.pools, env.router, bucket=nb(), labeler=l, task_kind="gold",
                           dispute_kind="gold_failed")
    res, _ = await env.admin.resolve(uuid.uuid4(), s.dispute_ref, key(), ResolveRequest(resolution=Decision.APPROVE))
    assert res.task_state == TaskState.APPROVED
    assert await ledger(s.pool, s.task_id) == []


async def test_admin_task_not_disputed(env):
    s = await seed_dispute(env.pools, env.router, bucket=nb(), labeler=uuid.uuid4())
    await s.pool.execute("UPDATE tasks SET state='approved' WHERE task_id=$1", s.task_id)
    with pytest.raises(InvalidState):
        await env.admin.resolve(uuid.uuid4(), s.dispute_ref, key(), ResolveRequest(resolution=Decision.APPROVE))


async def test_review_reject_then_admin_approve_pays_once(env):
    r, l = reviewer(env), uuid.uuid4()
    s = await seed_review(env.pools, env.router, bucket=nb(), labeler=l, reviewer=r)
    res, _ = await env.review.decide(r, s.review_ref, key(), ReviewRequest(
        lease_token=s.lease_version, decision=Decision.REJECT))
    rr, _ = await env.admin.resolve(uuid.uuid4(), res.dispute_ref, key(), ResolveRequest(resolution=Decision.APPROVE))
    assert rr.task_state == TaskState.APPROVED and rr.task_ref == s.parent_ref
    assert await ledger(s.pool, s.parent_id) == ["approved"]


# --------------------------------------------------------------------------- whole-module checks


async def test_all_emitted_events_match_contract(env):
    n = 0
    for sid in env.pools.shard_ids():
        pool = await env.pools.shard(sid)
        for e in await pool.fetch("SELECT event_type, payload FROM outbox"):
            assert_payload_shape(e["event_type"], e["payload"])
            n += 1
    assert n > 20
    assert env.router.calls > 0


# --------------------------------------------------------------------------- list_open_disputes


async def test_list_open_disputes_across_shards():
    async with temp_cluster(n_shards=4) as c:
        pools = await Pools(c.identity_dsn, cfg=c.settings()).start()
        try:
            router = FakeRouter(pools)
            admin = PgAdminService(pools, router, None, c.settings())
            assert await admin.list_open_disputes() == []
            seeds = []
            for i, b in enumerate([7, 8, 9, 10, 11, 12, 13, 14]):  # 2 per shard
                kind = "review_rejected" if i % 2 else "consensus_disagreement"
                seeds.append(await seed_dispute(pools, router, bucket=b, labeler=uuid.uuid4(),
                                                dispute_kind=kind))
            assert len({await router.shard_for_bucket(s.bucket) for s in seeds}) == 4
            out = await admin.list_open_disputes()
            assert [d.dispute_ref for d in out] == [s.dispute_ref for s in seeds]  # created_at order
            assert all(d.state == "open" for d in out)
            assert out[0].labeler_id == seeds[0].labeler and out[0].task_ref == seeds[0].task_ref
            assert [d.dispute_ref for d in await admin.list_open_disputes(limit=3)] == \
                [s.dispute_ref for s in seeds[:3]]
            rej = await admin.list_open_disputes(kind=DisputeKind.REVIEW_REJECTED)
            assert [d.dispute_ref for d in rej] == [s.dispute_ref for s in seeds[1::2]]
            # resolved disputes disappear
            await admin.resolve(uuid.uuid4(), seeds[0].dispute_ref, key(),
                                ResolveRequest(resolution=Decision.APPROVE))
            assert [d.dispute_ref for d in await admin.list_open_disputes()] == \
                [s.dispute_ref for s in seeds[1:]]
            # a bucket that is not active on a shard (e.g. mid-migration copy) is not listed
            p = seeds[1].pool
            await p.execute("UPDATE owned_buckets SET state='incoming' WHERE bucket=$1", seeds[1].bucket)
            assert seeds[1].dispute_ref not in [d.dispute_ref for d in await admin.list_open_disputes()]
            await p.execute("UPDATE owned_buckets SET state='active' WHERE bucket=$1", seeds[1].bucket)
        finally:
            await pools.close()


async def test_wrong_shard_is_retried_after_route_change():
    """Bucket moved (map points elsewhere) -> stale router hits WrongShard, refreshes, retries."""
    async with temp_cluster(n_shards=2) as c:
        pools = await Pools(c.identity_dsn, cfg=c.settings()).start()
        try:
            router = FakeRouter(pools)
            cache = FakeStatusCache()
            svc = PgReviewService(pools, router, cache, c.settings())
            r, l = uuid.uuid4(), uuid.uuid4()
            cache.set(r, WorkerStatus.REVIEWER)
            s = await seed_review(pools, router, bucket=3, labeler=l, reviewer=r)
            # Simulate a stale cache entry pointing at the wrong shard.
            right = router._map[3]
            router._map[3] = next(x for x in pools.shard_ids() if x != right)
            res, _ = await svc.decide(r, s.review_ref, key(), ReviewRequest(
                lease_token=s.lease_version, decision=Decision.APPROVE))
            assert res.reviewed_task_state == TaskState.APPROVED
            assert router._map[3] == right
        finally:
            await pools.close()


# --------------------------------------------------------------------------- FINDING-201 / 205


async def test_decide_rereads_stale_status_before_commit(env):
    """FINDING-201: a reviewer demoted between the attempt's status read and its commit (read older
    than status_max_age_s) is re-read; the decision is rejected and nothing is written."""
    r, l = reviewer(env), uuid.uuid4()
    s = await seed_review(env.pools, env.router, bucket=nb(), labeler=l, reviewer=r)
    orig_get = env.cache.get
    reads = []

    async def get_then_demote(wid):
        res = await orig_get(wid)
        if wid == r:
            reads.append(res.status)
            env.cache.set(r, WorkerStatus.STANDARD)
        return res

    env.cache.get = get_then_demote
    env.review.status_max_age_s = -1.0
    try:
        with pytest.raises(WorkerNotAllowed):
            await env.review.decide(r, s.review_ref, key(), ReviewRequest(
                lease_token=s.lease_version, decision=Decision.APPROVE))
    finally:
        env.cache.get = orig_get
        env.review.status_max_age_s = 5
    assert reads[0] == WorkerStatus.REVIEWER and reads[-1] == WorkerStatus.STANDARD
    assert await s.pool.fetchval("SELECT count(*) FROM reviews WHERE review_task_id=$1",
                                 s.review_task_id) == 0
    assert await task_state(s.pool, s.parent_id) == "in_review"


async def test_decide_and_resolve_reject_unstorable_inputs(env):
    """FINDING-205: oversize lease_token / NUL in reason or note → contract errors, not 500."""
    from corpus.common.errors import InvalidPayload
    r, l = reviewer(env), uuid.uuid4()
    s = await seed_review(env.pools, env.router, bucket=nb(), labeler=l, reviewer=r)
    with pytest.raises(InvalidPayload):   # not encodable (> 64 bits), as the engine's submit
        await env.review.decide(r, s.review_ref, key(), ReviewRequest(
            lease_token=2**70, decision=Decision.APPROVE))
    with pytest.raises(LeaseMismatch):    # 64-bit but outside bigint, as the engine's submit
        await env.review.decide(r, s.review_ref, key(), ReviewRequest(
            lease_token=2**63, decision=Decision.APPROVE))
    with pytest.raises(InvalidPayload):
        await env.review.decide(r, s.review_ref, key(), ReviewRequest(
            lease_token=s.lease_version, decision=Decision.REJECT, reason="bad\x00"))
    d = await seed_dispute(env.pools, env.router, bucket=nb(), labeler=uuid.uuid4())
    with pytest.raises(InvalidPayload):
        await env.admin.resolve(uuid.uuid4(), d.dispute_ref, key(), ResolveRequest(
            resolution=Decision.REJECT, note="n\x00"))
    # the valid requests still go through afterwards
    res, _ = await env.review.decide(r, s.review_ref, key(), ReviewRequest(
        lease_token=s.lease_version, decision=Decision.APPROVE))
    assert res.reviewed_task_state == TaskState.APPROVED
    res, _ = await env.admin.resolve(uuid.uuid4(), d.dispute_ref, key(), ResolveRequest(
        resolution=Decision.REJECT, note="fine"))
    assert res.task_state == TaskState.REJECTED
