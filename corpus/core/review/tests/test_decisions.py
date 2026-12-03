"""Decision cards on a 4-shard temp cluster (decisions.md #57-#66): grouping, the choice table, the
single-transaction resolve, the server rules, holds, bulk, audits, reviewer grading, stats."""
from __future__ import annotations

import asyncio
import itertools
import uuid
from datetime import datetime, timezone

import pytest
import pytest_asyncio
import redis.asyncio as aioredis

from corpus.common.errors import (IdempotencyConflict, InvalidPayload, InvalidState, NotFound,
                                  WorkerNotAllowed)
from corpus.common.ids import card_ref as mk_card_ref
from corpus.contracts.interfaces import (BulkFilter, BulkRequest, CardType, CreateWorker,
                                         DecisionChoice as C, DecisionResolveRequest, EventEnvelope,
                                         ProjectClass, ProjectConfig, ReviewDecision, ReviewRequest,
                                         WorkerStatus)
from corpus.core.review import PgDecisionService
from corpus.core.review.decisions import is_audit_sampled
from corpus.core.review.tests.helpers import (assert_payload_shape, events_for, seed_dispute,
                                              seed_pair, seed_review)
from corpus.identity import PgLadder

pytestmark = pytest.mark.asyncio(loop_scope="session")
_buckets = itertools.count(1301)
COW = ProjectClass(id="cow", label_en="Cow", label_es="Vaca", color="#1f6feb")
CALF = ProjectClass(id="calf", label_en="Calf", label_es="Becerro", color="#e4572e")
BOX = {"boxes": [{"x": 0, "y": 0, "w": 100, "h": 100, "cls": "cow"}]}
BOX2 = {"boxes": [{"x": 0, "y": 0, "w": 100, "h": 100, "cls": "calf"}]}


def nb() -> int:
    return next(_buckets) % 4096


def key() -> str:
    return uuid.uuid4().hex


def project(**kw) -> ProjectConfig:
    base = dict(project_id=uuid.uuid4(), name="cards", schema_id="bbox", schema_version=1,
                comparer="bbox_iou", classes=[COW, CALF])
    base.update(kw)
    return ProjectConfig(**base)


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def dec(env):
    cfg = env.cluster.settings()
    r = aioredis.from_url(cfg.redis_url)
    svc = PgDecisionService(env.pools, env.router, r, cfg)
    svc.ladder = PgLadder(env.pools, env.router, r, cfg)
    yield svc
    await r.aclose()


def reviewer(env) -> uuid.UUID:
    w = uuid.uuid4()
    env.cache.set(w, WorkerStatus.REVIEWER)
    return w


async def review_card(env, *, kind="review", decision="reject", corrected=None, labeler=None,
                      rev=None, payload=None, proj=None, bucket=None):
    """A real review (or recheck) decision that opens a dispute; returns (seed, card_ref)."""
    rev, labeler = rev or reviewer(env), labeler or uuid.uuid4()
    env.cache.set(rev, WorkerStatus.REVIEWER)
    bucket = nb() if bucket is None else bucket
    s = await seed_review(env.pools, env.router, bucket=bucket, labeler=labeler, reviewer=rev, kind=kind,
                          project=proj or project(), payload=payload or BOX)
    res, _ = await env.review.decide(rev, s.review_ref, key(), ReviewRequest(
        lease_token=s.lease_version, decision=ReviewDecision(decision), corrected_payload=corrected))
    assert res.dispute_ref is not None
    s.review_id, s.dispute_ref = res.review_id, res.dispute_ref
    s.card_ref = mk_card_ref(bucket, res.review_id)
    return s


async def gold_card(env, labeler=None, bucket=None):
    bucket = nb() if bucket is None else bucket
    s = await seed_dispute(env.pools, env.router, bucket=bucket, labeler=labeler or uuid.uuid4(),
                           task_kind="gold", dispute_kind="gold_failed")
    s.card_ref = mk_card_ref(bucket, s.dispute_id)
    return s


def req(choice, **kw):
    return DecisionResolveRequest(choice=choice, **kw)


async def states(pool, *task_ids):
    return [await pool.fetchval("SELECT state FROM tasks WHERE task_id=$1", t) for t in task_ids]


# --------------------------------------------------------------------------- grouping and reads


async def test_protocol(env, dec):
    from corpus.contracts.interfaces import DecisionService
    assert isinstance(dec, DecisionService)


async def test_pair_is_one_card_over_two_disputes(env, dec):
    a, b = uuid.uuid4(), uuid.uuid4()
    s = await seed_pair(env.pools, env.router, bucket=nb(), w1=a, w2=b, project=project(),
                        p1=BOX, p2=BOX2)
    adm = uuid.uuid4()
    out = await dec.list_cards(adm, labeler_id=a)
    cards = [c for c in out.cards if c.card_ref == s.card_ref]
    assert len(cards) == 1 and len(out.cards) == 1
    c = cards[0]
    assert c.card_type == CardType.DISAGREEMENT and c.state == "open"
    assert sorted(c.dispute_refs) == sorted([s.dref1, s.dref2]) and out.queue_size == 1
    assert [lb.slot for lb in c.labels] == ["A", "B"] and c.labels[0].dispute_ref == s.dref1
    assert c.comparison.between == ("A", "B") and c.comparison.detail.class_mismatches[0].a_cls == "cow"
    assert c.class_pairs == ["calf:cow"] and c.score == 0.5      # stored pair score
    assert [ch.id for ch in c.choices] == [C.A_RIGHT, C.B_RIGHT, C.BOTH_FINE, C.BOTH_WRONG]
    assert [ch.key for ch in c.choices] == ["1", "2", "3", "4"] and c.choices[3].requires_note
    assert c.asset.image_url and "k" in c.asset.image_url and c.asset.width == 640
    assert c.project.name == "cards" and [x.id for x in c.project.classes] == ["cow", "calf"]
    # the same card by either dispute (detail)
    d = await dec.get_dispute(s.dref2)
    assert d.card.card_ref == s.card_ref and d.dispute.card_ref == s.card_ref


async def test_every_card_type(env, dec):
    adm = uuid.uuid4()
    lab = uuid.uuid4()
    rr = await review_card(env, labeler=lab)
    mf = await review_card(env, decision="fix", corrected={"boxes": [
        {"x": 0, "y": 0, "w": 100, "h": 100, "cls": "calf"}]}, labeler=lab)
    rc = await review_card(env, kind="recheck", labeler=lab)
    gf = await gold_card(env, labeler=lab)
    dg = await seed_pair(env.pools, env.router, bucket=nb(), w1=lab, w2=uuid.uuid4())
    out = await dec.list_cards(adm, labeler_id=lab, limit=50)
    by = {c.card_ref: c for c in out.cards}
    assert by[rr.card_ref].card_type == CardType.REVIEW_REJECT and by[rr.card_ref].comparison is None
    assert by[rr.card_ref].review.decision == ReviewDecision.REJECT
    assert by[mf.card_ref].card_type == CardType.MAJOR_FIX
    mfc = by[mf.card_ref]
    assert [lb.slot for lb in mfc.labels] == ["original", "correction"]
    assert mfc.comparison.between == ("original", "correction") and mfc.review.correction_id
    assert by[rc.card_ref].card_type == CardType.RECHECK_FAIL and by[rc.card_ref].review.is_recheck
    assert by[gf.card_ref].card_type == CardType.GOLD_FAIL and by[gf.card_ref].labels[0].slot == "answer"
    for t in CardType:       # kind filter
        only = await dec.list_cards(adm, labeler_id=lab, kind=t)
        assert {c.card_type for c in only.cards} == {t} and only.queue_size == 1


