"""UI stage step 5 on a 4-shard temp cluster: review fix (minor / major), preview-fix, the
classify@1 reject-with-class rule, accept_correction, gold_wrong and the export rule
(decisions.md #47, #52-#56)."""
from __future__ import annotations

import itertools
import uuid

import pytest

from corpus.common.errors import (IdempotencyConflict, InvalidPayload, InvalidState, LeaseExpired,
                                  LeaseMismatch, WorkerNotAllowed)
from corpus.common.db import bucket_read
from corpus.contracts.interfaces import (PreviewFixRequest, ProjectClass, ProjectConfig,
                                         Resolution, ResolveRequest, ReviewDecision,
                                         ReviewRequest, TaskState, WorkerStatus)
from corpus.core.review.export_rule import export_bucket
from corpus.core.review.tests.helpers import (assert_payload_shape, events_for, seed_dispute,
                                              seed_review)

pytestmark = pytest.mark.asyncio(loop_scope="session")

_buckets = itertools.count(701)
COW = ProjectClass(id="cow", label_en="Cow", label_es="Vaca", color="#1f6feb")
CALF = ProjectClass(id="calf", label_en="Calf", label_es="Becerro", color="#e4572e")
TAGS = [ProjectClass(id=t, label_en=t, label_es=t, color="#123456") for t in "abcde"]
BOX = {"boxes": [{"x": 0, "y": 0, "w": 10, "h": 10, "cls": "cow"}]}


def nb() -> int:
    return next(_buckets) % 4096


def key() -> str:
    return uuid.uuid4().hex


def reviewer(env) -> uuid.UUID:
    w = uuid.uuid4()
    env.cache.set(w, WorkerStatus.REVIEWER)
    return w


def project(kind: str = "bbox", **kw) -> ProjectConfig:
    base = {
        "bbox": dict(schema_id="bbox", schema_version=1, comparer="bbox_iou", classes=[COW, CALF]),
        "tags": dict(schema_id="classify", schema_version=2, comparer="tags_jaccard",
                     multi_label=True, classes=TAGS),
        "cls1": dict(schema_id="classify", schema_version=1, comparer="classify_exact",
                     classes=[COW, CALF]),
    }[kind]
    base.update(kw)
    return ProjectConfig(project_id=uuid.uuid4(), name=f"fix-{kind}", **base)


async def seeded(env, kind="bbox", payload=None, review_kind="review", **kw):
    r, l = reviewer(env), uuid.uuid4()
    p = project(kind, **kw)
    if payload is None:
        payload = {"bbox": BOX, "tags": {"tags": list("abcde")}, "cls1": {"cls": "cow"}}[kind]
    s = await seed_review(env.pools, env.router, bucket=nb(), labeler=l, reviewer=r,
                          kind=review_kind, project=p, payload=payload)
    return s, r, l, p


async def fix(env, s, r, corrected, k=None):
    return await env.review.decide(r, s.review_ref, k or key(), ReviewRequest(
        lease_token=s.lease_version, decision=ReviewDecision.FIX, corrected_payload=corrected))


async def ledger(pool, task_id):
    return sorted(r["entry_type"] for r in
                  await pool.fetch("SELECT entry_type FROM work_ledger WHERE task_id=$1", task_id))


async def exported(env, s):
    """The export rule's pick for the seeded parent task (None = not exported)."""
    async def read(pool, sid):
        async with bucket_read(pool, s.bucket) as conn:
            return dict(await export_bucket(conn, s.bucket))
    return (await env.router.with_bucket(s.bucket, read)).get(s.parent_id)


def box(w=10, h=10, x=0, cls="cow"):
    return {"boxes": [{"x": x, "y": 0, "w": w, "h": h, "cls": cls}]}


# --------------------------------------------------------------------------- minor / major


async def test_minor_fix_follows_the_approve_path(env):
    s, r, l, _ = await seeded(env)
    res, rep = await fix(env, s, r, box(w=9.5))
    assert not rep and res.severity == "minor" and res.reviewed_task_state == TaskState.APPROVED
    assert res.dispute_ref is None and res.correction_id is not None and 0.9 <= res.score < 1
    assert await ledger(s.pool, s.parent_id) == ["approved"]           # labeler paid
    rv = await s.pool.fetchrow("SELECT * FROM reviews WHERE review_id=$1", res.review_id)
    assert (rv["decision"], rv["outcome"]) == ("fix", "approve")
    c = await s.pool.fetchrow("SELECT * FROM label_corrections WHERE review_id=$1", res.review_id)
    assert c["correction_id"] == res.correction_id and c["payload"] == box(w=9.5)
    assert c["task_id"] == s.parent_id and c["label_id"] == s.label_id and c["reviewer_id"] == r
    evs = await events_for(s.pool, s.parent_id)
    assert [e["event_type"] for e in evs] == ["ReviewRecorded", "LabelCorrected", "WorkApproved"]
    for e in evs:
        assert_payload_shape(e["event_type"], e["payload"])
    rr = evs[0]["payload"]
    assert rr["decision"] == "fix" and rr["outcome"] == "approve"
    assert rr["correction_id"] == str(res.correction_id)
    assert evs[1]["payload"]["severity"] == "minor"
    assert str(l) not in res.model_dump_json()
    pick = await exported(env, s)
    assert pick.source == "correction" and pick.payload == box(w=9.5)


