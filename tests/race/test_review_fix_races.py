"""Review fix races (decisions.md #52): fix against lease expiry and the sweeper, same-key fix
replays, preview-fix during a concurrent decide, and admins racing accept_correction against a
plain resolution. Every scenario ends with the full invariant checker."""
from __future__ import annotations

import asyncio
import uuid
from collections import Counter

import pytest

from corpus.contracts.interfaces import (ClaimRequest, PreviewFixRequest, Resolution,
                                         ResolveRequest, ReviewDecision, ReviewRequest, Role,
                                         WorkerStatus)
from tests.invariants.harness import (expire_leases, make_env, new_workers, owner_pool, sweep_all)
from tests.invariants.procs import outcome

from .common import quiesce_and_check
from .test_review_admin_races import _labelled_in_review

pytestmark = pytest.mark.asyncio(loop_scope="function")
N = 12
MINOR, MAJOR = {"text": "x"}, {"text": "a different answer"}   # original label is {"text": "x"}


def _tid(ref: str) -> uuid.UUID:
    return uuid.UUID(hex=ref[4:])


async def _fix(env, r, ref, tok, corrected, key=None):
    key = key or str(uuid.uuid4())
    try:
        res, rep = await env.reviews.decide(r, ref, key, ReviewRequest(
            lease_token=tok, decision=ReviewDecision.FIX, corrected_payload=corrected))
    except BaseException as e:  # noqa: BLE001
        return outcome(e), None
    env.acks.review(r, ref, key, res, rep)
    return ("REPLAY" if rep else "OK"), res


async def _corrections(env, ref) -> int:
    pool = await owner_pool(env, env.router, int(ref[1:4], 16))
    return await pool.fetchval(
        "SELECT count(*) FROM label_corrections c JOIN reviews r ON r.review_id = c.review_id "
        "WHERE r.review_task_id = $1", _tid(ref))


async def _claim_review(env, r, project):
    lease = await env.engine.claim(r, ClaimRequest(project_id=project.project_id, role=Role.REVIEWER))
    if lease is not None:
        env.acks.claim(r, lease)
    return lease


async def test_fix_against_lease_expiry_and_the_sweeper(tmp_path):
    """(1) An expired lease raced by the sweeper: the fix never commits (LEASE_EXPIRED if it
    locks first, INVALID_STATE once swept) and writes no correction. (2) The swept task re-claimed
    by B: A's stale fix and B's fix race; exactly B's review and correction exist."""
    async with make_env(4, run_dir=tmp_path / "run") as env:
        revs = await new_workers(env.pools, 2 * N, WorkerStatus.REVIEWER)
        stats = Counter()
        for i in range(N):
            project = await _labelled_in_review(env, 1)
            a, b = revs[2 * i], revs[2 * i + 1]
            la = await _claim_review(env, a, project)
            assert la is not None
            await expire_leases(env.pools, [_tid(la.task_ref)])
            (oa, _), _ = await asyncio.gather(
                _fix(env, a, la.task_ref, la.lease_token, MAJOR if i % 2 else MINOR),
                sweep_all(env))
            assert oa in ("LEASE_EXPIRED", "INVALID_STATE"), oa
            stats[oa] += 1
            assert await _corrections(env, la.task_ref) == 0
            await sweep_all(env)
            lb = await _claim_review(env, b, project)
            assert lb is not None and lb.task_ref == la.task_ref
            (oa2, _), (ob, resb) = await asyncio.gather(
                _fix(env, a, la.task_ref, la.lease_token, MAJOR),
                _fix(env, b, lb.task_ref, lb.lease_token, MINOR if i % 2 else MAJOR))
            assert oa2 in ("LEASE_MISMATCH", "INVALID_STATE", "LEASE_EXPIRED") and ob == "OK", (oa2, ob)
            assert await _corrections(env, la.task_ref) == 1
            pool = await owner_pool(env, env.router, int(la.task_ref[1:4], 16))
            rows = await pool.fetch("SELECT reviewer_id, outcome FROM reviews WHERE review_task_id=$1",
                                    _tid(la.task_ref))
            assert [(x["reviewer_id"], x["outcome"]) for x in rows] == \
                [(b, "approve" if i % 2 else "reject")]
            assert resb.severity == ("minor" if i % 2 else "major")
        print("fix vs sweeper outcomes:", dict(stats))
        await quiesce_and_check(env)


