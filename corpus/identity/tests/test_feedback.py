"""UI stage step 8 on the identity side (decisions.md #75-#78): the feedback consumer, `me` counters in the
worker's own time zone, the timezone setter, the feedback list / detail and "calls changed by an admin"."""
from __future__ import annotations

import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
import redis.asyncio as aioredis

from corpus.common.db import Pools
from corpus.common.errors import InvalidPayload, InvalidState, NotFound, WorkerNotAllowed
from corpus.common.ids import task_ref
from corpus.common.projects import create_project
from corpus.common.testing import temp_cluster
from corpus.contracts.interfaces import ProjectConfig, WorkerStatus
from corpus.identity.tests.conftest import Env, FakeRouter, ev
from corpus.identity.workers import PgWorkerService, parse_reason

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def env():
    async with temp_cluster(n_shards=4) as cluster:
        cfg = cluster.settings()
        pools = await Pools(cluster.identity_dsn, cfg).start()
        r = aioredis.from_url(os.environ.get("CORPUS_REDIS_URL", cfg.redis_url), decode_responses=False)
        project = uuid.uuid4()
        await create_project(pools.identity, ProjectConfig(
            project_id=project, name="Pasture", schema_id="freeform", schema_version=1,
            comparer="freeform_exact", trial_size=7))
        e = Env(cluster=cluster, pools=pools, redis=r, router=FakeRouter(pools), ladder=None, project=project)
        e.ladder = e.new_ladder()
        try:
            yield e
        finally:
            keys = [k async for k in r.scan_iter(match=f"{cluster.redis_prefix}*")]
            if keys:
                await r.delete(*keys)
            await r.aclose()
            await pools.close()


@pytest.fixture
def svc(env):
    return PgWorkerService(env.pools, env.router, env.ladder)


async def feed(env, *events):
    for e in events:
        await env.ladder.handle_event(e)


def review(worker, task, decision="approve", outcome=None, recheck=False, bucket=3):
    return ev("ReviewRecorded", bucket, review_id=uuid.uuid4(), review_task_id=uuid.uuid4(),
              reviewed_task_id=task, label_id=uuid.uuid4(), reviewer_id=uuid.uuid4(), labeler_id=worker,
              decision=decision, is_recheck=recheck, outcome=outcome,
              correction_id=uuid.uuid4() if decision == "fix" else None)


def corrected(worker, task, severity, bucket=3):
    return ev("LabelCorrected", bucket, correction_id=uuid.uuid4(), review_id=uuid.uuid4(), task_id=task,
              label_id=uuid.uuid4(), reviewer_id=uuid.uuid4(), labeler_id=worker, score=0.7,
              severity=severity, is_recheck=False)


def resolved(worker, task, resolution, kind="review_rejected", bucket=3, reviewer=None, choice=None,
             note=None, correction=None, gold_wrong=False):
    return ev("DisputeResolved", bucket, dispute_id=uuid.uuid4(), dispute_ref="d", task_id=task, kind=kind,
              resolution=resolution, resolved_by=uuid.uuid4(), labeler_id=worker, label_id=uuid.uuid4(),
              reviewer_id=reviewer, correction_id=correction, gold_wrong=gold_wrong, project_id=None,
              choice=choice, resolution_note=note)


async def fb(env, svc, worker, task):
    page = await svc.feedback(worker, limit=100)
    return [i for i in page.items if i.task_ref == task_ref(3, task)]


# --------------------------------------------------------------------------- the consumer


async def test_review_feedback_and_dedupe(env, svc):
    w, t = await env.worker(), uuid.uuid4()
    e = review(w, t)
    await feed(env, e, e)                                              # redelivery
    [item] = await fb(env, svc, w, t)
    assert (item.source, item.outcome, item.has_detail, item.seen) == ("review", "approved", True, False)
    assert await env.pools.identity.fetchval("SELECT count(*) FROM worker_feedback WHERE worker_id=$1", w) == 1
    assert await env.pools.identity.fetchval(
        "SELECT count(*) FROM consumed_events WHERE consumer='ladder-feedback' AND event_id=$1", e.event_id) == 1
    cols = [r["column_name"] for r in await env.pools.identity.fetch(
        "SELECT column_name FROM information_schema.columns WHERE table_name='worker_feedback'")]
    assert not any("reviewer" in c for c in cols)                      # never stores who reviewed


