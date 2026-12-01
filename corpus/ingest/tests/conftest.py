from __future__ import annotations

import asyncio
import random
import uuid
from dataclasses import dataclass

import pytest_asyncio

from corpus.common.db import Pools
from corpus.common.errors import WrongShard
from corpus.common.projects import create_project
from corpus.common.testing import temp_cluster
from corpus.contracts.interfaces import ProjectConfig
from corpus.ingest import IngestWorker, setup_resources, teardown_resources


class FakeRouter:
    """Minimal Router over Pools: resolves bucket_shard_map on every call (no cache)."""

    def __init__(self, pools: Pools):
        self.pools = pools

    async def with_bucket(self, bucket, fn):
        for attempt in range(5):
            shard_id = await self.pools.identity.fetchval(
                "SELECT shard_id FROM bucket_shard_map WHERE bucket=$1", bucket)
            pool = await self.pools.shard(shard_id)
            try:
                return await fn(pool, shard_id)
            except WrongShard:
                if attempt == 4:
                    raise
                await asyncio.sleep(random.uniform(0.02, 0.2))


@dataclass
class Env:
    cluster: object
    cfg: object
    pools: Pools
    router: FakeRouter
    worker: IngestWorker
    res: dict
    project: uuid.UUID

    async def rows(self, sql: str, *args):
        out = []
        for sid in self.pools.shard_ids():
            out += await (await self.pools.shard(sid)).fetch(sql, *args)
        return out


@pytest_asyncio.fixture(loop_scope="session")
async def env():
    async with temp_cluster(n_shards=4) as c:
        cfg = c.settings()
        res = setup_resources(cfg)
        pools = await Pools(c.identity_dsn, cfg).start()
        project = uuid.uuid4()
        await create_project(pools.identity, ProjectConfig(
            project_id=project, name="t", schema_id="classify", schema_version=1))
        router = FakeRouter(pools)
        worker = IngestWorker(pools, router, cfg)
        try:
            yield Env(c, cfg, pools, router, worker, res, project)
        finally:
            await pools.close()
            teardown_resources(cfg)


def msg(bucket: str, key: str) -> dict:
    """An SQS-shaped message carrying an S3 notification."""
    import json
    return {"Body": json.dumps({"Records": [{"s3": {"bucket": {"name": bucket}, "object": {"key": key}}}]}),
            "ReceiptHandle": "x"}