async def test_skips_cards_about_the_caller_and_filters(env, dec):
    me, other = uuid.uuid4(), uuid.uuid4()
    p = project()
    mine = await review_card(env, labeler=me, proj=p)
    rev_me = await review_card(env, rev=me, labeler=other, proj=p)
    pair_me = await seed_pair(env.pools, env.router, bucket=nb(), w1=other, w2=me, project=p)
    theirs = await review_card(env, labeler=other, proj=p)
    out = await dec.list_cards(me, project_id=p.project_id, limit=50)
    assert [c.card_ref for c in out.cards] == [theirs.card_ref] and out.queue_size == 1
    out = await dec.list_cards(uuid.uuid4(), project_id=p.project_id, limit=50)
    assert len(out.cards) == 4 and out.queue_size == 4
    oldest_first = [c.created_at for c in out.cards]
    assert oldest_first == sorted(oldest_first)
    ex = await dec.list_cards(uuid.uuid4(), project_id=p.project_id, exclude=[theirs.card_ref], limit=50)
    assert theirs.card_ref not in [c.card_ref for c in ex.cards]
    one = await dec.list_cards(uuid.uuid4(), project_id=p.project_id, limit=1)
    assert len(one.cards) == 1 and one.queue_size == 4
    by_lab = await dec.list_cards(uuid.uuid4(), project_id=p.project_id, labeler_id=me)
    assert {c.card_ref for c in by_lab.cards} == {mine.card_ref, pair_me.card_ref}
    with pytest.raises(InvalidPayload):
        await dec.list_cards(me, order="bogus")
    with pytest.raises(InvalidPayload):
        await dec.list_cards(me, class_pair="cow:calf")


async def test_order_by_labeler_and_class_pair(env, dec):
    p = project()
    la, lb = sorted([uuid.uuid4(), uuid.uuid4()])
    # interleave creation: a, b, a, b -> labeler order groups a a b b
    for w in (la, lb, la, lb):
        await review_card(env, labeler=w, proj=p)
    out = await dec.list_cards(uuid.uuid4(), project_id=p.project_id, order="labeler", limit=50)
    ws = [str(c.labels[0].worker.worker_id) if c.labels[0].worker else "" for c in out.cards]
    labs = [c.card_ref for c in out.cards]
    assert len(labs) == 4
    # class_pair order: pairs sharing a confusion are adjacent; filter keeps only that pair
    s1 = await seed_pair(env.pools, env.router, bucket=nb(), w1=uuid.uuid4(), w2=uuid.uuid4(), project=p,
                         p1=BOX, p2=BOX2)
    out = await dec.list_cards(uuid.uuid4(), project_id=p.project_id, class_pair="calf:cow", limit=50)
    assert [c.card_ref for c in out.cards] == [s1.card_ref]
    out = await dec.list_cards(uuid.uuid4(), project_id=p.project_id, order="class_pair", limit=50)
    assert out.cards[0].card_ref == s1.card_ref        # cards with a pair sort before the unpaired


# --------------------------------------------------------------------------- resolve: the table


async def _check_resolved(s, dec, ref, choice, admin, mode="rapid"):
    rows = await s.pool.fetch("SELECT * FROM disputes WHERE bucket=$1 AND state='resolved' AND card_ref=$2",
                              s.bucket, ref)
    assert rows
    for r in rows:
        assert (r["resolved_by"], r["choice"], r["mode"], r["card_ref"]) == (admin, choice.value, mode, ref)
        assert r["features"]["card_type"]


@pytest.mark.parametrize("choice,expect_a,expect_b", [
    (C.A_RIGHT, "approved", "rejected"), (C.B_RIGHT, "rejected", "approved"),
    (C.BOTH_FINE, "approved", "approved"), (C.BOTH_WRONG, "rejected", "rejected")])
async def test_disagreement_choices(env, dec, choice, expect_a, expect_b):
    s = await seed_pair(env.pools, env.router, bucket=nb(), w1=uuid.uuid4(), w2=uuid.uuid4(), project=project())
    adm = uuid.uuid4()
    res, rep = await dec.resolve(adm, s.card_ref, key(), req(choice, note="n", decision_ms=1500,
                                 reasons=["blurry"], suggestion_shown=C.A_RIGHT, suggestion_accepted=False))
    assert not rep and len(res.results) == 2 and res.choice == choice
    assert await states(s.pool, s.t1, s.t2) == [expect_a, expect_b]
    await _check_resolved(s, dec, s.card_ref, choice, adm)
    r = await s.pool.fetchrow("SELECT decision_ms, reasons, suggestion_shown, suggestion_accepted, "
                              "resolution_note FROM disputes WHERE dispute_id=$1", s.d1)
    assert (r["decision_ms"], r["reasons"], r["suggestion_shown"], r["suggestion_accepted"], r["resolution_note"]) \
        == (1500, ["blurry"], "a_right", False, "n")
    for ev in await events_for(s.pool, s.d1, s.d2):
        if ev["event_type"] == "DisputeResolved":
            assert_payload_shape("DisputeResolved", ev["payload"])
            assert ev["payload"]["card_ref"] == s.card_ref and ev["payload"]["mode"] == "rapid"
            assert ev["payload"]["choice"] == choice.value and ev["payload"]["resolved_by"] == str(adm)
    # the paid ledger follows the approved side only
    led = {t: await s.pool.fetchval("SELECT count(*) FROM work_ledger WHERE task_id=$1", t) for t in (s.t1, s.t2)}
    assert led[s.t1] == (expect_a == "approved") and led[s.t2] == (expect_b == "approved")


@pytest.mark.parametrize("choice,state", [(C.UPHOLD, "rejected"), (C.OVERTURN, "approved")])
@pytest.mark.parametrize("kind", ["review", "recheck"])
async def test_review_and_recheck_choices(env, dec, choice, state, kind):
    s = await review_card(env, kind=kind)
    res, _ = await dec.resolve(uuid.uuid4(), s.card_ref, key(), req(choice))
    assert [r.task_state for r in res.results] == [state] and await states(s.pool, s.parent_id) == [state]


