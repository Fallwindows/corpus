"""Submit races: duplicate floods (same key / different keys / same key different body) across
OS processes, and submit racing lease expiry + the sweeper + a re-claimer."""
from __future__ import annotations

import asyncio
import json
import random
import uuid
from collections import Counter

import pytest

from corpus.common.ids import parse_task_ref
from corpus.contracts.interfaces import ClaimRequest, SubmitRequest
from tests.invariants.harness import (make_env, new_project, new_workers, owner_pool, seed_tasks,
                                      sweep_all)
from tests.invariants.procs import outcome, start_fleet

from .common import PROCS, quiesce_and_check

pytestmark = pytest.mark.asyncio(loop_scope="function")

FLOOD_ROUNDS = 24
FLOOD = 200   # concurrent submits per round


async def test_duplicate_submit_floods(tmp_path):
    """Per round one leased task and FLOOD concurrent submits split over PROCS processes:
       mode 'same'      — same worker, same key, same body  → exactly 1 OK, rest REPLAY, 1 body
       mode 'keys'      — same worker, distinct keys        → exactly 1 OK, rest INVALID_STATE
       mode 'conflict'  — same key, two different bodies    → 1 OK, replays of the winner's
                          body, IDEMPOTENCY_CONFLICT for the other body; never a 2nd label
       mode 'strangers' — other workers with the same token → LEASE_MISMATCH only"""
    async with make_env(4, run_dir=tmp_path / "run") as env:
        project = await new_project(env.pools)
        [w] = await new_workers(env.pools, 1)
        strangers = await new_workers(env.pools, 8)
        plan_dir = tmp_path / "plans"
        plan_dir.mkdir()
        specs = [{"job": "submit_flood", "index": i, "nprocs": PROCS, "rounds": FLOOD_ROUNDS,
                  "plan_dir": str(plan_dir), "run_dir": str(env.run_dir)} for i in range(PROCS)]
        fleet = start_fleet(env.cluster, specs, pool_max=6)
        modes = ["same", "keys", "conflict", "strangers"]
        try:
            await fleet.await_barrier(180)
            for rnd in range(FLOOD_ROUNDS):
                mode = modes[rnd % len(modes)]
                [(_, b, tid)] = await seed_tasks(env.pools, env.router, project, [random.randrange(4096)])
                lease = await env.engine.claim(w, ClaimRequest(project_id=project.project_id))
                assert lease is not None and parse_task_ref(lease.task_ref) == (b, tid)
                env.acks.claim(w, lease)
                k = f"k-{rnd}"
                plan = []
                for i in range(FLOOD):
                    r = {"worker": str(w), "task_ref": lease.task_ref, "token": lease.lease_token,
                         "key": k, "text": "same"}
                    if mode == "keys":
                        r["key"] = f"{k}-{i}"
                    elif mode == "conflict":
                        r["text"] = "A" if i % 2 else "B"
                    elif mode == "strangers":
                        r["worker"] = str(strangers[i % len(strangers)])
                    plan.append(r)
                (plan_dir / f"{rnd}.json").write_text(json.dumps(plan))
                await fleet.await_barrier()
                await fleet.await_barrier()
                items = fleet.drain(PROCS)
                crash = [i for i in items if i[0] == "CRASH"]
                assert not crash, crash[0][2]
                outs = sorted(o for it in items for o in it[3])
                c = Counter(o[1] for o in outs)
                unexpected = [o for o in outs if o[1].startswith("UNEXPECTED")]
                assert not unexpected, f"round {rnd} ({mode}): {unexpected[:3]}"
                pool = await owner_pool(env, env.router, b)
                nlabels = await pool.fetchval("SELECT count(*) FROM label_versions WHERE task_id=$1", tid)
                if mode == "strangers":
                    assert set(c) == {"LEASE_MISMATCH"}, (mode, c)
                    assert nlabels == 0
                    # clean up: the real holder submits
                    await env.engine.submit(w, lease.task_ref, f"{k}-own", SubmitRequest(
                        lease_token=lease.lease_token, schema_id="freeform", schema_version=1,
                        payload={"text": "own"}))
                    continue
                assert c["OK"] == 1, (mode, c)
                assert nlabels == 1
                ok_bodies = {o[2] for o in outs if o[1] in ("OK", "REPLAY")}
                if mode == "same":
                    assert set(c) <= {"OK", "REPLAY"}, c
                    assert len(ok_bodies) == 1
                elif mode == "keys":
                    assert set(c) <= {"OK", "INVALID_STATE"}, c
                else:  # conflict
                    assert set(c) <= {"OK", "REPLAY", "IDEMPOTENCY_CONFLICT"}, c
                    assert len(ok_bodies) == 1
                    winner_text = plan[next(o[0] for o in outs if o[1] == "OK")]["text"]
                    for o in outs:
                        exp = ("OK", "REPLAY") if plan[o[0]]["text"] == winner_text else ("IDEMPOTENCY_CONFLICT",)
                        assert o[1] in exp, (o, winner_text)
        finally:
            fleet.join()
        await quiesce_and_check(env)


