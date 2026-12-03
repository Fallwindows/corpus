"""Integration tests for PgTaskEngine against temp_cluster(n_shards=4)."""
from __future__ import annotations

import asyncio
import uuid

import pytest
import pytest_asyncio

from corpus.common.errors import (IdempotencyConflict, InvalidPayload, InvalidState, LeaseExpired,
                                  LeaseMismatch, TooManyLeases, WorkerNotAllowed)
from corpus.common.ids import parse_task_ref
from corpus.contracts.interfaces import ClaimRequest, Role, SubmitRequest, WorkerStatus
from corpus.core.tasks.tests.helpers import Env, age_lease, fetch_all, make_env, new_project, seed

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def env():
    async with make_env(4) as e:
        yield e


def sreq(lease, text="hello"):
    return SubmitRequest(lease_token=lease.lease_token, schema_id="freeform", schema_version=1,
                         payload={"text": text})


async def drain(env: Env, project, worker, text="x", role=Role.LABELER):
    """Claim+submit until no task is offered; returns list of (lease, result)."""
    done = []
    while True:
        lease = await env.engine.claim(worker, ClaimRequest(project_id=project.project_id, role=role))
        if lease is None:
            return done
        res, _ = await env.engine.submit(worker, lease.task_ref, str(uuid.uuid4()), sreq(lease, text))
        done.append((lease, res))


async def test_happy_path(env):
    p = await new_project(env)
    [(aid, b, tid)] = await seed(env, p, 1)
    w = uuid.uuid4()
    lease = await env.engine.claim(w, ClaimRequest(project_id=p.project_id))
    assert lease is not None and lease.kind == "label" and lease.lease_token == 1
    assert parse_task_ref(lease.task_ref) == (b, tid)
    assert lease.asset.asset_id == aid
    assert lease.asset.media_url.startswith("orig/") and lease.asset.thumb_url.startswith("thumbs/")
    assert lease.schema_id == "freeform" and lease.label_under_review is None
    res, replayed = await env.engine.submit(w, lease.task_ref, "k1", sreq(lease))
    assert not replayed and res.next_state == "approved" and res.task_ref == lease.task_ref
    pool = await env.pools.shard(await env.router.shard_for_bucket(b))
    assert await pool.fetchval("SELECT state FROM tasks WHERE task_id=$1", tid) == "approved"
    assert await pool.fetchval("SELECT count(*) FROM work_ledger WHERE task_id=$1", tid) == 1
    evs = [r["event_type"] for r in await pool.fetch(
        "SELECT event_type FROM outbox WHERE aggregate_id=$1 ORDER BY seq", tid)]
    assert evs == ["TaskLeased", "WorkApproved", "LabelSubmitted"]
    assert await env.engine.claim(w, ClaimRequest(project_id=p.project_id)) is None


async def test_invalid_payload_and_schema_mismatch(env):
    p = await new_project(env)
    await seed(env, p, 1)
    w = uuid.uuid4()
    lease = await env.engine.claim(w, ClaimRequest(project_id=p.project_id))
    with pytest.raises(InvalidPayload):
        await env.engine.submit(w, lease.task_ref, "a", SubmitRequest(
            lease_token=lease.lease_token, schema_id="freeform", schema_version=1, payload={"t": 1}))
    with pytest.raises(InvalidPayload):
        await env.engine.submit(w, lease.task_ref, "b", SubmitRequest(
            lease_token=lease.lease_token, schema_id="bbox", schema_version=1, payload={"boxes": []}))
    res, _ = await env.engine.submit(w, lease.task_ref, "c", sreq(lease))
    assert res.next_state == "approved"