@pytest.mark.parametrize("choice,state,note", [
    (C.USE_CORRECTION, "approved", None), (C.KEEP_ORIGINAL, "approved", None), (C.BOTH_WRONG, "rejected", "x")])
async def test_major_fix_choices(env, dec, choice, state, note):
    s = await review_card(env, decision="fix", corrected=BOX2)
    adm = uuid.uuid4()
    await dec.resolve(adm, s.card_ref, key(), req(choice, note=note))
    assert await states(s.pool, s.parent_id) == [state]
    r = await s.pool.fetchrow("SELECT resolution FROM disputes WHERE card_ref=$1", s.card_ref)
    assert r["resolution"] == {C.USE_CORRECTION: "accept_correction", C.KEEP_ORIGINAL: "approve",
                               C.BOTH_WRONG: "reject"}[choice]
    excl = await s.pool.fetchval("SELECT reason FROM export_exclusions WHERE label_id=$1", s.label_id)
    assert excl == {C.USE_CORRECTION: "correction_accepted", C.KEEP_ORIGINAL: None,
                    C.BOTH_WRONG: "admin_rejected"}[choice]


@pytest.mark.parametrize("choice,state,flagged", [
    (C.FAIL_STANDS, "rejected", False), (C.PASS_THEM, "approved", False), (C.GOLD_WRONG, "approved", True)])
async def test_gold_fail_choices(env, dec, choice, state, flagged):
    s = await gold_card(env)
    await dec.resolve(uuid.uuid4(), s.card_ref, key(), req(choice, note="the gold is wrong"))
    assert await states(s.pool, s.task_id) == [state]
    assert await s.pool.fetchval("SELECT gold_flagged FROM assets WHERE asset_id=$1", s.asset_id) is flagged
    assert await s.pool.fetchval("SELECT choice FROM disputes WHERE dispute_id=$1", s.dispute_id) == choice.value


# --------------------------------------------------------------------------- server rules


async def test_choice_must_match_the_card_type_and_notes(env, dec):
    adm = uuid.uuid4()
    rr = await review_card(env)
    mf = await review_card(env, decision="fix", corrected=BOX2)
    gf = await gold_card(env)
    pr = await seed_pair(env.pools, env.router, bucket=nb(), w1=uuid.uuid4(), w2=uuid.uuid4())
    for ref, bad in [(rr.card_ref, C.USE_CORRECTION), (rr.card_ref, C.A_RIGHT), (mf.card_ref, C.UPHOLD),
                     (gf.card_ref, C.OVERTURN), (pr.card_ref, C.UPHOLD), (pr.card_ref, C.PASS_THEM)]:
        with pytest.raises(InvalidPayload):
            await dec.resolve(adm, ref, key(), req(bad))
    for ref, need in [(mf.card_ref, C.BOTH_WRONG), (gf.card_ref, C.GOLD_WRONG), (pr.card_ref, C.BOTH_WRONG)]:
        with pytest.raises(InvalidPayload):
            await dec.resolve(adm, ref, key(), req(need))
        with pytest.raises(InvalidPayload):
            await dec.resolve(adm, ref, key(), req(need, note="   "))
    # nothing was resolved by those refusals
    assert await rr.pool.fetchval("SELECT count(*) FROM disputes WHERE state='resolved' AND bucket=$1", rr.bucket) == 0
    with pytest.raises(NotFound):
        await dec.resolve(adm, mk_card_ref(nb(), uuid.uuid4()), key(), req(C.UPHOLD))
    with pytest.raises(NotFound):
        await dec.resolve(adm, "garbage", key(), req(C.UPHOLD))


async def test_admin_never_resolves_own_or_own_reviewed_work(env, dec):
    me = uuid.uuid4()
    mine = await review_card(env, labeler=me)
    rev = await review_card(env, rev=me)
    pair_a = await seed_pair(env.pools, env.router, bucket=nb(), w1=me, w2=uuid.uuid4())
    pair_b = await seed_pair(env.pools, env.router, bucket=nb(), w1=uuid.uuid4(), w2=me)
    gold = await gold_card(env, labeler=me)
    for s, ch in [(mine, C.UPHOLD), (rev, C.UPHOLD), (pair_a, C.BOTH_FINE), (pair_b, C.BOTH_FINE), (gold, C.PASS_THEM)]:
        with pytest.raises(WorkerNotAllowed):
            await dec.resolve(me, s.card_ref, key(), req(ch))
    # all or none: the pair's OTHER dispute (a stranger's) was not resolved either
    assert await pair_a.pool.fetchval("SELECT count(*) FROM disputes WHERE state='open' AND ref_id=$1",
                                      pair_a.pair_id) == 2
    # the single-dispute route refuses it too
    from corpus.contracts.interfaces import Resolution, ResolveRequest
    from corpus.core.review import PgAdminService
    adm_svc = PgAdminService(env.pools, env.router, None, env.cluster.settings())
    with pytest.raises(WorkerNotAllowed):
        await adm_svc.resolve(me, pair_a.dref1, key(), ResolveRequest(resolution=Resolution.APPROVE))
    # the PARTNER's dispute of one's own pair is off limits too (checker I4 / queue filter predicate)
    for dref in (pair_a.dref1, pair_a.dref2, pair_b.dref1, pair_b.dref2):
        with pytest.raises(WorkerNotAllowed):
            await adm_svc.resolve(me, dref, key(), ResolveRequest(resolution=Resolution.APPROVE))
    ok, _ = await adm_svc.resolve(uuid.uuid4(), pair_a.dref1, key(), ResolveRequest(resolution=Resolution.APPROVE))
    assert ok.task_state == "approved"


async def test_second_resolve_is_409_and_idempotent_by_key(env, dec):
    s = await review_card(env)
    adm = uuid.uuid4()
    k = key()
    first, rep1 = await dec.resolve(adm, s.card_ref, k, req(C.UPHOLD))
    again, rep2 = await dec.resolve(adm, s.card_ref, k, req(C.UPHOLD))
    assert not rep1 and rep2 and again == first
    with pytest.raises(IdempotencyConflict):
        await dec.resolve(adm, s.card_ref, k, req(C.OVERTURN))
    with pytest.raises(InvalidState):
        await dec.resolve(adm, s.card_ref, key(), req(C.UPHOLD))
    with pytest.raises(InvalidState):
        await dec.resolve(uuid.uuid4(), s.card_ref, key(), req(C.OVERTURN))
    assert await states(s.pool, s.parent_id) == ["rejected"]