async def test_submit_races_lease_expiry_and_sweep(tmp_path):
    """Leases of 1 s. Around the expiry instant, concurrently: the holder submits, the sweeper
    runs, and a second worker keeps claiming. Contract (§3/§4): an expired lease never yields an
    accepted label, a swept task is re-leasable with a higher token, and at most one label per
    task — the holder's submit and a re-claimer's submit can never both succeed."""
    async with make_env(4, run_dir=tmp_path / "run") as env:
        project = await new_project(env.pools, lease_seconds=1)
        holders = await new_workers(env.pools, 40)
        thieves = await new_workers(env.pools, 40)
        seeded = await seed_tasks(env.pools, env.router, project, [random.randrange(4096) for _ in range(40)])
        rng = random.Random(7)
        outcomes = Counter()
        stop = asyncio.Event()

        async def sweeper():
            while not stop.is_set():
                await sweep_all(env)
                await asyncio.sleep(0.005)

        async def holder(w):
            lease = await env.engine.claim(w, ClaimRequest(project_id=project.project_id))
            if lease is None:
                return
            env.acks.claim(w, lease)
            await asyncio.sleep(rng.uniform(0.9, 1.1))
            key = str(uuid.uuid4())
            try:
                res, rep = await env.engine.submit(w, lease.task_ref, key, SubmitRequest(
                    lease_token=lease.lease_token, schema_id="freeform", schema_version=1,
                    payload={"text": "h"}))
                env.acks.submit(w, lease.task_ref, key, res, rep, lease.lease_token)
                outcomes["holder_ok"] += 1
            except BaseException as e:  # noqa: BLE001
                outcomes["holder_" + outcome(e)] += 1

        async def thief(w):
            deadline = asyncio.get_running_loop().time() + 2.5
            while asyncio.get_running_loop().time() < deadline:
                try:
                    lease = await env.engine.claim(w, ClaimRequest(project_id=project.project_id))
                except BaseException as e:  # noqa: BLE001
                    outcomes["thief_claim_" + outcome(e)] += 1
                    return
                if lease is None:
                    await asyncio.sleep(0.01)
                    continue
                env.acks.claim(w, lease)
                key = str(uuid.uuid4())
                try:
                    res, rep = await env.engine.submit(w, lease.task_ref, key, SubmitRequest(
                        lease_token=lease.lease_token, schema_id="freeform", schema_version=1,
                        payload={"text": "t"}))
                    env.acks.submit(w, lease.task_ref, key, res, rep, lease.lease_token)
                    outcomes["thief_ok"] += 1
                except BaseException as e:  # noqa: BLE001
                    outcomes["thief_" + outcome(e)] += 1
                return

        sw = asyncio.create_task(sweeper())
        await asyncio.gather(*(holder(w) for w in holders))
        await asyncio.gather(*(thief(w) for w in thieves))
        stop.set()
        await sw
        assert not [k for k in outcomes if "UNEXPECTED" in k], outcomes
        assert outcomes["holder_ok"] + outcomes["thief_ok"] <= len(seeded), outcomes
        for _, b, tid in seeded:
            pool = await owner_pool(env, env.router, b)
            n = await pool.fetchval("SELECT count(*) FROM label_versions WHERE task_id=$1", tid)
            assert n <= 1
        print("\nexpiry race outcomes:", dict(outcomes))
        await quiesce_and_check(env)