@pytest.mark.parametrize("order", ["review_first", "correction_first"])
async def test_minor_fix_is_one_row_in_either_order(env, svc, order):
    w, t = await env.worker(), uuid.uuid4()
    a, b = review(w, t, "fix", "approve"), corrected(w, t, "minor")
    await feed(env, *((a, b) if order == "review_first" else (b, a)))
    [item] = await fb(env, svc, w, t)
    assert (item.source, item.outcome, item.severity) == ("correction", "corrected", "minor")


@pytest.mark.parametrize("admin_first", [False, True])
async def test_major_fix_then_admin_outcome_is_order_independent(env, svc, admin_first):
    w, t = await env.worker(), uuid.uuid4()
    fixed = corrected(w, t, "major")
    admin = resolved(w, t, "reject", choice="uphold", note="agree with the reviewer")
    await feed(env, review(w, t, "fix", "reject"), *((admin, fixed) if admin_first else (fixed, admin)))
    [item] = await fb(env, svc, w, t)
    assert (item.source, item.outcome, item.severity) == ("admin", "rejected", "major")   # the admin wins


async def test_plain_reject_then_admin_overturns(env, svc):
    w, t = await env.worker(), uuid.uuid4()
    await feed(env, review(w, t, "reject"))
    assert (await fb(env, svc, w, t))[0].outcome == "pending"
    await feed(env, resolved(w, t, "approve", choice="overturn"))
    assert (await fb(env, svc, w, t))[0].outcome == "approved"
    await feed(env, review(w, t, "reject"))                              # a late, weaker event changes nothing
    assert (await fb(env, svc, w, t))[0].outcome == "approved"