async def test_lease_expiry_sweep_reclaim(env):
    p = await new_project(env, lease_seconds=1)
    [(_, b, tid)] = await seed(env, p, 1)
    a, bw = uuid.uuid4(), uuid.uuid4()
    la = await env.engine.claim(a, ClaimRequest(project_id=p.project_id))
    await asyncio.sleep(1.3)
    await age_lease(env, b, tid, 31 * 60)     # older than the 30 min late-submit window (#72)
    with pytest.raises(LeaseExpired):
        await env.engine.submit(a, la.task_ref, "ka", sreq(la))
    sid = await env.router.shard_for_bucket(b)
    assert await env.engine.sweep_expired(sid) >= 1
    lb = await env.engine.claim(bw, ClaimRequest(project_id=p.project_id))
    assert lb.task_ref == la.task_ref and lb.lease_token == la.lease_token + 1
    with pytest.raises((LeaseMismatch, LeaseExpired)) as ei:
        await env.engine.submit(a, la.task_ref, "ka2", sreq(la))
    assert isinstance(ei.value, LeaseMismatch)
    res, _ = await env.engine.submit(bw, lb.task_ref, "kb", sreq(lb))
    assert res.next_state == "approved"
    pool = await env.pools.shard(sid)
    assert await pool.fetchval("SELECT count(*) FROM leases WHERE task_id=$1", tid) == 2
    assert await pool.fetchval(
        "SELECT count(*) FROM outbox WHERE aggregate_id=$1 AND event_type='LeaseExpired'", tid) == 1


async def test_idempotent_replay_and_conflict(env):
    p = await new_project(env)
    await seed(env, p, 1)
    w = uuid.uuid4()
    lease = await env.engine.claim(w, ClaimRequest(project_id=p.project_id))
    r1, rep1 = await env.engine.submit(w, lease.task_ref, "same", sreq(lease, "a"))
    r2, rep2 = await env.engine.submit(w, lease.task_ref, "same", sreq(lease, "a"))
    assert (rep1, rep2) == (False, True)
    assert r1.model_dump() == r2.model_dump()
    with pytest.raises(IdempotencyConflict):
        await env.engine.submit(w, lease.task_ref, "same", sreq(lease, "DIFFERENT"))
    # a new key on an already-submitted task is a state error, not a second label
    with pytest.raises(InvalidState):
        await env.engine.submit(w, lease.task_ref, "other", sreq(lease, "a"))


async def test_concurrent_same_key_one_label(env):
    p = await new_project(env)
    [(_, b, tid)] = await seed(env, p, 1)
    w = uuid.uuid4()
    lease = await env.engine.claim(w, ClaimRequest(project_id=p.project_id))
    outs = await asyncio.gather(*[env.engine.submit(w, lease.task_ref, "race", sreq(lease))
                                  for _ in range(8)])
    bodies = {o[0].model_dump_json() for o in outs}
    assert len(bodies) == 1
    assert sum(1 for o in outs if not o[1]) == 1
    pool = await env.pools.shard(await env.router.shard_for_bucket(b))
    assert await pool.fetchval("SELECT count(*) FROM label_versions WHERE task_id=$1", tid) == 1


async def test_50_claimers_20_tasks_no_double_lease(env):
    p = await new_project(env)
    seeded = await seed(env, p, 20)
    workers = [uuid.uuid4() for _ in range(50)]
    leases = []
    for _ in range(5):  # LIMIT 8 + SKIP LOCKED may give spurious None; retry rounds
        got = await asyncio.gather(*[env.engine.claim(w, ClaimRequest(project_id=p.project_id))
                                     for w in workers])
        leases += [x for x in got if x is not None]
        if len(leases) >= 20:
            break
    refs = [l.task_ref for l in leases]
    assert len(refs) == len(set(refs)) == 20
    assert {parse_task_ref(r)[1] for r in refs} == {t for _, _, t in seeded}
    rows = await fetch_all(env, "SELECT task_id, count(*) n FROM leases WHERE task_id = ANY($1) "
                           "GROUP BY task_id", [t for _, _, t in seeded])
    assert all(r["n"] == 1 for r in rows) and len(rows) == 20