async def test_major_fix_follows_the_reject_path(env):
    s, r, _, _ = await seeded(env)
    res, _ = await fix(env, s, r, box(cls="calf"))
    # class-aware matching (#29): same box, other class = not agreed, whatever the IoU score
    assert res.severity == "major"
    assert res.reviewed_task_state == TaskState.DISPUTED and res.dispute_ref
    d = await s.pool.fetchrow("SELECT * FROM disputes WHERE task_id=$1", s.parent_id)
    assert d["kind"] == "review_rejected" and d["ref_id"] == res.review_id and d["state"] == "open"
    assert await ledger(s.pool, s.parent_id) == []
    rv = await s.pool.fetchrow("SELECT decision, outcome FROM reviews WHERE review_id=$1", res.review_id)
    assert tuple(rv) == ("fix", "reject")
    evs = await events_for(s.pool, s.parent_id)
    assert [e["event_type"] for e in evs] == ["ReviewRecorded", "LabelCorrected", "DisputeOpened"]
    for e in evs:
        assert_payload_shape(e["event_type"], e["payload"])
    assert await exported(env, s) is None                    # disputed: nothing exported yet


async def test_recheck_major_fix_reverses_and_excludes(env):
    s, r, _, _ = await seeded(env, review_kind="recheck")
    res, _ = await fix(env, s, r, box(w=5))                  # IoU 0.5
    assert res.severity == "major"
    d = await s.pool.fetchrow("SELECT kind FROM disputes WHERE ref_id=$1", res.review_id)
    assert d["kind"] == "recheck_failed"
    assert await ledger(s.pool, s.parent_id) == ["approved", "reversal"]
    assert await s.pool.fetchval("SELECT reason FROM export_exclusions WHERE label_id=$1",
                                 s.label_id) == "recheck_failed"


async def test_recheck_minor_fix_passes(env):
    s, r, _, _ = await seeded(env, review_kind="recheck")
    res, _ = await fix(env, s, r, box(w=9.2))
    assert res.severity == "minor" and res.reviewed_task_state == TaskState.APPROVED
    assert await ledger(s.pool, s.parent_id) == ["approved"]  # paid once, before the recheck


@pytest.mark.parametrize("kept,want,params", [
    (list("abcde"), "minor", {}), (list("abcd"), "minor", {}),     # 4/5 = 0.8 exactly: minor
    (list("abc"), "major", {}),                                      # 3/5 = 0.6
    (list("abc"), "major", {"jaccard_min": 0.61}),
    (list("abc"), "minor", {"jaccard_min": 0.6}),                    # per-project threshold
])
async def test_classify2_threshold_exactness(env, kept, want, params):
    s, r, _, _ = await seeded(env, "tags", comparer_params=params)
    pv = await env.review.preview_fix(r, s.review_ref, PreviewFixRequest(
        lease_token=s.lease_version, corrected_payload={"tags": kept}))
    res, _ = await fix(env, s, r, {"tags": kept})
    assert pv.severity == res.severity == want and pv.score == res.score


async def test_classify2_added_tag_at_threshold(env):
    """5 tags + 1 added: 5/6 = 0.833 minor; 4 kept + 1 added: 4/6 = 0.667 major."""
    s, r, _, _ = await seeded(env, "tags", payload={"tags": list("abcde")},
                              classes=TAGS + [ProjectClass(id="f", label_en="f", label_es="f",
                                                           color="#000000")])
    pv1 = await env.review.preview_fix(r, s.review_ref, PreviewFixRequest(
        lease_token=s.lease_version, corrected_payload={"tags": list("abcdef")}))
    pv2 = await env.review.preview_fix(r, s.review_ref, PreviewFixRequest(
        lease_token=s.lease_version, corrected_payload={"tags": list("abcdf")}))
    assert (pv1.severity, pv2.severity) == ("minor", "major")


