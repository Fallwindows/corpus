"""1,000 concurrent claimers (spread over PROCS OS processes, each with its own event loop and
pools) race for ONE queued task, ROUNDS times (CORPUS_RACE_ROUNDS; default 200, breaker 10000).

Per round: exactly one claimer gets a lease, every other claimer gets None (204), nobody gets an
unexpected error, and the shard has exactly one `leases` row for the task. The winner submits
(so the next round again has exactly one queued task). The full checker runs at the end, with
every claim/submit ack in acks.jsonl (I3: one worker per (task, token))."""
from __future__ import annotations

import time
import uuid

import pytest

from corpus.common.ids import parse_task_ref
from corpus.contracts.interfaces import SubmitRequest
from tests.invariants.harness import (make_env, new_project, new_workers, owner_pool, seed_tasks)
from tests.invariants.procs import start_fleet

from .common import CLAIMERS, PROCS, ROUNDS, quiesce_and_check

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_claim_storm_single_task(tmp_path):
    async with make_env(4, run_dir=tmp_path / "run") as env:
        project = await new_project(env.pools)
        workers = await new_workers(env.pools, CLAIMERS)
        per = [workers[i::PROCS] for i in range(PROCS)]
        specs = [{"job": "claim_storm", "workers": [str(w) for w in ws],
                  "project_id": str(project.project_id), "rounds": ROUNDS,
                  "run_dir": str(env.run_dir)} for ws in per]
        fleet = start_fleet(env.cluster, specs, pool_max=8)
        t0 = time.monotonic()
        try:
            await fleet.await_barrier(180)                   # children ready
            for rnd in range(ROUNDS):
                [(_, b, tid)] = await seed_tasks(env.pools, env.router, project, [rnd % 4096])
                await fleet.await_barrier()                  # go
                await fleet.await_barrier()                  # done
                items = fleet.drain(PROCS)
                crash = [i for i in items if i[0] == "CRASH"]
                assert not crash, crash[0][2]
                outs = [o for it in items for o in it[3]]
                assert len(outs) == CLAIMERS
                bad = [o for o in outs if o[3] not in ("LEASED", "NONE")]
                assert not bad, f"round {rnd}: unexpected outcomes {bad[:5]}"
                winners = [o for o in outs if o[3] == "LEASED"]
                assert len(winners) == 1, f"round {rnd}: {len(winners)} winners {winners[:5]}"
                w, ref, tok, _ = winners[0]
                assert parse_task_ref(ref) == (b, tid) and tok == 1
                pool = await owner_pool(env, env.router, b)
                assert await pool.fetchval("SELECT count(*) FROM leases WHERE task_id=$1", tid) == 1
                key = str(uuid.uuid4())
                res, rep = await env.engine.submit(
                    uuid.UUID(w), ref, key, SubmitRequest(lease_token=tok, schema_id="freeform",
                                                          schema_version=1, payload={"text": "x"}))
                env.acks.submit(uuid.UUID(w), ref, key, res, rep, tok)
        finally:
            fleet.join()
        print(f"\nclaim storm: {ROUNDS} rounds x {CLAIMERS} claimers / {PROCS} procs in "
              f"{time.monotonic() - t0:.1f}s")
        await quiesce_and_check(env)