async def test_double_label_rate_2000(env):
    p = await new_project(env, double_label_rate=0.10)
    n = 2000
    seeded = await seed(env, p, n)
    workers = [uuid.uuid4() for _ in range(25)]
    results = await asyncio.gather(*[drain(env, p, w, "same") for w in workers])
    flat = [x for r in results for x in r]
    labels = [x for x in flat if x[0].kind == "label"]
    doubles = [x for x in flat if x[0].kind == "double_label"]
    assert len(labels) == n
    ids = [t for _, _, t in seeded]
    n_double = len(await fetch_all(
        env, "SELECT 1 FROM tasks WHERE kind='double_label' AND parent_task_id = ANY($1)", ids))
    sigma = (0.1 * 0.9 / n) ** 0.5
    assert abs(n_double / n - 0.10) <= 3 * sigma, n_double
    assert len(doubles) == n_double
    # never offered to the original labeler
    bad = await fetch_all(env, """
        SELECT 1 FROM tasks d JOIN label_versions lv ON lv.task_id = d.parent_task_id
        JOIN leases l ON l.task_id = d.task_id
        WHERE d.kind='double_label' AND d.project_id=$1 AND l.worker_id = lv.worker_id""",
        p.project_id)
    assert bad == []
    # all agreed (same text): every pair approved, ledger has one row per approved task
    pairs = await fetch_all(env, "SELECT agreed FROM consensus_pairs WHERE first_task_id = ANY($1)", ids)
    assert len(pairs) == n_double and all(r["agreed"] for r in pairs)
    ledger = await fetch_all(env, "SELECT count(*) c FROM work_ledger w JOIN tasks t USING (task_id) "
                             "WHERE t.project_id=$1", p.project_id)
    assert sum(r["c"] for r in ledger) == n + n_double


async def test_double_label_excludes_labeler_and_disagreement_disputes(env):
    p = await new_project(env, double_label_rate=1.0)
    [(_, b, tid)] = await seed(env, p, 1)
    a, bw = uuid.uuid4(), uuid.uuid4()
    la = await env.engine.claim(a, ClaimRequest(project_id=p.project_id))
    ra, _ = await env.engine.submit(a, la.task_ref, "a1", sreq(la, "cat"))
    assert ra.next_state == "in_consensus"
    assert await env.engine.claim(a, ClaimRequest(project_id=p.project_id)) is None
    lb = await env.engine.claim(bw, ClaimRequest(project_id=p.project_id))
    assert lb.kind == "double_label" and lb.label_under_review is None
    rb, _ = await env.engine.submit(bw, lb.task_ref, "b1", sreq(lb, "dog"))
    assert rb.next_state == "disputed"
    pool = await env.pools.shard(await env.router.shard_for_bucket(b))
    pair = await pool.fetchrow("SELECT * FROM consensus_pairs WHERE first_task_id=$1", tid)
    assert pair["agreed"] is False and pair["comparer"] == "freeform_exact@1"
    ds = await pool.fetch("SELECT * FROM disputes WHERE ref_id=$1", pair["pair_id"])
    assert len(ds) == 2 and all(d["state"] == "open" and d["kind"] == "consensus_disagreement"
                                for d in ds)
    assert {d["task_id"] for d in ds} == {pair["first_task_id"], pair["second_task_id"]}
    states = {r["state"] for r in await pool.fetch(
        "SELECT state FROM tasks WHERE task_id = ANY($1)", list({d["task_id"] for d in ds}))}
    assert states == {"disputed"}
    assert await pool.fetchval("SELECT count(*) FROM work_ledger WHERE task_id = ANY($1)",
                               [pair["first_task_id"], pair["second_task_id"]]) == 0
    n_ev = await pool.fetchval("SELECT count(*) FROM outbox WHERE event_type='DisputeOpened' "
                               "AND payload->>'ref_id' = $1", str(pair["pair_id"]))
    assert n_ev == 2


async def test_probation_label_goes_to_review_and_reviewer_claims(env):
    p = await new_project(env)
    [(_, b, tid)] = await seed(env, p, 1)
    lab, rev, other = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    env.status.set(lab, WorkerStatus.PROBATION)
    env.status.set(rev, WorkerStatus.REVIEWER)
    l1 = await env.engine.claim(lab, ClaimRequest(project_id=p.project_id))
    r1, _ = await env.engine.submit(lab, l1.task_ref, "p1", sreq(l1, "label-text"))
    assert r1.next_state == "in_review"
    with pytest.raises(WorkerNotAllowed):
        await env.engine.claim(other, ClaimRequest(project_id=p.project_id, role=Role.REVIEWER))
    lr = await env.engine.claim(rev, ClaimRequest(project_id=p.project_id, role=Role.REVIEWER))
    assert lr.kind == "review" and lr.label_under_review == {"text": "label-text"}
    with pytest.raises(InvalidState):  # review tasks are decided via ReviewService
        await env.engine.submit(rev, lr.task_ref, "r1", sreq(lr))