async def test_bbox_iou_threshold_exactness(env):
    """IoU 90/100 = 0.9 = iou_min is minor; 89/100 is major."""
    s, r, _, _ = await seeded(env)
    at = await env.review.preview_fix(r, s.review_ref, PreviewFixRequest(
        lease_token=s.lease_version, corrected_payload=box(w=9)))
    below = await env.review.preview_fix(r, s.review_ref, PreviewFixRequest(
        lease_token=s.lease_version, corrected_payload=box(w=8.9)))
    assert (at.severity, below.severity) == ("minor", "major")
    assert at.score == pytest.approx(0.9) and below.score < 0.9


async def test_preview_fix_agrees_with_decide(env):
    for corrected in (box(w=9.9), box(w=9), box(w=8.99), box(cls="calf"), {"boxes": []},
                      {"boxes": [*BOX["boxes"], {"x": 50, "y": 50, "w": 5, "h": 5, "cls": "calf"}]}):
        s, r, _, _ = await seeded(env)
        pv = await env.review.preview_fix(r, s.review_ref, PreviewFixRequest(
            lease_token=s.lease_version, corrected_payload=corrected))
        n_before = await s.pool.fetchval("SELECT count(*) FROM outbox")
        res, _ = await fix(env, s, r, corrected)
        assert (pv.severity, pv.score) == (res.severity, res.score), corrected
        assert await s.pool.fetchval("SELECT count(*) FROM outbox") > n_before


# --------------------------------------------------------------------------- preview-fix checks


async def test_preview_fix_is_read_only_and_checks_the_lease(env):
    s, r, _, _ = await seeded(env)
    counts = lambda: s.pool.fetchrow(  # noqa: E731
        "SELECT (SELECT count(*) FROM reviews) r, (SELECT count(*) FROM label_corrections) c, "
        "(SELECT count(*) FROM outbox) o, (SELECT count(*) FROM idempotency_keys) i")
    before = await counts()
    pv = await env.review.preview_fix(r, s.review_ref, PreviewFixRequest(
        lease_token=s.lease_version, corrected_payload=box(w=9.5)))
    assert pv.severity == "minor"
    assert await counts() == before
    assert await s.pool.fetchval("SELECT state FROM tasks WHERE task_id=$1", s.review_task_id) == "leased"
    with pytest.raises(LeaseMismatch):
        await env.review.preview_fix(r, s.review_ref, PreviewFixRequest(
            lease_token=s.lease_version + 1, corrected_payload=box()))
    with pytest.raises(LeaseMismatch):
        await env.review.preview_fix(reviewer(env), s.review_ref, PreviewFixRequest(
            lease_token=s.lease_version, corrected_payload=box()))
    with pytest.raises(InvalidPayload):           # not a valid bbox payload
        await env.review.preview_fix(r, s.review_ref, PreviewFixRequest(
            lease_token=s.lease_version, corrected_payload={"cls": "cow"}))
    with pytest.raises(InvalidPayload):           # class not in the project
        await env.review.preview_fix(r, s.review_ref, PreviewFixRequest(
            lease_token=s.lease_version, corrected_payload=box(cls="horse")))
    labeler_like = uuid.uuid4()
    env.cache.set(labeler_like, WorkerStatus.STANDARD)
    with pytest.raises(WorkerNotAllowed):
        await env.review.preview_fix(labeler_like, s.review_ref, PreviewFixRequest(
            lease_token=s.lease_version, corrected_payload=box()))
    await s.pool.execute("UPDATE tasks SET lease_expires_at = now() - interval '1 second' "
                         "WHERE task_id=$1", s.review_task_id)
    with pytest.raises(LeaseExpired):
        await env.review.preview_fix(r, s.review_ref, PreviewFixRequest(
            lease_token=s.lease_version, corrected_payload=box()))


# --------------------------------------------------------------------------- request rules


async def test_fix_and_approve_payload_rules(env):
    s, r, _, _ = await seeded(env)
    with pytest.raises(InvalidPayload, match="needs corrected_payload"):
        await env.review.decide(r, s.review_ref, key(), ReviewRequest(
            lease_token=s.lease_version, decision=ReviewDecision.FIX))
    with pytest.raises(InvalidPayload, match="approve"):
        await env.review.decide(r, s.review_ref, key(), ReviewRequest(
            lease_token=s.lease_version, decision=ReviewDecision.APPROVE, corrected_payload=box()))
    with pytest.raises(InvalidPayload, match="only sent with"):
        await env.review.decide(r, s.review_ref, key(), ReviewRequest(
            lease_token=s.lease_version, decision=ReviewDecision.REJECT, corrected_payload=box()))
    with pytest.raises(InvalidPayload):
        await fix(env, s, r, box(cls="horse"))
    assert await s.pool.fetchval("SELECT count(*) FROM reviews WHERE review_task_id=$1",
                                 s.review_task_id) == 0