async def test_accept_correction_and_recheck_and_consensus_dispute(env, svc):
    w, t1, t2, t3 = await env.worker(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await feed(env, resolved(w, t1, "accept_correction", choice="use_correction", correction=uuid.uuid4()),
               review(w, t2, "reject", recheck=True), resolved(w, t3, "approve", kind="consensus_disagreement"))
    assert (await fb(env, svc, w, t1))[0].outcome == "corrected"
    [r] = await fb(env, svc, w, t2)
    assert r.is_recheck and r.outcome == "pending"
    c = (await fb(env, svc, w, t3))[0]
    assert (c.source, c.outcome) == ("admin", "approved")


async def test_gold_feedback_has_no_detail_and_follows_the_admin(env, svc):
    w, t = await env.worker(WorkerStatus.TRIAL), uuid.uuid4()
    await feed(env, ev("GoldScored", 3, task_id=t, label_id=uuid.uuid4(), worker_id=w, project_id=env.project,
                       passed=False, score=0.1))
    [item] = await fb(env, svc, w, t)
    assert (item.source, item.outcome, item.has_detail) == ("gold", "failed", False)
    await feed(env, resolved(w, t, "approve", kind="gold_failed", gold_wrong=True))
    [item] = await fb(env, svc, w, t)
    assert (item.source, item.outcome, item.has_detail) == ("gold", "passed", False)
    with pytest.raises(NotFound):
        await svc.feedback_detail(w, task_ref(3, t))                      # never the gold answer


# --------------------------------------------------------------------------- me, timezone


def submitted(worker, when, state="in_review", bucket=9):
    return ev("LabelSubmitted", bucket, task_id=uuid.uuid4(), task_ref="t", label_id=uuid.uuid4(),
              worker_id=worker, kind="label", project_id=None, asset_id=uuid.uuid4(), next_state=state,
              created_at=when.isoformat())


async def test_me_counts_today_in_the_workers_timezone(env, svc):
    w = await env.worker()
    for tz in ("Pacific/Auckland", "America/Los_Angeles"):
        await env.pools.identity.execute("DELETE FROM worker_task_index WHERE worker_id=$1", w)
        await env.pools.identity.execute("UPDATE workers SET timezone=NULL WHERE worker_id=$1", w)
        await svc.set_timezone(w, tz)
        zone = ZoneInfo(tz)
        now = datetime.now(timezone.utc)
        midnight = now.astimezone(zone).replace(hour=0, minute=0, second=0, microsecond=0)
        if (now - midnight.astimezone(timezone.utc)) < timedelta(minutes=3):
            continue                                                       # too close to the day boundary
        tasks = {}
        for name, when, state in [("today_ok", midnight + timedelta(minutes=1), "approved"),
                                  ("today_review", midnight + timedelta(minutes=2), "in_review"),
                                  ("today_fix", midnight + timedelta(minutes=2), "in_review"),
                                  ("yesterday", midnight - timedelta(minutes=1), "approved")]:
            e = submitted(w, when, state)
            tasks[name] = uuid.UUID(e.payload["task_id"])
            await feed(env, e)
        await feed(env, corrected(w, tasks["today_fix"], "minor", bucket=9))
        me = await svc.me(w)
        assert me.timezone == tz and me.today == midnight.date().isoformat()
        assert (me.labels_today, me.approved_today, me.corrected_today) == (3, 1, 1), tz
        # a late approval raises the counter; a correction never gets overwritten by an approval
        await feed(env, ev("WorkApproved", 9, task_id=tasks["today_review"], worker_id=w, entry_id=uuid.uuid4()),
                   ev("WorkApproved", 9, task_id=tasks["today_fix"], worker_id=w, entry_id=uuid.uuid4()))
        me = await svc.me(w)
        assert (me.labels_today, me.approved_today, me.corrected_today) == (3, 2, 1), tz
        await feed(env, resolved(w, tasks["today_ok"], "reject", bucket=9))
        me = await svc.me(w)
        assert (me.approved_today, me.corrected_today) == (1, 1), tz         # rejected by an admin: not approved


async def test_me_without_timezone_uses_utc_and_trial_size(env, svc):
    w = await env.worker()
    me = await svc.me(w, env.project)
    assert me.timezone is None and me.trial_size == 7
    assert me.today in {datetime.now(timezone.utc).date().isoformat(),
                        (datetime.now(timezone.utc) - timedelta(seconds=5)).date().isoformat()}
    assert (await svc.me(w)).trial_size is None
    with pytest.raises(NotFound):
        await svc.me(w, uuid.uuid4())
    with pytest.raises(NotFound):
        await svc.me(uuid.uuid4())


async def test_set_timezone_validates_and_sticks(env, svc):
    w = await env.worker()
    for bad in ("Mars/Phobos", "../../etc/passwd", "", "   ", "America/Bogotá", "UTC+5"):
        with pytest.raises(InvalidPayload):
            await svc.set_timezone(w, bad)
    assert (await svc.me(w)).timezone is None
    assert (await svc.set_timezone(w, "America/Bogota")).timezone == "America/Bogota"
    assert (await svc.set_timezone(w, "America/Bogota")).timezone == "America/Bogota"     # same value: fine
    with pytest.raises(InvalidState):
        await svc.set_timezone(w, "Europe/Madrid")
    assert (await svc.me(w)).timezone == "America/Bogota"
    with pytest.raises(NotFound):
        await svc.set_timezone(uuid.uuid4(), "UTC")


# --------------------------------------------------------------------------- the list


async def test_feedback_list_pages_seen_and_unseen(env, svc):
    w = await env.worker()
    tasks = [uuid.uuid4() for _ in range(5)]
    for t in tasks[:3]:
        await feed(env, review(w, t))
    await feed(env, corrected(w, tasks[3], "minor"))
    me = await svc.me(w)
    assert (me.feedback_unseen, me.corrections_unseen) == (4, 1)
    seen_pages, cursor = [], None
    while True:
        pg = await svc.feedback(w, limit=2, cursor=cursor)
        seen_pages += [i.task_ref for i in pg.items]
        assert (pg.unseen, pg.corrections_unseen) == (4, 1)
        cursor = pg.next_cursor
        if not cursor:
            break
    assert len(seen_pages) == 4 and len(set(seen_pages)) == 4
    assert seen_pages[0] == task_ref(3, tasks[3])                       # newest update first
    res = await svc.mark_feedback_seen(w)
    assert res.unseen == 0
    pg = await svc.feedback(w)
    assert all(i.seen for i in pg.items) and (pg.unseen, pg.corrections_unseen) == (0, 0)
    await feed(env, corrected(w, tasks[4], "major"))
    me = await svc.me(w)
    assert (me.feedback_unseen, me.corrections_unseen) == (1, 1)
    pg = await svc.feedback(w)
    assert [i.seen for i in pg.items][0] is False and all(i.seen for i in pg.items[1:])
    # a stronger update of an already seen item makes it new again
    await feed(env, resolved(w, tasks[0], "approve", choice="overturn"))
    assert (await svc.me(w)).feedback_unseen == 2
    with pytest.raises(InvalidPayload):
        await svc.feedback(w, cursor="zzz")


# --------------------------------------------------------------------------- the detail (one shard read)


async def seed_reviewed_label(env, labeler, *, reason="box_too_tight: a little more leg", resolved_note=None):
    b = secrets.randbelow(4096)
    [(tid, _)] = await env.seed_labels(labeler, [b], state="disputed" if resolved_note is not None else "approved")
    pool = await env.pools.shard(await env.shard_of(b))
    lv = await pool.fetchrow("SELECT label_id, asset_id FROM label_versions WHERE task_id=$1", tid)
    reviewer, rtid, rid, cid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await pool.execute(
        "INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, parent_task_id, excluded_workers) "
        "VALUES ($1,$2,$3,$4,'review','approved',$5,$6)", rtid, b, lv["asset_id"], env.project, tid, [labeler])
    await pool.execute(
        "INSERT INTO reviews (review_id, review_task_id, reviewed_task_id, label_id, bucket, reviewer_id, labeler_id, "
        "decision, outcome, reason, idempotency_key) VALUES ($1,$2,$3,$4,$5,$6,$7,'fix','approve',$8,$9)",
        rid, rtid, tid, lv["label_id"], b, reviewer, labeler, reason, uuid.uuid4().hex)
    await pool.execute(
        "INSERT INTO label_corrections (correction_id, bucket, task_id, label_id, review_id, reviewer_id, payload, score) "
        "VALUES ($1,$2,$3,$4,$5,$6,$7,0.9)", cid, b, tid, lv["label_id"], rid, reviewer, {"v": "fixed"})
    if resolved_note is not None:
        did = uuid.uuid4()
        await pool.execute("INSERT INTO disputes (dispute_id, bucket, asset_id, task_id, kind, ref_id) "
                           "VALUES ($1,$2,$3,$4,'review_rejected',$5)", did, b, lv["asset_id"], tid, rid)
        await pool.execute("UPDATE disputes SET state='resolved', resolution='reject', resolved_by=$2, "
                           "resolution_note=$3, resolved_at=now() WHERE dispute_id=$1", did, uuid.uuid4(), resolved_note)
    return tid, b, reviewer


async def test_feedback_detail_shows_before_after_reason_and_hides_the_reviewer(env, svc):
    w = await env.worker()
    tid, b, reviewer = await seed_reviewed_label(env, w, resolved_note="the leg is part of the animal")
    await feed(env, ev("LabelCorrected", b, correction_id=uuid.uuid4(), review_id=uuid.uuid4(), task_id=tid,
                       label_id=uuid.uuid4(), reviewer_id=reviewer, labeler_id=w, score=0.9, severity="minor",
                       is_recheck=False))
    d = await svc.feedback_detail(w, task_ref(b, tid))
    assert d.original.payload == {"v": 0} and d.corrected.payload == {"v": "fixed"}
    assert d.corrected.severity == "minor" and d.corrected.score == pytest.approx(0.9)
    assert d.reason.chips == ["box_too_tight"] and d.reason.note == "a little more leg"
    assert d.admin_note == "the leg is part of the animal"
    assert d.feedback.outcome == "corrected" and d.project.name == "Pasture"
    assert d.asset.media_url and d.schema_id == "freeform"
    assert str(reviewer) not in d.model_dump_json()
    # another worker, a wrong bucket in the ref, or a task without feedback: all 404
    other = await env.worker()
    with pytest.raises(NotFound):
        await svc.feedback_detail(other, task_ref(b, tid))
    with pytest.raises(NotFound):
        await svc.feedback_detail(w, task_ref((b + 1) % 4096, tid))
    with pytest.raises(NotFound):
        await svc.feedback_detail(w, "nonsense")
    tid2, b2, _ = await seed_reviewed_label(env, w)
    with pytest.raises(NotFound):
        await svc.feedback_detail(w, task_ref(b2, tid2))                 # no feedback row yet


async def test_feedback_detail_denies_a_row_that_names_someone_elses_label(env, svc):
    """Defence in depth: even if a feedback row existed for the wrong worker, the shard read checks
    the label's own worker."""
    w, other = await env.worker(), await env.worker()
    tid, b, _ = await seed_reviewed_label(env, w)
    await env.pools.identity.execute(
        "INSERT INTO worker_feedback (feedback_id, worker_id, task_id, bucket, source, outcome) "
        "VALUES ($1,$2,$3,$4,'review','approved')", uuid.uuid4(), other, tid, b)
    with pytest.raises(NotFound):
        await svc.feedback_detail(other, task_ref(b, tid))


async def test_parse_reason():
    assert parse_reason(None) is None and parse_reason("  ") is None
    r = parse_reason("wrong_class: thin and healthy cannot both apply")
    assert r.chips == ["wrong_class"] and r.note == "thin and healthy cannot both apply"
    assert parse_reason("blurry_image").chips == ["blurry_image"] and parse_reason("blurry_image").note is None
    free = parse_reason("The box is too big, sorry")
    assert free.chips == [] and free.note == "The box is too big, sorry"


# --------------------------------------------------------------------------- calls changed by an admin


async def test_reviewer_calls_list_overturned_calls_with_the_admin_note(env, svc):
    rv = await env.worker(WorkerStatus.REVIEWER)
    for i in range(5):
        t = uuid.uuid4()
        await feed(env, resolved(await env.worker(), t, "approve" if i < 3 else "reject",
                                 reviewer=rv, choice="overturn" if i < 3 else "uphold",
                                 note=f"note {i}" if i < 3 else None,
                                 correction=uuid.uuid4() if i == 1 else None))
    calls = await svc.reviewer_calls(rv)
    assert (calls.summary.calls, calls.summary.upheld, calls.summary.overturned) == (5, 2, 3)
    assert len(calls.items) == 3 and {c.admin_note for c in calls.items} == {"note 0", "note 1", "note 2"}
    assert {c.call for c in calls.items} == {"reject", "fix"}
    assert all(c.admin_choice == "overturn" and c.task_ref.startswith("t") for c in calls.items)
    assert "labeler" not in calls.model_dump_json()
    pg1 = await svc.reviewer_calls(rv, limit=2)
    pg2 = await svc.reviewer_calls(rv, limit=2, cursor=pg1.next_cursor)
    assert len(pg1.items) == 2 and len(pg2.items) == 1 and pg2.next_cursor is None
    plain = await env.worker()
    with pytest.raises(WorkerNotAllowed):
        await svc.reviewer_calls(plain)
    fresh = await env.worker(WorkerStatus.REVIEWER)                      # a reviewer with no graded calls yet
    assert (await svc.reviewer_calls(fresh)).items == []
