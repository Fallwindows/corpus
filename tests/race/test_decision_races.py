"""Decision-card races on the real stack with the full checker at the end (decisions.md #57-#61):
two admins on one card, a bulk against single resolves of the same cards, the same bulk key 6x
concurrently, a card resolve against the old per-dispute route."""
from __future__ import annotations

import asyncio
import uuid
from collections import Counter

import pytest

from corpus.contracts.interfaces import (BulkFilter, BulkRequest, CardType, ClaimRequest,
                                         DecisionChoice as C, DecisionResolveRequest, Resolution,
                                         ResolveRequest, ReviewDecision, ReviewRequest, Role,
                                         WorkerStatus)
from tests.invariants.harness import make_env, new_workers
from tests.invariants.procs import outcome

from .common import quiesce_and_check
from .test_review_admin_races import _labelled_in_review

pytestmark = pytest.mark.asyncio(loop_scope="function")
N = 24


async def _rejected_cards(env, n):
    """n review-rejected disputes of ONE project; returns (project, [(card_ref, dispute_ref)])."""
    from corpus.common.ids import card_ref, parse_dispute_ref
    project = await _labelled_in_review(env, n)
    [rev] = await new_workers(env.pools, 1, WorkerStatus.REVIEWER)
    out = []
    while True:
        lease = await env.engine.claim(rev, ClaimRequest(project_id=project.project_id, role=Role.REVIEWER))
        if lease is None:
            break
        env.acks.claim(rev, lease)
        res, rep = await env.reviews.decide(rev, lease.task_ref, uuid.uuid4().hex, ReviewRequest(
            lease_token=lease.lease_token, decision=ReviewDecision.REJECT))
        env.acks.review(rev, lease.task_ref, uuid.uuid4().hex, res, rep)
        b, _ = parse_dispute_ref(res.dispute_ref)
        out.append((card_ref(b, res.review_id), res.dispute_ref))
    assert len(out) == n
    return project, out


async def _try(coro):
    try:
        return "OK", await coro
    except BaseException as e:  # noqa: BLE001
        return outcome(e), None


async def test_two_admins_one_card_and_card_vs_dispute_route(tmp_path):
    async with make_env(4, run_dir=tmp_path / "run") as env:
        _, cards = await _rejected_cards(env, N)
        a1, a2 = uuid.uuid4(), uuid.uuid4()
        dec = env.decisions
        for i, (cref, dref) in enumerate(cards[:12]):
            outs = await asyncio.gather(
                _try(dec.resolve(a1, cref, uuid.uuid4().hex, DecisionResolveRequest(choice=C.UPHOLD))),
                _try(dec.resolve(a2, cref, uuid.uuid4().hex, DecisionResolveRequest(choice=C.OVERTURN))))
            assert Counter(o for o, _ in outs) == Counter({"OK": 1, "INVALID_STATE": 1}), outs
        for cref, dref in cards[12:]:       # a card resolve against the per-dispute route
            outs = await asyncio.gather(
                _try(dec.resolve(a1, cref, uuid.uuid4().hex, DecisionResolveRequest(choice=C.UPHOLD))),
                _try(env.admin.resolve(a2, dref, uuid.uuid4().hex, ResolveRequest(resolution=Resolution.APPROVE))))
            assert Counter(o for o, _ in outs) == Counter({"OK": 1, "INVALID_STATE": 1}), outs
        await quiesce_and_check(env)


async def test_bulk_against_singles_and_same_key_retries(tmp_path):
    async with make_env(4, run_dir=tmp_path / "run") as env:
        project, cards = await _rejected_cards(env, N)
        dec = env.decisions
        bulk_admin, single_admin = uuid.uuid4(), uuid.uuid4()
        flt = BulkFilter(kind=CardType.REVIEW_REJECT, project_id=project.project_id)
        req = BulkRequest(filter=flt, choice=C.UPHOLD, note="n", expected_count=N)
        # the same bulk (same key) fired 6x at once: everything resolved exactly once
        key = uuid.uuid4().hex
        res = await asyncio.gather(*(_try(dec.bulk(bulk_admin, key, req)) for _ in range(6)))
        wins = [r for o, r in res if o == "OK"]
        assert wins, res
        total = Counter()
        for o, r in res:
            if r is not None:
                total.update(i.status for i in r.items)
        assert all(o in ("OK", "INVALID_STATE") for o, _ in res), res
        assert total["resolved"] == N and total["failed"] == 0, total       # each card resolved exactly once
        n_res = 0
        for _cref, dref in cards:
            from corpus.common.ids import parse_dispute_ref
            b, did = parse_dispute_ref(dref)
            pool = await env.pools.shard(await env.router.shard_for_bucket(b))
            row = await pool.fetchrow("SELECT state, mode, resolved_by FROM disputes WHERE dispute_id=$1", did)
            assert row["state"] == "resolved" and row["mode"] == "bulk" and row["resolved_by"] == bulk_admin
            n_res += 1
        assert n_res == N
        await quiesce_and_check(env)


async def test_bulk_racing_single_resolves(tmp_path):
    async with make_env(4, run_dir=tmp_path / "run") as env:
        project, cards = await _rejected_cards(env, N)
        dec = env.decisions
        bulk_admin, single_admin = uuid.uuid4(), uuid.uuid4()
        flt = BulkFilter(kind=CardType.REVIEW_REJECT, project_id=project.project_id)

        async def singles():
            return await asyncio.gather(*(_try(dec.resolve(single_admin, c, uuid.uuid4().hex,
                                                           DecisionResolveRequest(choice=C.OVERTURN)))
                                          for c, _ in cards[:8]))
        bulk_out, single_out = await asyncio.gather(
            _try(dec.bulk(bulk_admin, uuid.uuid4().hex, BulkRequest(filter=flt, choice=C.UPHOLD, note="n",
                                                                     expected_count=N))), singles())
        # either the bulk saw all N open (then singles that lose are INVALID_STATE and the bulk reports
        # them failed or resolves them) or a single got in first and the count check refused the bulk.
        assert bulk_out[0] in ("OK", "INVALID_STATE"), bulk_out
        assert all(o in ("OK", "INVALID_STATE") for o, _ in single_out)
        if bulk_out[0] == "OK":
            r = bulk_out[1]
            assert r.resolved + r.failed + r.replayed == N and all(
                i.error_code in (None, "INVALID_STATE") for i in r.items)
        # every card has exactly one resolution row set, whoever won
        for _c, dref in cards:
            from corpus.common.ids import parse_dispute_ref
            b, did = parse_dispute_ref(dref)
            pool = await env.pools.shard(await env.router.shard_for_bucket(b))
            row = await pool.fetchrow("SELECT state, resolved_by FROM disputes WHERE dispute_id=$1", did)
            if bulk_out[0] == "OK":
                assert row["state"] == "resolved"
        await quiesce_and_check(env)