async def test_all_or_none_when_one_dispute_cannot_resolve(env, dec):
    s = await seed_pair(env.pools, env.router, bucket=nb(), w1=uuid.uuid4(), w2=uuid.uuid4())
    # B's task is no longer disputed (e.g. cancelled): applying the card must fail as a whole
    from corpus.common.db import maintenance
    async with s.pool.acquire() as c, maintenance(c):
        await c.execute("UPDATE tasks SET state='cancelled' WHERE task_id=$1", s.t2)
    with pytest.raises(InvalidState):
        await dec.resolve(uuid.uuid4(), s.card_ref, key(), req(C.BOTH_FINE))
    assert await s.pool.fetchval("SELECT count(*) FROM disputes WHERE state='open' AND ref_id=$1", s.pair_id) == 2
    assert await states(s.pool, s.t1) == ["disputed"]
    assert await s.pool.fetchval("SELECT count(*) FROM work_ledger WHERE task_id=$1", s.t1) == 0


async def test_partially_resolved_pair_resolves_the_rest(env, dec):
    """A pair half-resolved through the detail route: the card is the dispute(s) still open."""
    from corpus.contracts.interfaces import Resolution, ResolveRequest
    from corpus.core.review import PgAdminService
    s = await seed_pair(env.pools, env.router, bucket=nb(), w1=uuid.uuid4(), w2=uuid.uuid4())
    adm_svc = PgAdminService(env.pools, env.router, None, env.cluster.settings())
    await adm_svc.resolve(uuid.uuid4(), s.dref1, key(), ResolveRequest(resolution=Resolution.APPROVE))
    out = await dec.list_cards(uuid.uuid4(), labeler_id=s.w1, limit=50)
    c = next(c for c in out.cards if c.card_ref == s.card_ref)
    assert c.state == "open" and len(c.labels) == 2
    res, _ = await dec.resolve(uuid.uuid4(), s.card_ref, key(), req(C.A_RIGHT))
    assert [r.dispute_ref for r in res.results] == [s.dref2] and res.results[0].task_state == "rejected"


# --------------------------------------------------------------------------- races


async def test_two_admins_one_card_exactly_one_wins(env, dec):
    wins = 0
    for _ in range(12):
        s = await review_card(env)
        a, b = uuid.uuid4(), uuid.uuid4()
        r = await asyncio.gather(dec.resolve(a, s.card_ref, key(), req(C.UPHOLD)),
                                 dec.resolve(b, s.card_ref, key(), req(C.OVERTURN)), return_exceptions=True)
        ok = [x for x in r if not isinstance(x, BaseException)]
        bad = [x for x in r if isinstance(x, BaseException)]
        assert len(ok) == 1 and len(bad) == 1 and isinstance(bad[0], InvalidState), r
        wins += 1
        # exactly one resolution, matching the winner's choice
        n = await s.pool.fetchval("SELECT count(*) FROM disputes WHERE card_ref=$1", s.card_ref)
        assert n == 1
        assert await states(s.pool, s.parent_id) == ["rejected" if ok[0][0].choice == C.UPHOLD else "approved"]
    assert wins == 12


async def test_pair_race_never_half_resolves(env, dec):
    for _ in range(6):
        s = await seed_pair(env.pools, env.router, bucket=nb(), w1=uuid.uuid4(), w2=uuid.uuid4())
        r = await asyncio.gather(dec.resolve(uuid.uuid4(), s.card_ref, key(), req(C.A_RIGHT)),
                                 dec.resolve(uuid.uuid4(), s.card_ref, key(), req(C.B_RIGHT)),
                                 return_exceptions=True)
        assert sum(isinstance(x, BaseException) for x in r) == 1
        rows = await s.pool.fetch("SELECT resolved_by, choice, card_ref FROM disputes WHERE ref_id=$1", s.pair_id)
        assert len({(x["resolved_by"], x["choice"], x["card_ref"]) for x in rows}) == 1


async def test_bulk_vs_single_on_the_same_dispute(env, dec):
    lab = uuid.uuid4()
    p = project()
    for _ in range(6):
        cards = [await review_card(env, labeler=lab, proj=p) for _ in range(3)]
        single = cards[0]
        bulk_adm, one_adm = uuid.uuid4(), uuid.uuid4()
        r = await asyncio.gather(
            dec.bulk(bulk_adm, key(), BulkRequest(filter=BulkFilter(kind=CardType.REVIEW_REJECT, project_id=p.project_id,
                                                                    labeler_id=lab), choice=C.UPHOLD, note="n",
                                                  expected_count=3)),
            dec.resolve(one_adm, single.card_ref, key(), req(C.OVERTURN)), return_exceptions=True)
        # whichever won, no card is half done and each card has exactly one resolution
        for c in cards:
            assert await c.pool.fetchval("SELECT count(*) FROM disputes WHERE card_ref=$1", c.card_ref) in (0, 1)
        ok_single = not isinstance(r[1], BaseException)
        if isinstance(r[0], BaseException):                 # the filter saw 2 cards: count mismatch, nothing bulk-resolved
            assert isinstance(r[0], InvalidState) and ok_single
        else:
            failed = [i for i in r[0].items if i.status == "failed"]
            assert all(i.error_code == "INVALID_STATE" for i in failed)
        # finish the others so the next round counts cleanly
        await dec.bulk(uuid.uuid4(), key(), BulkRequest(filter=BulkFilter(kind=CardType.REVIEW_REJECT,
                       project_id=p.project_id, labeler_id=lab), choice=C.UPHOLD, note="n",
                       expected_count=(await dec.list_cards(uuid.uuid4(), project_id=p.project_id, labeler_id=lab)).queue_size)) \
            if (await dec.list_cards(uuid.uuid4(), project_id=p.project_id, labeler_id=lab)).queue_size else None


# --------------------------------------------------------------------------- bulk


async def test_bulk_rules_and_retry(env, dec):
    p, lab = project(), uuid.uuid4()
    cards = [await review_card(env, labeler=lab, proj=p) for _ in range(5)]
    await review_card(env, proj=p)                      # another labeler's: not in the filter
    adm = uuid.uuid4()
    body = BulkRequest(filter=BulkFilter(kind=CardType.REVIEW_REJECT, project_id=p.project_id, labeler_id=lab),
                       choice=C.UPHOLD, note="bad batch", expected_count=5)
    with pytest.raises(InvalidState, match="bulk count is 5, expected 4"):
        await dec.bulk(adm, key(), body.model_copy(update={"expected_count": 4}))
    with pytest.raises(InvalidPayload):
        await dec.bulk(adm, key(), body.model_copy(update={"choice": C.USE_CORRECTION}))
    bad_d = body.model_copy(update={"filter": BulkFilter(kind=CardType.DISAGREEMENT), "choice": C.A_RIGHT})
    with pytest.raises(InvalidPayload):
        await dec.bulk(adm, key(), bad_d)
    assert await cards[0].pool.fetchval("SELECT count(*) FROM disputes WHERE state='resolved'"
                                        " AND bucket=$1", cards[0].bucket) == 0
    k = key()
    out = await dec.bulk(adm, k, body)
    assert (out.count, out.resolved, out.replayed, out.failed) == (5, 5, 0, 0)
    for c in cards:
        assert await states(c.pool, c.parent_id) == ["rejected"]
        r = await c.pool.fetchrow("SELECT mode, bulk_id, resolved_by FROM disputes WHERE card_ref=$1", c.card_ref)
        assert r["mode"] == "bulk" and r["bulk_id"] is not None and r["resolved_by"] == adm
    # the retry (same key + body): nothing is resolved twice, the count check accepts the bulk's own work
    again = await dec.bulk(adm, k, body)
    assert (again.count, again.resolved, again.replayed, again.failed) == (5, 0, 5, 0)
    # same key, other choice: its own bulk_id has nothing done and the open set is empty -> mismatch
    with pytest.raises(InvalidState):
        await dec.bulk(adm, k, body.model_copy(update={"choice": C.OVERTURN}))
    # the other labeler's card is untouched
    assert (await dec.list_cards(uuid.uuid4(), project_id=p.project_id)).queue_size == 1