async def test_cut_off_and_trial_failed_cannot_claim_or_submit(env):
    p = await new_project(env)
    await seed(env, p, 1)
    w = uuid.uuid4()
    lease = await env.engine.claim(w, ClaimRequest(project_id=p.project_id))
    env.status.set(w, WorkerStatus.CUT_OFF)
    with pytest.raises(WorkerNotAllowed):
        await env.engine.claim(w, ClaimRequest(project_id=p.project_id))
    with pytest.raises(WorkerNotAllowed):
        await env.engine.submit(w, lease.task_ref, "x", sreq(lease))
    env.status.set(w, WorkerStatus.TRIAL_FAILED)
    with pytest.raises(WorkerNotAllowed):
        await env.engine.claim(w, ClaimRequest(project_id=p.project_id))


async def test_trial_worker_gets_only_gold_never_twice(env):
    p = await new_project(env, trial_size=10)
    await seed(env, p, 15)                                   # ordinary label tasks
    gold = await seed(env, p, 14, gold_answer={"text": "right"}, with_task=False)
    w = uuid.uuid4()
    env.status.set(w, WorkerStatus.TRIAL)
    seen, states = [], []
    while True:
        lease = await env.engine.claim(w, ClaimRequest(project_id=p.project_id))
        if lease is None:
            break
        assert lease.kind == "gold"
        seen.append(lease.asset.asset_id)
        text = "wrong" if len(seen) == 3 else "right"
        res, _ = await env.engine.submit(w, lease.task_ref, str(uuid.uuid4()), sreq(lease, text))
        states.append(res.next_state)
    assert len(seen) == 10 == len(set(seen))
    assert set(seen) <= {a for a, _, _ in gold}
    assert states.count("disputed") == 1 and states.count("approved") == 9
    # allocating again never re-creates or repeats
    assert await env.engine.gold.allocate(w, p) == 0
    rows = await fetch_all(env, "SELECT asset_id FROM tasks WHERE assigned_worker=$1", w)
    assert len(rows) == 10
    disputes = await fetch_all(env, "SELECT d.kind FROM disputes d JOIN tasks t USING (task_id) "
                               "WHERE t.assigned_worker=$1", w)
    assert [d["kind"] for d in disputes] == ["gold_failed"]
    assert await fetch_all(env, "SELECT 1 FROM work_ledger l JOIN tasks t USING (task_id) "
                           "WHERE t.assigned_worker=$1", w) == []
    scored = await fetch_all(env, "SELECT payload FROM outbox WHERE event_type='GoldScored' "
                             "AND payload->>'worker_id' = $1", str(w))
    assert len(scored) == 10
    # second trial worker gets a different deterministic order but also no repeats
    w2 = uuid.uuid4()
    env.status.set(w2, WorkerStatus.TRIAL)
    l2 = await env.engine.claim(w2, ClaimRequest(project_id=p.project_id))
    assert l2.kind == "gold"


async def test_trial_with_too_few_gold_gets_nothing(env):
    p = await new_project(env, trial_size=10)
    await seed(env, p, 3, gold_answer={"text": "x"}, with_task=False)
    w = uuid.uuid4()
    env.status.set(w, WorkerStatus.TRIAL)
    assert await env.engine.claim(w, ClaimRequest(project_id=p.project_id)) is None


async def test_release_and_replay(env):
    p = await new_project(env)
    [(_, b, tid)] = await seed(env, p, 1)
    w, w2 = uuid.uuid4(), uuid.uuid4()
    lease = await env.engine.claim(w, ClaimRequest(project_id=p.project_id))
    with pytest.raises(LeaseMismatch):
        await env.engine.release(w, lease.task_ref, "r0", lease.lease_token + 7)
    assert await env.engine.release(w, lease.task_ref, "r1", lease.lease_token) is False
    # replay: no error, and reported as a replay (FINDING-203)
    assert await env.engine.release(w, lease.task_ref, "r1", lease.lease_token) is True
    l2 = await env.engine.claim(w2, ClaimRequest(project_id=p.project_id))
    assert l2.task_ref == lease.task_ref and l2.lease_token == lease.lease_token + 1


async def test_max_active_leases(env):
    p = await new_project(env)
    await seed(env, p, 5)
    w = uuid.uuid4()
    held = [await env.engine.claim(w, ClaimRequest(project_id=p.project_id)) for _ in range(3)]
    with pytest.raises(TooManyLeases):
        await env.engine.claim(w, ClaimRequest(project_id=p.project_id))
    await env.engine.submit(w, held[0].task_ref, "m1", sreq(held[0]))
    assert await env.engine.claim(w, ClaimRequest(project_id=p.project_id)) is not None


