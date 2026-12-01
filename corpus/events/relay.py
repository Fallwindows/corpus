"""OutboxRelay: one loop per active shard, outbox -> Kafka, at-least-once (behavior.md §9)."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from corpus.common.config import Settings, settings as _settings
from corpus.common.db import Pools
from corpus.contracts.interfaces import EventEnvelope, EventPublisher

log = logging.getLogger("corpus.events.relay")

BATCH = 500
SELECT_SQL = ("SELECT seq, event_id, bucket, event_type, aggregate_id, payload, created_at "
              "FROM outbox WHERE published_at IS NULL ORDER BY seq LIMIT $1 FOR UPDATE SKIP LOCKED")


def envelope(shard_id: str, r: Any) -> EventEnvelope:
    return EventEnvelope(event_id=r["event_id"], event_type=r["event_type"], occurred_at=r["created_at"],
                         shard_id=shard_id, bucket=r["bucket"], aggregate_id=r["aggregate_id"],
                         payload=r["payload"])


class OutboxRelay:
    def __init__(self, pools: Pools, publisher: EventPublisher, settings: Settings | None = None,
                 *, poll_interval: float = 0.05, discover_interval: float = 2.0,
                 max_backoff: float = 5.0, batch: int = BATCH):
        self.pools = pools
        self.publisher = publisher
        self.cfg = settings or _settings()
        self.poll_interval = poll_interval
        self.discover_interval = discover_interval
        self.max_backoff = max_backoff
        self.batch = batch
        self.published: dict[str, int] = {}
        self._tasks: dict[str, asyncio.Task] = {}

    # ------------------------------------------------------------------ one batch
    async def relay_once(self, shard_id: str) -> int:
        """Publish up to `batch` pending rows of one shard; returns rows published (0 = idle)."""
        pool = await self.pools.shard(shard_id)
        async with pool.acquire() as conn:
            async with conn.transaction():
                rows = await conn.fetch(SELECT_SQL, self.batch)
                if not rows:
                    return 0
                events = [envelope(shard_id, r) for r in rows]
                many = getattr(self.publisher, "publish_many", None)
                if many is not None:
                    await many(events)
                else:
                    for e in events:
                        await self.publisher.publish(e)
                # broker acked everything: mark in the same transaction. A crash before this
                # commit leaves the rows unpublished -> re-published later (at-least-once).
                await conn.execute("UPDATE outbox SET published_at = now() WHERE seq = ANY($1::bigint[])",
                                   [r["seq"] for r in rows])
        self.published[shard_id] = self.published.get(shard_id, 0) + len(rows)
        return len(rows)

    async def _shard_loop(self, shard_id: str, stop: asyncio.Event) -> None:
        backoff = 0.2
        while not stop.is_set():
            try:
                n = await self.relay_once(shard_id)
                backoff = 0.2
                if n < self.batch:
                    await self._sleep(stop, self.poll_interval if n == 0 else 0)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # shard down, Kafka down, ...: back off and retry
                log.warning("relay %s failed: %r (retry in %.1fs)", shard_id, e, backoff)
                await self._sleep(stop, backoff)
                backoff = min(backoff * 2, self.max_backoff)

    @staticmethod
    async def _sleep(stop: asyncio.Event, t: float) -> None:
        if t <= 0:
            await asyncio.sleep(0)
            return
        try:
            await asyncio.wait_for(stop.wait(), t)
        except asyncio.TimeoutError:
            pass

    # ------------------------------------------------------------------ shard discovery
    async def sync_shards(self, stop: asyncio.Event) -> None:
        try:
            await self.pools.reload_shards()
        except Exception as e:
            log.warning("reload_shards failed: %r", e)
            return
        want = set(self.pools.shard_ids())
        for sid in want - set(self._tasks):
            self._tasks[sid] = asyncio.create_task(self._shard_loop(sid, stop), name=f"relay-{sid}")
        for sid in set(self._tasks) - want:
            t = self._tasks.pop(sid)
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        try:
            while not stop_event.is_set():
                await self.sync_shards(stop_event)
                await self._sleep(stop_event, self.discover_interval)
        finally:
            tasks = list(self._tasks.values())
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._tasks.clear()

    # ------------------------------------------------------------------ lag
    async def lag(self) -> dict[str, int]:
        """Unpublished outbox rows per shard (-1 if the shard is unreachable)."""
        out: dict[str, int] = {}
        for sid in self.pools.shard_ids():
            try:
                pool = await self.pools.shard(sid)
                out[sid] = await pool.fetchval("SELECT count(*) FROM outbox WHERE published_at IS NULL")
            except Exception:
                out[sid] = -1
        return out