async def test_classify1_has_no_fix_and_reject_names_the_class(env):
    s, r, _, _ = await seeded(env, "cls1")
    with pytest.raises(InvalidPayload, match="no fix"):
        await fix(env, s, r, {"cls": "calf"})
    with pytest.raises(InvalidPayload, match="no fix"):
        await env.review.preview_fix(r, s.review_ref, PreviewFixRequest(
            lease_token=s.lease_version, corrected_payload={"cls": "calf"}))
    reject = lambda c: env.review.decide(r, s.review_ref, key(), ReviewRequest(  # noqa: E731
        lease_token=s.lease_version, decision=ReviewDecision.REJECT, corrected_payload=c))
    with pytest.raises(InvalidPayload, match="must name the correct class"):
        await reject(None)
    with pytest.raises(InvalidPayload, match="own class"):
        await reject({"cls": "cow"})
    with pytest.raises(InvalidPayload):
        await reject({"cls": "horse"})
    res, _ = await reject({"cls": "calf"})
    assert res.reviewed_task_state == TaskState.DISPUTED and res.correction_id is not None
    assert res.severity is None and res.score == 0.0
    rv = await s.pool.fetchrow("SELECT decision, outcome FROM reviews WHERE review_id=$1", res.review_id)
    assert tuple(rv) == ("reject", None)
    c = await s.pool.fetchrow("SELECT payload, score FROM label_corrections WHERE review_id=$1",
                              res.review_id)
    assert c["payload"] == {"cls": "calf"} and c["score"] == 0.0
    # ... and the admin can take that class (the dispute carries the correction)
    rr, _ = await env.admin.resolve(uuid.uuid4(), res.dispute_ref, key(), ResolveRequest(
        resolution=Resolution.ACCEPT_CORRECTION))
    assert rr.task_state == TaskState.APPROVED
    assert (await exported(env, s)).payload == {"cls": "calf"}


async def test_classify1_bare_reject_still_allowed_without_classes(env):
    """Pre-UI-stage projects (no classes) and legacy rows keep the bare reject."""
    s, r, _, _ = await seeded(env, "cls1", classes=[])
    res, _ = await env.review.decide(r, s.review_ref, key(), ReviewRequest(
        lease_token=s.lease_version, decision=ReviewDecision.REJECT))
    assert res.reviewed_task_state == TaskState.DISPUTED and res.correction_id is None


async def test_fix_same_key_replay(env):
    s, r, _, _ = await seeded(env)
    k = key()
    first, _ = await fix(env, s, r, box(cls="calf"), k)
    again, rep = await fix(env, s, r, box(cls="calf"), k)
    assert rep and again == first
    with pytest.raises(IdempotencyConflict):
        await fix(env, s, r, box(w=9.5), k)
    assert await s.pool.fetchval("SELECT count(*) FROM label_corrections WHERE task_id=$1",
                                 s.parent_id) == 1


# --------------------------------------------------------------------------- accept_correction


async def test_accept_correction_on_a_major_fix(env):
    s, r, l, _ = await seeded(env)
    res, _ = await fix(env, s, r, box(cls="calf"))
    admin = uuid.uuid4()
    rr, rep = await env.admin.resolve(admin, res.dispute_ref, key(), ResolveRequest(
        resolution=Resolution.ACCEPT_CORRECTION, note="reviewer is right"))
    assert not rep and rr.task_state == TaskState.APPROVED
    assert await s.pool.fetchval("SELECT state FROM tasks WHERE task_id=$1", s.parent_id) == "approved"
    assert await ledger(s.pool, s.parent_id) == []                  # unpaid
    assert await s.pool.fetchval("SELECT reason FROM export_exclusions WHERE label_id=$1",
                                 s.label_id) == "correction_accepted"
    d = await s.pool.fetchrow("SELECT * FROM disputes WHERE ref_id=$1", res.review_id)
    assert (d["state"], d["resolution"], d["resolved_by"]) == ("resolved", "accept_correction", admin)
    evs = await events_for(s.pool, d["dispute_id"])
    dr = [e for e in evs if e["event_type"] == "DisputeResolved"][0]["payload"]
    assert_payload_shape("DisputeResolved", dr)
    assert dr["resolution"] == "accept_correction" and dr["reviewer_id"] == str(r)
    assert dr["correction_id"] == str(res.correction_id) and dr["labeler_id"] == str(l)
    assert dr["gold_wrong"] is False and dr["project_id"] == str(s.project_id)
    pick = await exported(env, s)
    assert pick.source == "correction" and pick.correction_id == res.correction_id