async def test_redis_down_does_not_fail_claims(env):
    import redis.asyncio as aioredis
    p = await new_project(env)
    await seed(env, p, 1)
    saved = env.engine.redis
    env.engine.redis = aioredis.Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.05)
    try:
        lease = await env.engine.claim(uuid.uuid4(), ClaimRequest(project_id=p.project_id))
        assert lease is not None
    finally:
        await env.engine.redis.aclose()
        env.engine.redis = saved


async def test_url_signer_hook(env):
    p = await new_project(env)
    await seed(env, p, 1)

    async def signer(a):
        return "https://signed/" + a["renditions"]["thumb"], "https://signed/" + a["s3_key"]
    env.engine.url_signer = signer
    try:
        lease = await env.engine.claim(uuid.uuid4(), ClaimRequest(project_id=p.project_id))
        assert lease.asset.thumb_url.startswith("https://signed/thumbs/")
        assert lease.asset.media_url.startswith("https://signed/orig/")
    finally:
        env.engine.url_signer = None


async def test_claim_skips_fenced_bucket(env):
    p = await new_project(env)
    [(_, b, tid)] = await seed(env, p, 1)
    pool = await env.pools.shard(await env.router.shard_for_bucket(b))
    await pool.execute("UPDATE owned_buckets SET state='fenced' WHERE bucket=$1", b)
    try:
        assert await env.engine.claim(uuid.uuid4(), ClaimRequest(project_id=p.project_id)) is None
    finally:
        await pool.execute("UPDATE owned_buckets SET state='active' WHERE bucket=$1", b)
    assert await env.engine.claim(uuid.uuid4(), ClaimRequest(project_id=p.project_id)) is not None


async def test_poison_submits_are_422_not_500(env):
    p = await new_project(env)
    await seed(env, p, 1)
    w = uuid.uuid4()
    lease = await env.engine.claim(w, ClaimRequest(project_id=p.project_id))

    def req(payload, token=None):
        return SubmitRequest(lease_token=lease.lease_token if token is None else token,
                             schema_id="freeform", schema_version=1, payload=payload)
    for i, payload in enumerate([{"text": "a\x00b"}, {"text": float("nan")},
                                 {"text": "x", "n": 2**70}]):
        with pytest.raises(InvalidPayload):
            await env.engine.submit(w, lease.task_ref, f"poison{i}", req(payload))
    with pytest.raises(InvalidPayload):
        await env.engine.submit(w, lease.task_ref, "bad\x00key", req({"text": "ok"}))
    with pytest.raises((InvalidPayload, LeaseMismatch)):
        await env.engine.submit(w, lease.task_ref, "bigtoken", req({"text": "ok"}, 2**70))
    res, _ = await env.engine.submit(w, lease.task_ref, "fine", req({"text": "ok"}))
    assert res.next_state == "approved"


async def test_lease_cap_self_heals_when_others_finish_leases(env):
    """A module without a Redis handle (review service) finishes a lease without ZREM: the stale
    member must be verified against the DB and dropped instead of locking the worker out."""
    p = await new_project(env)
    await seed(env, p, 5)
    w = uuid.uuid4()
    held = [await env.engine.claim(w, ClaimRequest(project_id=p.project_id)) for _ in range(3)]
    b, tid = parse_task_ref(held[0].task_ref)
    pool = await env.pools.shard(await env.router.shard_for_bucket(b))
    await pool.execute("UPDATE tasks SET state='queued', leased_by=NULL, lease_expires_at=NULL "
                       "WHERE task_id=$1", tid)          # finished elsewhere, ZSET untouched
    assert await env.engine.claim(w, ClaimRequest(project_id=p.project_id)) is not None
    with pytest.raises(TooManyLeases):
        await env.engine.claim(w, ClaimRequest(project_id=p.project_id))