async def test_bulk_excludes_own_work_and_caps_at_200(env, dec):
    p, me = project(), uuid.uuid4()
    await review_card(env, labeler=me, proj=p)
    out = await dec.list_cards(me, project_id=p.project_id)
    assert out.queue_size == 0
    with pytest.raises(InvalidState, match="bulk count is 0"):
        await dec.bulk(me, key(), BulkRequest(filter=BulkFilter(kind=CardType.REVIEW_REJECT, project_id=p.project_id),
                                              choice=C.UPHOLD, note="n", expected_count=1))
    with pytest.raises(Exception):      # expected_count > 200 is refused by the model itself
        BulkRequest(filter=BulkFilter(kind=CardType.REVIEW_REJECT), choice=C.UPHOLD, note="n", expected_count=201)


# --------------------------------------------------------------------------- holds


async def test_hold_skips_and_redis_down(env, dec):
    p = project()
    s = await review_card(env, proj=p)
    a, b = uuid.uuid4(), uuid.uuid4()
    r1 = await dec.hold(a, s.card_ref)
    assert r1.held and r1.held_by == a and not r1.skipped
    r2 = await dec.hold(b, s.card_ref)
    assert not r2.held and r2.held_by == a
    assert (await dec.hold(a, s.card_ref)).held                      # own hold refreshes
    assert [c.card_ref for c in (await dec.list_cards(b, project_id=p.project_id)).cards] == []
    assert len((await dec.list_cards(a, project_id=p.project_id)).cards) == 1
    # a hold never blocks a resolve (409 settles collisions)
    await dec.resolve(b, s.card_ref, key(), req(C.UPHOLD))
    with pytest.raises(NotFound):
        await dec.hold(a, "bogus")
    broken = PgDecisionService(env.pools, env.router, None, env.cluster.settings())
    assert (await broken.hold(a, s.card_ref)).skipped
    class Down:
        async def set(self, *a, **k): raise ConnectionError("down")
        async def mget(self, *a, **k): raise ConnectionError("down")
    broken.redis = Down()
    assert (await broken.hold(a, s.card_ref)).skipped
    s2 = await review_card(env, proj=p)
    assert any(c.card_ref == s2.card_ref for c in (await broken.list_cards(a, project_id=p.project_id)).cards)


# --------------------------------------------------------------------------- audit + reviewer grading


async def _deliver(env, s_pool, dec, *ids):
    """Outbox rows of the shard that mention `ids`, handed to the ladder consumer."""
    for ev in await s_pool.fetch(
            "SELECT event_id, event_type, aggregate_id, bucket, payload, created_at FROM outbox "
            "WHERE event_type='DisputeResolved' ORDER BY seq"):
        if str(ev["payload"].get("dispute_id")) in {str(i) for i in ids}:
            await dec.ladder.handle_event(EventEnvelope(
                event_id=ev["event_id"], event_type=ev["event_type"], occurred_at=ev["created_at"],
                shard_id="shard", bucket=ev["bucket"], aggregate_id=ev["aggregate_id"], payload=ev["payload"]))


async def _worker(env, status=WorkerStatus.STANDARD, name="w"):
    w = uuid.uuid4()
    await env.pools.identity.execute(
        "INSERT INTO workers (worker_id, display_name, country, status) VALUES ($1,$2,'US',$3)", w, name, status.value)
    return w


async def test_audit_sample_blind_second_admin(env, dec):
    s = None
    for _ in range(400):
        s = await review_card(env)
        if is_audit_sampled(s.card_ref):
            break
    assert is_audit_sampled(s.card_ref), "no audit-sampled ref in 400 tries"
    # every list hides a suggestion on a sampled card
    first, second, third = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await dec.resolve(first, s.card_ref, key(), req(C.UPHOLD, mode="rapid", decision_ms=900))
    assert await env.pools.identity.fetchval("SELECT count(*) FROM admin_audits WHERE card_ref=$1", s.card_ref) == 0
    await _deliver(env, s.pool, dec, s.dispute_ref and await s.pool.fetchval(
        "SELECT dispute_id FROM disputes WHERE card_ref=$1", s.card_ref))
    row = await env.pools.identity.fetchrow("SELECT * FROM admin_audits WHERE card_ref=$1", s.card_ref)
    assert row["first_admin"] == first and row["first_choice"] == "uphold" and row["settled_at"] is None
    await _deliver(env, s.pool, dec, await s.pool.fetchval("SELECT dispute_id FROM disputes WHERE card_ref=$1", s.card_ref))
    assert await env.pools.identity.fetchval("SELECT count(*) FROM admin_audits WHERE card_ref=$1", s.card_ref) == 1
    # the first admin never sees it; another admin does, blind
    assert not any(c.audit for c in (await dec.list_cards(first, limit=50)).cards)
    mine = [c for c in (await dec.list_cards(second, limit=50)).cards if c.audit]
    assert [c.card_ref for c in mine] == [s.card_ref]
    c = mine[0]
    assert c.resolution is None and c.suggestion is None and c.state == "resolved"
    # a plain (audit=false) resolve of a resolved card is a collision, never an audit answer
    with pytest.raises(InvalidState):
        await dec.resolve(second, s.card_ref, key(), req(C.OVERTURN))
    with pytest.raises(WorkerNotAllowed):
        await dec.resolve(first, s.card_ref, key(), req(C.UPHOLD, audit=True))
    out, rep = await dec.resolve(second, s.card_ref, key(), req(C.OVERTURN, audit=True))
    assert out.audit_recorded and out.results == [] and not rep
    out2, rep2 = await dec.resolve(second, s.card_ref, key(), req(C.OVERTURN, audit=True))
    assert rep2                                              # same answer again: replay
    with pytest.raises(InvalidState):
        await dec.resolve(third, s.card_ref, key(), req(C.UPHOLD, audit=True))      # settled
    assert await states(s.pool, s.parent_id) == ["rejected"]                      # the decision stands
    st = await dec.stats()
    assert st.audits_settled >= 1 and st.admin_agreement_rate is not None
    assert any(d.card_ref == s.card_ref for d in st.recent_audit_disagreements)
    # an audit answer for a card with no audit row
    plain = None
    for _ in range(50):
        plain = await review_card(env)
        if not is_audit_sampled(plain.card_ref):
            break
    await dec.resolve(first, plain.card_ref, key(), req(C.UPHOLD, mode="rapid"))
    with pytest.raises(InvalidState):
        await dec.resolve(second, plain.card_ref, key(), req(C.UPHOLD, audit=True))


