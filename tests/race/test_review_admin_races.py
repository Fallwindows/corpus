"""Two reviewers racing one review task, and admin double-resolve."""
from __future__ import annotations

import asyncio
import random
import uuid
from collections import Counter

import pytest

from corpus.contracts.interfaces import (ClaimRequest, Decision, ResolveRequest, ReviewRequest,
                                         Role, SubmitRequest, WorkerStatus)
from tests.invariants.harness import (expire_leases, make_env, new_project, new_workers,
                                      owner_pool, seed_tasks, sweep_all, task_row)
from tests.invariants.procs import outcome

from .common import quiesce_and_check

pytestmark = pytest.mark.asyncio(loop_scope="function")
N = 30


async def _labelled_in_review(env, n):
    project = await new_project(env.pools, spot_check_rate=1.0, double_label_rate=0.0)
    labelers = await new_workers(env.pools, 3)
    await seed_tasks(env.pools, env.router, project, [random.randrange(4096) for _ in range(n)])
    done = 0
    while done < n:
        for w in labelers:
            lease = await env.engine.claim(w, ClaimRequest(project_id=project.project_id))
            if lease is None:
                continue
            env.acks.claim(w, lease)
            key = str(uuid.uuid4())
            res, rep = await env.engine.submit(w, lease.task_ref, key, SubmitRequest(
                lease_token=lease.lease_token, schema_id="freeform", schema_version=1,
                payload={"text": "x"}))
            env.acks.submit(w, lease.task_ref, key, res, rep, lease.lease_token)
            assert res.next_state == "in_review"
            done += 1
    return project


async def _decide(env, r, ref, tok, dec, key=None):
    key = key or str(uuid.uuid4())
    try:
        res, rep = await env.reviews.decide(r, ref, key, ReviewRequest(lease_token=tok, decision=dec))
    except BaseException as e:  # noqa: BLE001
        return outcome(e), None
    env.acks.review(r, ref, key, res, rep)
    return ("REPLAY" if rep else "OK"), res


async def test_two_reviewers_race_one_review_task(tmp_path):
    """Reviewer A's lease expires and is swept; reviewer B claims the same review task (token+1).
    A (stale token) and B decide concurrently with OPPOSITE decisions. Exactly one review row;
    A gets LEASE_MISMATCH (or INVALID_STATE if B committed first); the parent ends in the state B's decision implies. Also: the same
    reviewer double-deciding with two keys concurrently → one OK + one INVALID_STATE."""
    async with make_env(4, run_dir=tmp_path / "run") as env:
        revs = await new_workers(env.pools, 2 * N, WorkerStatus.REVIEWER)
        stats = Counter()
        for i in range(N):
            project = await _labelled_in_review(env, 1)     # one review task per project
            a, b = revs[2 * i], revs[2 * i + 1]
            la = await env.engine.claim(a, ClaimRequest(project_id=project.project_id, role=Role.REVIEWER))
            assert la is not None
            env.acks.claim(a, la)
            await expire_leases(env.pools, [uuid.UUID(hex=la.task_ref[4:])])
            await sweep_all(env)
            lb = await env.engine.claim(b, ClaimRequest(project_id=project.project_id, role=Role.REVIEWER))
            assert lb is not None and lb.task_ref == la.task_ref and lb.lease_token == la.lease_token + 1
            env.acks.claim(b, lb)
            da, db = (Decision.APPROVE, Decision.REJECT) if i % 2 else (Decision.REJECT, Decision.APPROVE)
            (oa, _), (ob, resb) = await asyncio.gather(
                _decide(env, a, la.task_ref, la.lease_token, da),
                _decide(env, b, lb.task_ref, lb.lease_token, db))
            stats[(oa, ob)] += 1
            # A loses either way: LEASE_MISMATCH if it locks first, INVALID_STATE if B committed
            assert oa in ("LEASE_MISMATCH", "INVALID_STATE") and ob == "OK", (oa, ob)
            pool = await owner_pool(env, env.router, int(la.task_ref[1:4], 16))
            rows = await pool.fetch("SELECT reviewer_id, decision FROM reviews WHERE review_task_id=$1",
                                    uuid.UUID(hex=la.task_ref[4:]))
            assert [(r["reviewer_id"], r["decision"]) for r in rows] == [(b, db.value)]
            parent = await task_row(env.pools, env.router, resb.reviewed_task_ref)
            assert parent["state"] == ("approved" if db == Decision.APPROVE else "disputed")
        # same reviewer, two keys, concurrently
        project = await _labelled_in_review(env, 10)
        for i in range(10):
            r = revs[i]
            lease = await env.engine.claim(r, ClaimRequest(project_id=project.project_id, role=Role.REVIEWER))
            if lease is None:
                break
            env.acks.claim(r, lease)
            outs = await asyncio.gather(*(_decide(env, r, lease.task_ref, lease.lease_token,
                                                  Decision.APPROVE) for _ in range(8)))
            c = Counter(o for o, _ in outs)
            assert c == Counter({"OK": 1, "INVALID_STATE": 7}), c
        await quiesce_and_check(env)


async def test_admin_double_resolve(tmp_path):
    """Two admins resolve the same dispute concurrently with opposite resolutions (different
    keys) → exactly one OK, the other INVALID_STATE, ledger consistent. One admin retrying the
    same key 10x concurrently → one OK + 9 identical REPLAYs."""
    async with make_env(4, run_dir=tmp_path / "run") as env:
        project = await _labelled_in_review(env, N)
        [rev] = await new_workers(env.pools, 1, WorkerStatus.REVIEWER)
        drefs = []
        while True:
            lease = await env.engine.claim(rev, ClaimRequest(project_id=project.project_id, role=Role.REVIEWER))
            if lease is None:
                break
            env.acks.claim(rev, lease)
            o, res = await _decide(env, rev, lease.task_ref, lease.lease_token, Decision.REJECT)
            assert o == "OK"
            drefs.append(res.dispute_ref)
        assert len(drefs) == N
        a1, a2 = uuid.uuid4(), uuid.uuid4()

        async def resolve(admin, dref, resolution, key=None):
            key = key or str(uuid.uuid4())
            try:
                res, rep = await env.admin.resolve(admin, dref, key, ResolveRequest(resolution=resolution))
            except BaseException as e:  # noqa: BLE001
                return outcome(e), None
            env.acks.resolve(admin, dref, key, res, rep)
            return ("REPLAY" if rep else "OK"), res

        for i, dref in enumerate(drefs[:20]):
            outs = await asyncio.gather(resolve(a1, dref, Decision.APPROVE),
                                        resolve(a2, dref, Decision.REJECT))
            c = Counter(o for o, _ in outs)
            assert c == Counter({"OK": 1, "INVALID_STATE": 1}), c
        for dref in drefs[20:]:
            outs = await asyncio.gather(*(resolve(a1, dref, Decision.APPROVE, key=f"same-{dref}")
                                          for _ in range(10)))
            c = Counter(o for o, _ in outs)
            assert c == Counter({"OK": 1, "REPLAY": 9}), c
            assert len({r.model_dump_json() for _, r in outs}) == 1
        await quiesce_and_check(env)