class ProtocolOnlyRouter:
    """Exposes only the Router protocol (like a fake an API test might pass)."""

    def __init__(self, inner):
        self._inner = inner
        self.latencies = []

    async def shard_for_bucket(self, bucket):
        return await self._inner.shard_for_bucket(bucket)

    async def claim_order(self):
        return await self._inner.claim_order()

    async def refresh(self, force=False):
        return await self._inner.refresh(force)

    def record_latency(self, shard_id, seconds, ok):
        self.latencies.append((shard_id, ok))

    async def with_bucket(self, bucket, fn):
        return await self._inner.with_bucket(bucket, fn)


async def test_engine_with_protocol_only_router(env):
    from corpus.core.tasks import PgTaskEngine
    r = ProtocolOnlyRouter(env.router)
    eng = PgTaskEngine(env.pools, r, env.status, env.cfg)
    assert eng.redis is None                       # no redis on the fake → cap skipped
    p = await new_project(env)
    [(_, b, _)] = await seed(env, p, 1)
    w = uuid.uuid4()
    lease = await eng.claim(w, ClaimRequest(project_id=p.project_id))
    assert lease is not None and r.latencies
    res, _ = await eng.submit(w, lease.task_ref, "po", sreq(lease))
    assert res.next_state == "approved"
    assert await eng.sweep_expired(await env.router.shard_for_bucket(b)) == 0


# ------------------------------------------------------------------ FINDING-201: status re-checks


async def test_status_rechecked_on_every_wrong_shard_retry(env):
    """Status flips to cut_off right after the first attempt's read while the bucket is fenced
    (WRONG_SHARD retries): the retry re-reads the status and the submit is rejected."""
    p = await new_project(env)
    [(_, b, tid)] = await seed(env, p, 1)
    w = uuid.uuid4()
    lease = await env.engine.claim(w, ClaimRequest(project_id=p.project_id))
    pool = await env.pools.shard(await env.router.shard_for_bucket(b))
    await pool.execute("UPDATE owned_buckets SET state='fenced' WHERE bucket=$1", b)
    orig_get = env.status.get
    reads = []

    async def get_then_cut_off(wid):
        r = await orig_get(wid)
        if wid == w:
            reads.append(r.status)
            env.status.set(w, WorkerStatus.CUT_OFF)   # ladder cuts W off right after the read
        return r

    async def unfence_later():
        await asyncio.sleep(0.5)
        await pool.execute("UPDATE owned_buckets SET state='active' WHERE bucket=$1", b)

    env.status.get = get_then_cut_off
    unfence = asyncio.create_task(unfence_later())
    try:
        with pytest.raises(WorkerNotAllowed):
            await env.engine.submit(w, lease.task_ref, "stale1", sreq(lease))
    finally:
        await unfence
        env.status.get = orig_get
    assert reads[0] == WorkerStatus.STANDARD and reads[-1] == WorkerStatus.CUT_OFF
    assert await pool.fetchval("SELECT count(*) FROM label_versions WHERE task_id=$1", tid) == 0
    assert await pool.fetchval("SELECT count(*) FROM work_ledger WHERE task_id=$1", tid) == 0


async def test_stale_status_reread_before_commit(env):
    """A status read older than status_max_age_s at commit time is re-read; a change (here
    standard -> probation) re-runs the attempt, so the label goes to review, not approved."""
    p = await new_project(env)
    [(_, b, tid)] = await seed(env, p, 1)
    w = uuid.uuid4()
    lease = await env.engine.claim(w, ClaimRequest(project_id=p.project_id))
    orig_get = env.status.get
    n = []

    async def get_then_probation(wid):
        r = await orig_get(wid)
        if wid == w:
            n.append(r.status)
            env.status.set(w, WorkerStatus.PROBATION)
        return r

    env.status.get = get_then_probation
    env.engine.status_max_age_s = -1.0   # every read is "stale" at commit
    try:
        res, replayed = await env.engine.submit(w, lease.task_ref, "stale2", sreq(lease))
    finally:
        env.status.get = orig_get
        env.engine.status_max_age_s = 5
    assert not replayed and res.next_state == "in_review"
    assert n[0] == WorkerStatus.STANDARD and WorkerStatus.PROBATION in n
    pool = await env.pools.shard(await env.router.shard_for_bucket(b))
    assert await pool.fetchval("SELECT count(*) FROM work_ledger WHERE task_id=$1", tid) == 0
    assert await pool.fetchval("SELECT count(*) FROM label_versions WHERE task_id=$1", tid) == 1