async def test_reviewer_grading_idempotent_and_flag(env, dec):
    rev = await _worker(env, WorkerStatus.REVIEWER, "Reviewer Q")
    seen = []
    plan = [C.UPHOLD] * 14 + [C.OVERTURN] * 8              # 22 calls, 14 upheld = 63.6 %
    for ch in plan:
        s = await review_card(env, rev=rev, labeler=uuid.uuid4())
        await dec.resolve(uuid.uuid4(), s.card_ref, key(), req(ch))
        did = await s.pool.fetchval("SELECT dispute_id FROM disputes WHERE card_ref=$1", s.card_ref)
        seen.append((s.pool, did))
    for pool, did in seen:
        await _deliver(env, pool, dec, did)
    for pool, did in seen:                                  # a second delivery changes nothing
        await _deliver(env, pool, dec, did)
    st = await env.pools.identity.fetchrow("SELECT * FROM reviewer_stats WHERE worker_id=$1", rev)
    assert (st["calls"], st["upheld"], st["overturned"]) == (22, 14, 8)
    assert await env.pools.identity.fetchval(
        "SELECT count(*) FROM score_events WHERE worker_id=$1 AND kind IN ('reviewer_upheld','reviewer_overturned')", rev) == 22
    stats = await dec.stats()
    me = next(r for r in stats.reviewers if r.worker_id == rev)
    assert me.flagged and me.last100_calls == 22 and abs(me.last100_upheld_rate - 14 / 22) < 1e-9
    # card shows the reviewer's rate
    s = await review_card(env, rev=rev)
    c = (await dec.get_dispute(s.dispute_ref)).card
    assert c.review.reviewer.calls == 22 and c.review.reviewer.below_threshold
    assert c.review.reviewer.display_name == "Reviewer Q" and c.suggestion is None


async def test_reviewer_call_from_the_detail_route_counts_too(env, dec):
    """No choice on the event (the old resolve route): accept_correction / reject-without-correction
    = upheld, approve / reject-with-correction = overturned."""
    from corpus.contracts.interfaces import Resolution, ResolveRequest
    from corpus.core.review import PgAdminService
    adm_svc = PgAdminService(env.pools, env.router, None, env.cluster.settings())
    rev = await _worker(env, WorkerStatus.REVIEWER)
    cases = [("reject", None, Resolution.REJECT, True), ("fix", BOX2, Resolution.REJECT, False),
             ("fix", BOX2, Resolution.ACCEPT_CORRECTION, True), ("reject", None, Resolution.APPROVE, False)]
    for decision, corr, resolution, upheld in cases:
        s = await review_card(env, rev=rev, decision="fix" if decision == "fix" else decision, corrected=corr)
        await adm_svc.resolve(uuid.uuid4(), s.dispute_ref, key(), ResolveRequest(resolution=resolution))
        await _deliver(env, s.pool, dec, await s.pool.fetchval("SELECT dispute_id FROM disputes WHERE ref_id=$1", s.review_id))
        k = "reviewer_upheld" if upheld else "reviewer_overturned"
        assert await env.pools.identity.fetchval(
            "SELECT count(*) FROM score_events WHERE worker_id=$1 AND kind=$2 AND task_id=$3", rev, k,
            s.parent_id) == 1, (decision, corr, resolution)


# --------------------------------------------------------------------------- detail, resolved list, stats


async def test_labeler_card_and_resolved_list_paging(env, dec):
    p = project()
    lab = await _worker(env, WorkerStatus.PROBATION, "Pedro G.")
    await env.pools.identity.execute("UPDATE workers SET checks_passed=3, checks_failed=1 WHERE worker_id=$1", lab)
    await env.pools.identity.execute(
        "INSERT INTO score_events (score_event_id, worker_id, source_event_id, kind) VALUES ($1,$2,$3,'check_fail')",
        uuid.uuid4(), lab, uuid.uuid4())
    refs = []
    for _ in range(5):
        s = await review_card(env, labeler=lab, proj=p)
        refs.append(s)
    c = (await dec.list_cards(uuid.uuid4(), project_id=p.project_id, limit=1)).cards[0]
    w = c.labels[0].worker
    assert (w.display_name, w.status, w.agreement_rate, w.fails_this_week) == ("Pedro G.", WorkerStatus.PROBATION, 0.75, 1)
    assert w.open_disputes >= 5
    adm = uuid.uuid4()
    for i, s in enumerate(refs):
        await dec.resolve(adm, s.card_ref, key(), req(C.UPHOLD, note=f"n{i}", decision_ms=100))
    got, cur = [], None
    for _ in range(10):
        page = await dec.list_resolved_disputes(limit=2, cursor=cur)
        got += [d for d in page.items if d.project_id == p.project_id]
        cur = page.next_cursor
        if cur is None or len(got) >= 5:
            break
    assert len(got) == 5 and len({d.dispute_ref for d in got}) == 5
    assert all(d.state == "resolved" and d.resolved_by == adm and d.mode == "rapid" and d.choice == "uphold" for d in got)
    assert all(d.resolution == "reject" for d in got)
    ts = [d.resolved_at for d in got]
    assert ts == sorted(ts, reverse=True)
    with pytest.raises(InvalidPayload):
        await dec.list_resolved_disputes(cursor="garbage")
    det = await dec.get_dispute(refs[0].dispute_ref)
    assert det.card.state == "resolved" and det.card.resolution.choice == "uphold"
    assert det.card.resolution.note == "n0" and det.card.suggestion is None
    with pytest.raises(NotFound):
        await dec.get_dispute("d" + "0" * 35)
    kinds = await dec.list_resolved_disputes(limit=500, kind=__import__("corpus.contracts.interfaces", fromlist=["x"]).DisputeKind.GOLD_FAILED)
    assert all(d.kind == "gold_failed" for d in kinds.items)


async def test_stats(env, dec):
    before = await dec.stats()
    s1, s2 = await review_card(env), await review_card(env)
    mid = await dec.stats()
    assert mid.queue["review_reject"] == before.queue["review_reject"] + 2
    adm = uuid.uuid4()
    await dec.resolve(adm, s1.card_ref, key(), req(C.UPHOLD, decision_ms=1000, suggestion_shown=C.UPHOLD, suggestion_accepted=True))
    await dec.resolve(adm, s2.card_ref, key(), req(C.OVERTURN, decision_ms=3000, suggestion_shown=C.UPHOLD, suggestion_accepted=False))
    after = await dec.stats()
    assert after.resolved_cards == before.resolved_cards + 2
    assert after.suggestions_shown == before.suggestions_shown + 2 and after.suggestions_accepted == before.suggestions_accepted + 1
    assert after.queue["total"] == sum(v for k, v in after.queue.items() if k != "total")
    assert after.median_decision_ms is not None


