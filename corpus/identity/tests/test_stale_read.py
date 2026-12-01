"""FINDING-251: bucket-scoped reads through router.with_bucket must be ownership-checked, so a
stale router map after a bucket move + clean raises WrongShard → refresh + retry instead of
silently reading "not found" from the cleaned source shard."""
from __future__ import annotations

import pytest

from corpus.common.db import bucket_read
from corpus.common.errors import WrongShard
from corpus.core.routing import ShardRouter
from corpus.rebalancer import PgRebalancer, RebalancerConfig

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def test_finding251_stale_router_read_after_move_and_clean(env):
    cfg = env.cluster.settings()
    router = ShardRouter(env.pools, None, cfg)
    router.poll_s = 3600          # freeze the poll: we are inside the ≤1 s staleness window
    await router.start()
    try:
        w = await env.worker()
        bucket = 2
        [(task, _)] = await env.seed_labels(w, [bucket])
        lad = env.new_ladder()
        lad.router = router
        src = await router.shard_for_bucket(bucket)
        before = await lad._label_created_at(bucket, task)
        assert before is not None

        target = next(s for s in env.pools.shard_ids() if s != src)
        rb = PgRebalancer(env.pools, None, None, cfg, config=RebalancerConfig())
        out = await rb.move_bucket_outcome(bucket, target, drain_wait_s=5)
        assert out.status == "cleaned"
        assert router._map[bucket] == src   # the router has not noticed the move

        # The source no longer owns the bucket: a direct read-checked transaction refuses.
        with pytest.raises(WrongShard):
            async with bucket_read(await env.pools.shard(src), bucket):
                pass
        # Through the (stale) router: WrongShard → refresh → retry on the new owner.
        assert await lad._label_created_at(bucket, task) == before
        assert await router.shard_for_bucket(bucket) == target
    finally:
        await router.close()