async def test_fix_same_key_replay_concurrent(tmp_path):
    """One reviewer retries the same fix 8x concurrently: one OK, 7 identical REPLAYs, one review
    and one correction. The same key with another correction is IDEMPOTENCY_CONFLICT."""
    async with make_env(4, run_dir=tmp_path / "run") as env:
        project = await _labelled_in_review(env, N)
        [rev] = await new_workers(env.pools, 1, WorkerStatus.REVIEWER)
        for i in range(N):
            lease = await _claim_review(env, rev, project)
            assert lease is not None
            key = f"fix-{lease.task_ref}"
            corrected = MAJOR if i % 3 == 0 else MINOR
            outs = await asyncio.gather(*(_fix(env, rev, lease.task_ref, lease.lease_token,
                                               corrected, key=key) for _ in range(8)))
            assert Counter(o for o, _ in outs) == Counter({"OK": 1, "REPLAY": 7}), outs
            assert len({r.model_dump_json() for _, r in outs}) == 1
            o, _ = await _fix(env, rev, lease.task_ref, lease.lease_token,
                              MINOR if corrected is MAJOR else MAJOR, key=key)
            assert o == "IDEMPOTENCY_CONFLICT", o
            assert await _corrections(env, lease.task_ref) == 1
        await quiesce_and_check(env)


async def test_preview_fix_during_concurrent_decide(tmp_path):
    """preview-fix racing decide(fix) on the same lease: it either scores exactly what decide
    scored (read before the commit) or sees the task decided (INVALID_STATE); never another
    severity, and never a write."""
    async with make_env(4, run_dir=tmp_path / "run") as env:
        project = await _labelled_in_review(env, N)
        [rev] = await new_workers(env.pools, 1, WorkerStatus.REVIEWER)
        seen = Counter()
        for i in range(N):
            lease = await _claim_review(env, rev, project)
            assert lease is not None
            corrected = MAJOR if i % 2 else MINOR

            async def preview(delay):
                await asyncio.sleep(delay)            # spread over the decide transaction
                try:
                    return "OK", await env.reviews.preview_fix(rev, lease.task_ref, PreviewFixRequest(
                        lease_token=lease.lease_token, corrected_payload=corrected))
                except BaseException as e:  # noqa: BLE001
                    return outcome(e), None

            results = await asyncio.gather(
                _fix(env, rev, lease.task_ref, lease.lease_token, corrected),
                *(preview(k * 0.004) for k in range(8)))
            (od, res), previews = results[0], results[1:]
            assert od == "OK"
            for o, pv in previews:
                seen[o] += 1
                assert o in ("OK", "INVALID_STATE"), o
                if o == "OK":
                    assert (pv.severity, pv.score) == (res.severity, res.score)
            assert await _corrections(env, lease.task_ref) == 1
        print("preview outcomes:", dict(seen))
        assert seen["OK"] > 0
        await quiesce_and_check(env)


async def test_admins_race_accept_correction_against_reject(tmp_path):
    """Major fixes → disputes with corrections. Two admins: accept_correction vs reject (or vs
    approve) concurrently → exactly one OK; the ledger and exports stay consistent (checker)."""
    async with make_env(4, run_dir=tmp_path / "run") as env:
        project = await _labelled_in_review(env, N)
        [rev] = await new_workers(env.pools, 1, WorkerStatus.REVIEWER)
        drefs = []
        while True:
            lease = await _claim_review(env, rev, project)
            if lease is None:
                break
            o, res = await _fix(env, rev, lease.task_ref, lease.lease_token, MAJOR)
            assert o == "OK" and res.severity == "major" and res.dispute_ref
            drefs.append(res.dispute_ref)
        assert len(drefs) == N
        a1, a2 = uuid.uuid4(), uuid.uuid4()

        async def resolve(admin, dref, resolution):
            key = str(uuid.uuid4())
            try:
                res, rep = await env.admin.resolve(admin, dref, key,
                                                   ResolveRequest(resolution=resolution))
            except BaseException as e:  # noqa: BLE001
                return outcome(e), None
            env.acks.resolve(admin, dref, key, res, rep)
            return ("REPLAY" if rep else "OK"), res

        for i, dref in enumerate(drefs):
            other = Resolution.REJECT if i % 2 else Resolution.APPROVE
            outs = await asyncio.gather(resolve(a1, dref, Resolution.ACCEPT_CORRECTION),
                                        resolve(a2, dref, other))
            assert Counter(o for o, _ in outs) == Counter({"OK": 1, "INVALID_STATE": 1}), outs
        await quiesce_and_check(env)
