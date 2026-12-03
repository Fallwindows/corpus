"""gold_wrong end to end through the real services (decisions.md #54): a trial worker fails a gold
item, the admin rules the gold answer wrong, the ladder (fed from the real outbox) returns the
worker to trial, the flagged asset is never handed out again, the worker finishes the trial on
fresh gold — and the full invariant checker (I8 replay over real gold_overturned facts, I11)
is clean. Also two admins racing gold_wrong against a plain approve."""
from __future__ import annotations

import asyncio
import uuid
from collections import Counter

import pytest

from corpus.contracts.interfaces import (ClaimRequest, Resolution, ResolveRequest, SubmitRequest,
                                         WorkerStatus)
from tests.invariants.harness import Pump, make_env, new_project, new_workers, seed_tasks
from tests.invariants.procs import outcome

from .common import quiesce_and_check

pytestmark = pytest.mark.asyncio(loop_scope="function")
GOLD = {"text": "the gold answer"}


async def _gold_disputes(env, worker):
    from corpus.common.ids import dispute_ref
    out = []
    for sid in env.pools.shard_ids():
        out += [(dispute_ref(r["bucket"], r["dispute_id"]), r["asset_id"]) for r in await (
            await env.pools.shard(sid)).fetch(
            "SELECT d.dispute_id, d.bucket, d.asset_id FROM disputes d JOIN tasks t ON "
            "t.task_id = d.task_id WHERE t.assigned_worker=$1 AND d.state='open'", worker)]
    return out


async def _submit(env, w, lease, payload):
    key = uuid.uuid4().hex
    res, rep = await env.engine.submit(w, lease.task_ref, key, SubmitRequest(
        lease_token=lease.lease_token, schema_id="freeform", schema_version=1, payload=payload))
    env.acks.submit(w, lease.task_ref, key, res, rep, lease.lease_token)
    return res


async def test_gold_wrong_end_to_end(tmp_path):
    async with make_env(4, run_dir=tmp_path / "run") as env:
        pump = Pump(env)
        project = await new_project(env.pools, trial_size=3)
        await seed_tasks(env.pools, env.router, project, [11, 222, 1033, 3044, 4095],
                         gold_answer=GOLD, with_task=False)
        [w] = await new_workers(env.pools, 1, WorkerStatus.TRIAL)
        req = ClaimRequest(project_id=project.project_id)
        first = await env.engine.claim(w, req)
        assert first is not None and first.kind.value == "gold"
        env.acks.claim(w, first)
        assert (await _submit(env, w, first, {"text": "something else"})).next_state.value == "disputed"
        await pump()
        assert (await env.ladder.get_worker(w)).status == WorkerStatus.TRIAL_FAILED
        [(dref, flagged_asset)] = await _gold_disputes(env, w)
        admin, key = uuid.uuid4(), uuid.uuid4().hex
        res, rep = await env.admin.resolve(admin, dref, key, ResolveRequest(
            resolution=Resolution.APPROVE, gold_wrong=True, note="the gold answer is wrong"))
        env.acks.resolve(admin, dref, key, res, rep)
        await pump(dup=0.5)                                  # duplicated delivery is harmless
        v = await env.ladder.get_worker(w)
        assert (v.status, v.trial_passes) == (WorkerStatus.TRIAL, 1)
        # finish the trial on fresh gold; the flagged asset never comes back
        seen = []
        while True:
            lease = await env.engine.claim(w, req)
            if lease is None:
                break
            env.acks.claim(w, lease)
            assert lease.asset.asset_id != flagged_asset
            seen.append(lease.asset.asset_id)
            await _submit(env, w, lease, GOLD)
            await pump()
        assert len(seen) == 2
        v = await env.ladder.get_worker(w)
        assert (v.status, v.trial_passes) == (WorkerStatus.STANDARD, 3)
        # a second trial worker is never allocated the flagged asset
        [w2] = await new_workers(env.pools, 1, WorkerStatus.TRIAL)
        got = []
        while (lease := await env.engine.claim(w2, req)) is not None:
            env.acks.claim(w2, lease)
            got.append(lease.asset.asset_id)
            await _submit(env, w2, lease, GOLD)
        assert flagged_asset not in got and len(got) == 3
        await quiesce_and_check(env, pump=pump)


async def test_gold_wrong_races_a_plain_approve(tmp_path):
    async with make_env(4, run_dir=tmp_path / "run") as env:
        pump = Pump(env)
        project = await new_project(env.pools, trial_size=2)
        await seed_tasks(env.pools, env.router, project, [5, 6, 7, 8, 9, 10],
                         gold_answer=GOLD, with_task=False)
        workers = await new_workers(env.pools, 3, WorkerStatus.TRIAL)
        for w in workers:
            lease = await env.engine.claim(w, ClaimRequest(project_id=project.project_id))
            env.acks.claim(w, lease)
            await _submit(env, w, lease, {"text": "wrong"})
        stats = Counter()
        a1, a2 = uuid.uuid4(), uuid.uuid4()

        async def resolve(admin, dref, gold_wrong):
            key = uuid.uuid4().hex
            try:
                res, rep = await env.admin.resolve(admin, dref, key, ResolveRequest(
                    resolution=Resolution.APPROVE, gold_wrong=gold_wrong))
            except BaseException as e:  # noqa: BLE001
                return outcome(e)
            env.acks.resolve(admin, dref, key, res, rep)
            return "OK"

        for w in workers:
            [(dref, _)] = await _gold_disputes(env, w)
            outs = await asyncio.gather(resolve(a1, dref, True), resolve(a2, dref, False))
            assert Counter(outs) == Counter({"OK": 1, "INVALID_STATE": 1}), outs
            stats[outs[0]] += 1
        await pump()
        await quiesce_and_check(env, pump=pump)