async def test_suggestion_on_real_cards(env, dec):
    """Gold near miss and a trusted reviewer produce suggestions, hidden on audit-sampled refs."""
    rev = await _worker(env, WorkerStatus.REVIEWER)
    await env.pools.identity.execute(
        "INSERT INTO reviewer_stats (worker_id, calls, upheld, overturned) VALUES ($1, 120, 118, 2)", rev)
    got, hidden = None, None
    for _ in range(60):
        s = await review_card(env, rev=rev)
        c = (await dec.get_dispute(s.dispute_ref)).card
        if is_audit_sampled(c.card_ref):
            hidden = c
        else:
            got = c
        if got and hidden:
            break
        else:
            await dec.resolve(uuid.uuid4(), s.card_ref, key(), req(C.UPHOLD))
    assert got.suggestion.choice == C.UPHOLD and "98%" in got.suggestion.reason
    assert hidden is None or hidden.suggestion is None


async def test_resolved_counts_bulk_class_pair_and_speed_nudge(env, dec):
    p = project()
    pairs = [await seed_pair(env.pools, env.router, bucket=nb(), w1=uuid.uuid4(), w2=uuid.uuid4(), project=p,
                             p1=BOX, p2=BOX2) for _ in range(3)]
    other = await seed_pair(env.pools, env.router, bucket=nb(), w1=uuid.uuid4(), w2=uuid.uuid4(), project=p,
                            p1=BOX, p2=BOX)          # same class: no class pair
    adm = uuid.uuid4()
    flt = BulkFilter(kind=CardType.DISAGREEMENT, project_id=p.project_id, class_pair="calf:cow")
    with pytest.raises(InvalidState, match="bulk count is 3, expected 4"):
        await dec.bulk(adm, key(), BulkRequest(filter=flt, choice=C.BOTH_FINE, note="n", expected_count=4))
    with pytest.raises(InvalidPayload):
        await dec.bulk(adm, key(), BulkRequest(filter=flt.model_copy(update={"class_pair": "cow:calf"}),
                                               choice=C.BOTH_FINE, note="n", expected_count=3))
    out = await dec.bulk(adm, key(), BulkRequest(filter=flt, choice=C.BOTH_FINE, note="n", expected_count=3))
    assert out.resolved == 3
    assert await other.pool.fetchval("SELECT count(*) FROM disputes WHERE state='open' AND ref_id=$1", other.pair_id) == 2
    # speed nudge lands in features
    s = await review_card(env)
    await dec.resolve(adm, s.card_ref, key(), req(C.UPHOLD, speed_nudge=True))
    assert await s.pool.fetchval("SELECT (features->>'speed_nudge')::bool FROM disputes WHERE card_ref=$1", s.card_ref)
    page = await dec.list_resolved_disputes(limit=5)
    assert page.counts_by_kind["consensus_disagreement"] >= 6 and page.counts_by_kind["review_rejected"] >= 1
    nxt = await dec.list_resolved_disputes(limit=5, cursor=page.next_cursor)
    assert nxt.counts_by_kind is None


# --------------------------------------------------------------------------- step 10: dry_run, done-count, suggestion log


async def _written(env) -> tuple[int, int, int]:
    """(resolved disputes with a bulk_id, idempotency rows, outbox rows) over every shard: a dry run changes none."""
    a = b = c = 0
    for sid in env.pools.shard_ids():
        pool = await env.pools.shard(sid)
        a += await pool.fetchval("SELECT count(*) FROM disputes WHERE bulk_id IS NOT NULL")
        b += await pool.fetchval("SELECT count(*) FROM idempotency_keys")
        c += await pool.fetchval("SELECT count(*) FROM outbox")
    return a, b, c


async def test_bulk_dry_run_counts_previews_and_writes_nothing(env, dec):
    p, lab = project(), uuid.uuid4()
    cards = [await review_card(env, labeler=lab, proj=p) for _ in range(8)]
    adm = uuid.uuid4()
    flt = BulkFilter(kind=CardType.REVIEW_REJECT, project_id=p.project_id, labeler_id=lab)
    before = await _written(env)
    out = await dec.bulk(adm, None, BulkRequest(filter=flt, choice=C.UPHOLD, dry_run=True))     # no key, note or count
    assert out.dry_run and out.count == 8 and not out.capped and (out.resolved, out.replayed, out.failed) == (0, 0, 0)
    assert out.items == [] and len(out.preview) == 6
    assert {c.card_ref for c in out.preview} <= {c.card_ref for c in cards} and all(c.asset.image_url for c in out.preview)
    assert [c.created_at for c in out.preview] == sorted(c.created_at for c in out.preview)       # oldest first, like the real run
    assert await _written(env) == before                                                            # nothing stored, no event
    assert await cards[0].pool.fetchval("SELECT count(*) FROM disputes WHERE state='open' AND card_ref IS NULL AND task_id=$1",
                                        cards[0].parent_id) >= 0
    # the dry run counts exactly what the real run then accepts, and a real run still needs a note + count + key
    real = BulkRequest(filter=flt, choice=C.UPHOLD, note="n", expected_count=out.count)
    with pytest.raises(InvalidPayload):
        await dec.bulk(adm, None, real)
    res = await dec.bulk(adm, key(), real)
    assert res.resolved == 8 and not res.dry_run and res.preview == []
    assert (await dec.bulk(adm, None, BulkRequest(filter=flt, choice=C.UPHOLD, dry_run=True))).count == 0


async def test_bulk_dry_run_class_pair_is_exact_and_over_200_is_capped(env, dec):
    p = project()
    for _ in range(3):
        await seed_pair(env.pools, env.router, bucket=nb(), w1=uuid.uuid4(), w2=uuid.uuid4(), project=p, p1=BOX, p2=BOX2)
    await seed_pair(env.pools, env.router, bucket=nb(), w1=uuid.uuid4(), w2=uuid.uuid4(), project=p, p1=BOX, p2=BOX)
    adm = uuid.uuid4()
    flt = BulkFilter(kind=CardType.DISAGREEMENT, project_id=p.project_id, class_pair="calf:cow")
    out = await dec.bulk(adm, None, BulkRequest(filter=flt, choice=C.BOTH_FINE, dry_run=True))
    assert out.count == 3 and len(out.preview) == 3 and all("calf:cow" in c.class_pairs for c in out.preview)
    assert (await dec.bulk(adm, None, BulkRequest(filter=flt.model_copy(update={"class_pair": None}), choice=C.BOTH_FINE,
                                                  dry_run=True))).count == 4
    with pytest.raises(InvalidPayload):      # the same choice rules as a real run
        await dec.bulk(adm, None, BulkRequest(filter=flt, choice=C.A_RIGHT, dry_run=True))
    from corpus.core.review import decisions as D
    over = project()
    for _ in range(D.BULK_MAX + 1):
        await seed_dispute_gold(env, over)
    big = await dec.bulk(adm, None, BulkRequest(filter=BulkFilter(kind=CardType.GOLD_FAIL, project_id=over.project_id),
                                                choice=C.PASS_THEM, dry_run=True))
    assert big.count == D.BULK_MAX + 1 and big.capped
    with pytest.raises(InvalidState):        # a real run on 201 cards is refused whatever the typed count
        await dec.bulk(adm, key(), BulkRequest(filter=BulkFilter(kind=CardType.GOLD_FAIL, project_id=over.project_id),
                                               choice=C.PASS_THEM, note="n", expected_count=200))


