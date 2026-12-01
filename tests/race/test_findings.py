"""Deterministic reproductions of contract findings (see findings/*.md). An open finding is
xfail(strict=True): the suite stays green while the bug exists and turns red (XPASS) when fixed.
A fixed finding keeps its repro as a plain regression test."""
from __future__ import annotations

import pytest

from corpus.contracts.interfaces import ClaimRequest
from corpus.core.tasks.engine import _CLAIM_SQL
from tests.invariants.harness import make_env, new_project, new_workers, owner_pool, seed_tasks

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_finding_001_concurrent_claim_does_not_get_204_while_work_exists(tmp_path):
    """FINDING-001 (= FINDING-101, fixed by decisions.md #20). Claimer A is mid-transaction:
    it has run the engine's own candidate query (which row-locks its candidates). Claimer B
    claims meanwhile and must get one of the tasks A will not lease — not None (HTTP 204)."""
    async with make_env(1, run_dir=tmp_path / "run") as env:
        project = await new_project(env.pools)
        await seed_tasks(env.pools, env.router, project, [7] * 5)
        a, b = await new_workers(env.pools, 2)
        pool = await owner_pool(env, env.router, 7)
        async with pool.acquire() as conn:
            tr = conn.transaction()
            await tr.start()
            try:
                cands = await conn.fetch(_CLAIM_SQL, project.project_id, "label", a, [])
                assert 1 <= len(cands) <= 5
                lease_b = await env.engine.claim(b, ClaimRequest(project_id=project.project_id))
            finally:
                await tr.rollback()
        assert lease_b is not None, (f"claim returned None (204) although {5 - len(cands)} of the "
                                     "5 queued tasks are not held by claimer A")


async def test_finding_002_lease_cap_forgets_live_leases_after_bucket_move(tmp_path):
    from corpus.common.errors import TooManyLeases
    from corpus.events.relay import OutboxRelay
    from corpus.rebalancer import PgRebalancer
    from tests.invariants.harness import MemoryPublisher

    async with make_env(2, run_dir=tmp_path / "run") as env:
        project = await new_project(env.pools)
        b = 10                                    # shard-0 under round robin (b % 2 == 0)
        await seed_tasks(env.pools, env.router, project, [b] * 6)
        [w] = await new_workers(env.pools, 1)
        req = ClaimRequest(project_id=project.project_id)
        for _ in range(3):
            assert await env.engine.claim(w, req) is not None
        with pytest.raises(TooManyLeases):        # cap holds before the move
            await env.engine.claim(w, req)
        await env.router.close()                  # freeze the ≤1 s routing-refresh window
        relay = OutboxRelay(env.pools, MemoryPublisher(), env.cfg)

        async def hook(point, bucket):
            if point == "switched:target_active":
                await relay.relay_once("shard-0")

        out = await PgRebalancer(env.pools, None, env.redis, env.cfg, hook=hook) \
            .move_bucket_outcome(b, "shard-1", drain_wait_s=10)
        assert out.status == "cleaned"
        target = await env.pools.shard("shard-1")
        assert await target.fetchval("SELECT count(*) FROM tasks WHERE leased_by=$1 AND "
                                     "state='leased' AND lease_expires_at > now()", w) == 3
        # the worker still holds 3 live leases → the 4th claim must be refused
        with pytest.raises(TooManyLeases):
            await env.engine.claim(w, req)
