from __future__ import annotations

import asyncio
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from corpus.common.db import Pools
from corpus.common.outbox import emit
from corpus.common.testing import temp_cluster
from corpus.contracts.interfaces import EventEnvelope
from corpus.events.consumer import ConsumerRunner
from corpus.events.publisher import delete_topics


@asynccontextmanager
async def env(n_shards: int = 2):
    async with temp_cluster(n_shards=n_shards) as c:
        cfg = c.settings()
        pools = await Pools(c.identity_dsn, cfg).start()
        try:
            yield c, cfg, pools
        finally:
            await pools.close()
            await delete_topics(cfg.kafka_bootstrap, [cfg.events_topic, f"{cfg.resource_prefix}-dlq"])


async def seed(pools: Pools, shard_id: str, n: int, event_type: str = "TaskCreated") -> list[uuid.UUID]:
    pool = await pools.shard(shard_id)
    ids = []
    async with pool.acquire() as conn:
        async with conn.transaction():
            for _ in range(n):
                agg = uuid.uuid4()
                ids.append(await emit(conn, bucket=7, event_type=event_type, aggregate_id=agg,
                                      payload={"task_id": agg, "task_ref": "t007x", "kind": "label",
                                               "project_id": uuid.uuid4(), "asset_id": uuid.uuid4(),
                                               "parent_task_id": None}))
    return ids


def mk_event(event_type: str, payload: dict, at: datetime | None = None, aggregate_id=None) -> EventEnvelope:
    return EventEnvelope(event_id=uuid.uuid4(), event_type=event_type,
                         occurred_at=at or datetime.now(timezone.utc), shard_id="shard-0", bucket=7,
                         aggregate_id=aggregate_id or uuid.uuid4(), payload=payload)


class Collector:
    """Consumer-group runner that records every delivered envelope."""

    def __init__(self, cfg, group: str | None = None):
        self.events: list[EventEnvelope] = []
        self.stop = asyncio.Event()
        self.runner = ConsumerRunner(group or f"t-{uuid.uuid4().hex[:8]}", self._h, cfg)
        self.task: asyncio.Task | None = None

    async def _h(self, ev):
        self.events.append(ev)

    async def __aenter__(self):
        self.task = asyncio.create_task(self.runner.run_forever(self.stop))
        return self

    async def __aexit__(self, *a):
        self.stop.set()
        await asyncio.wait_for(self.task, 20)


async def wait_until(cond, timeout: float = 30.0, interval: float = 0.1) -> None:
    t0 = time.monotonic()
    while True:
        r = cond()
        if asyncio.iscoroutine(r):
            r = await r
        if r:
            return
        if time.monotonic() - t0 > timeout:
            raise AssertionError("timed out waiting for condition")
        await asyncio.sleep(interval)