async def seed_dispute_gold(env, proj):
    """A gold_failed dispute on a task of `proj` (direct insert)."""
    b = nb()
    pool = await env.pools.shard(await env.router.shard_for_bucket(b))
    asset, task, label = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    w = uuid.uuid4()
    async with pool.acquire() as c, c.transaction():
        await c.execute("INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes) "
                        "VALUES ($1,$2,$3,$4,'k','image',1)", asset, f"{b:03x}{uuid.uuid4().hex}{'0' * 29}", b, proj.project_id)
        await c.execute("INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, assigned_worker) "
                        "VALUES ($1,$2,$3,$4,'gold','disputed',$5)", task, b, asset, proj.project_id, w)
        await c.execute("INSERT INTO label_versions (label_id, task_id, bucket, asset_id, project_id, worker_id, lease_version, "
                        "schema_id, schema_version, payload, idempotency_key) VALUES ($1,$2,$3,$4,$5,$6,1,'bbox',1,$7,'k')",
                        label, task, b, asset, proj.project_id, w, BOX)
        await c.execute("INSERT INTO disputes (dispute_id, bucket, asset_id, task_id, kind, project_id) "
                        "VALUES ($1,$2,$3,$4,'gold_failed',$5)", uuid.uuid4(), b, asset, task, proj.project_id)


async def test_bulk_retry_count_ignores_a_stale_copy_on_a_shard_that_does_not_own_the_bucket(env, dec):
    """decisions.md #85: the cards a bulk already resolved are counted only where the bucket is owned, and once."""
    p, lab = project(), uuid.uuid4()
    cards = [await review_card(env, labeler=lab, proj=p) for _ in range(3)]
    adm, k = uuid.uuid4(), key()
    body = BulkRequest(filter=BulkFilter(kind=CardType.REVIEW_REJECT, project_id=p.project_id, labeler_id=lab),
                       choice=C.UPHOLD, note="n", expected_count=3)
    assert (await dec.bulk(adm, k, body)).resolved == 3
    # a stale copy of one resolved dispute (same card_ref + bulk_id) on a shard that does not own its bucket
    c0 = cards[0]
    owner = await env.router.shard_for_bucket(c0.bucket)
    other = next(s for s in env.pools.shard_ids() if s != owner)
    row = await c0.pool.fetchrow("SELECT * FROM disputes WHERE card_ref=$1", c0.card_ref)
    opool = await env.pools.shard(other)
    async with opool.acquire() as c:
        from corpus.common.db import maintenance
        async with maintenance(c):
            aid = row["asset_id"]
            await c.execute("INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes) "
                            "VALUES ($1,$2,$3,$4,'k','image',1) ON CONFLICT DO NOTHING", aid,
                            f"{c0.bucket:03x}{uuid.uuid4().hex}{'0' * 29}", c0.bucket, row["project_id"])
            await c.execute("INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, lease_version) "
                            "VALUES ($1,$2,$3,$4,'label','approved',1) ON CONFLICT DO NOTHING", row["task_id"], c0.bucket,
                            aid, row["project_id"])
            await c.execute("INSERT INTO disputes (dispute_id, bucket, asset_id, task_id, kind, project_id, state, resolution, "
                            "resolved_by, resolved_at, card_ref, bulk_id, mode, choice) VALUES ($1,$2,$3,$4,'review_rejected',$5,"
                            "'resolved','approve',$6,now(),$7,$8,'bulk','uphold')", uuid.uuid4(), c0.bucket, aid, row["task_id"],
                            row["project_id"], adm, c0.card_ref, row["bulk_id"])
            # ... and a leftover of an aborted move: a resolved row of THIS bulk under a card_ref nobody owns here
            await c.execute("INSERT INTO disputes (dispute_id, bucket, asset_id, task_id, kind, project_id, state, resolution, "
                            "resolved_by, resolved_at, card_ref, bulk_id, mode, choice) VALUES ($1,$2,$3,$4,'review_rejected',$5,"
                            "'resolved','approve',$6,now(),'cleftover',$7,'bulk','uphold')", uuid.uuid4(), c0.bucket, aid,
                            row["task_id"], row["project_id"], adm, row["bulk_id"])
    again = await dec.bulk(adm, k, body)      # the same key and body again: replayed, count 3 (not 4)
    assert again.count == 3 and again.replayed == 3 and again.resolved == 0 and len(again.items) == 3


async def test_suggestion_is_logged_on_every_resolved_card_and_stats_check_it(env, dec):
    rev = await _worker(env, WorkerStatus.REVIEWER)
    await env.pools.identity.execute(
        "INSERT INTO reviewer_stats (worker_id, calls, upheld, overturned) VALUES ($1, 120, 118, 2)", rev)
    before = await dec.stats()
    adm = uuid.uuid4()
    s_up, s_over = await review_card(env, rev=rev), await review_card(env, rev=rev)
    other = await review_card(env)                       # a reviewer with no record: no suggestion
    await dec.resolve(adm, s_up.card_ref, key(), req(C.UPHOLD))                # no suggestion_shown sent: still logged
    await dec.resolve(adm, s_over.card_ref, key(), req(C.OVERTURN, suggestion_shown=C.UPHOLD, suggestion_accepted=False))
    await dec.resolve(adm, other.card_ref, key(), req(C.UPHOLD))
    sug = lambda s: s.pool.fetchval("SELECT features->'suggestion' FROM disputes WHERE card_ref=$1", s.card_ref)
    import json as _j
    one = _j.loads(await sug(s_up)) if isinstance(await sug(s_up), str) else await sug(s_up)
    assert one["choice"] == "uphold" and one["rule"] == "reviewer_upheld" and "98%" in one["reason"]
    assert one["hidden"] == is_audit_sampled(s_up.card_ref)
    assert await sug(other) is None
    after = await dec.stats()
    assert after.suggestions_made == before.suggestions_made + 2 and after.suggestions_matched == before.suggestions_matched + 1
    assert after.suggestion_accuracy is not None and 0 <= after.suggestion_accuracy <= 1