async def test_accept_correction_on_a_recheck_major_fix(env):
    s, r, _, _ = await seeded(env, review_kind="recheck")
    res, _ = await fix(env, s, r, box(cls="calf"))
    await env.admin.resolve(uuid.uuid4(), res.dispute_ref, key(), ResolveRequest(
        resolution=Resolution.ACCEPT_CORRECTION))
    assert await ledger(s.pool, s.parent_id) == ["approved", "reversal"]   # reversed once
    # the original stays excluded (recheck_failed); the correction is exported anyway
    assert await s.pool.fetchval("SELECT reason FROM export_exclusions WHERE label_id=$1",
                                 s.label_id) == "recheck_failed"
    assert (await exported(env, s)).payload == box(cls="calf")


async def test_accept_correction_needs_a_correction(env):
    s, r, _, _ = await seeded(env)
    res, _ = await env.review.decide(r, s.review_ref, key(), ReviewRequest(
        lease_token=s.lease_version, decision=ReviewDecision.REJECT))
    with pytest.raises(InvalidPayload, match="correction"):
        await env.admin.resolve(uuid.uuid4(), res.dispute_ref, key(), ResolveRequest(
            resolution=Resolution.ACCEPT_CORRECTION))
    c = await seed_dispute(env.pools, env.router, bucket=nb(), labeler=uuid.uuid4())
    with pytest.raises(InvalidPayload):
        await env.admin.resolve(uuid.uuid4(), c.dispute_ref, key(), ResolveRequest(
            resolution=Resolution.ACCEPT_CORRECTION))
    assert await s.pool.fetchval("SELECT state FROM disputes WHERE ref_id=$1", res.review_id) == "open"


async def test_keep_original_and_reject_on_a_major_fix(env):
    s, r, _, _ = await seeded(env)
    res, _ = await fix(env, s, r, box(cls="calf"))
    await env.admin.resolve(uuid.uuid4(), res.dispute_ref, key(), ResolveRequest(
        resolution=Resolution.APPROVE))
    assert await ledger(s.pool, s.parent_id) == ["approved"]
    pick = await exported(env, s)
    assert pick.source == "original" and pick.payload == BOX      # the correction was overruled
    s2, r2, _, _ = await seeded(env)
    res2, _ = await fix(env, s2, r2, box(cls="calf"))
    await env.admin.resolve(uuid.uuid4(), res2.dispute_ref, key(), ResolveRequest(
        resolution=Resolution.REJECT))
    assert await exported(env, s2) is None


# --------------------------------------------------------------------------- gold_wrong


async def test_gold_wrong(env):
    l = uuid.uuid4()
    s = await seed_dispute(env.pools, env.router, bucket=nb(), labeler=l, task_kind="gold",
                           dispute_kind="gold_failed")
    with pytest.raises(InvalidPayload, match="gold_wrong"):
        await env.admin.resolve(uuid.uuid4(), s.dispute_ref, key(), ResolveRequest(
            resolution=Resolution.REJECT, gold_wrong=True))
    rr, _ = await env.admin.resolve(uuid.uuid4(), s.dispute_ref, key(), ResolveRequest(
        resolution=Resolution.APPROVE, gold_wrong=True, note="the gold says cow, it is a calf"))
    assert rr.task_state == TaskState.APPROVED
    assert await s.pool.fetchval("SELECT gold_flagged FROM assets WHERE asset_id=$1", s.asset_id)
    d = await s.pool.fetchrow("SELECT choice, resolution FROM disputes WHERE dispute_id=$1",
                              s.dispute_id)
    assert tuple(d) == ("gold_wrong", "approve")
    assert await ledger(s.pool, s.task_id) == []
    dr = (await events_for(s.pool, s.dispute_id))[-1]["payload"]
    assert dr["gold_wrong"] is True and dr["reviewer_id"] is None and dr["correction_id"] is None
    o = await seed_dispute(env.pools, env.router, bucket=nb(), labeler=l,
                           dispute_kind="review_rejected")
    with pytest.raises(InvalidPayload):
        await env.admin.resolve(uuid.uuid4(), o.dispute_ref, key(), ResolveRequest(
            resolution=Resolution.APPROVE, gold_wrong=True))
    with pytest.raises(InvalidState):            # already resolved
        await env.admin.resolve(uuid.uuid4(), s.dispute_ref, key(), ResolveRequest(
            resolution=Resolution.APPROVE, gold_wrong=True))
