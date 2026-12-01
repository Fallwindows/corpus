from __future__ import annotations

import pytest_asyncio

from corpus.common.db import Pools
from corpus.common.testing import temp_cluster
from corpus.core.review import PgAdminService, PgReviewService
from corpus.core.review.tests.helpers import FakeRouter, FakeStatusCache


class Env:
    def __init__(self, cluster, pools, router, cache, review, admin):
        self.cluster, self.pools, self.router, self.cache = cluster, pools, router, cache
        self.review, self.admin = review, admin


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def env():
    async with temp_cluster(n_shards=4) as c:
        cfg = c.settings()
        pools = await Pools(c.identity_dsn, cfg=cfg).start()
        router = FakeRouter(pools)
        await router.refresh()
        cache = FakeStatusCache()
        try:
            yield Env(c, pools, router, cache, PgReviewService(pools, router, cache, cfg),
                      PgAdminService(pools, router, None, cfg))
        finally:
            await pools.close()
