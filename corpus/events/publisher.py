"""KafkaPublisher: idempotent aiokafka producer implementing EventPublisher (behavior.md §9)."""
from __future__ import annotations

import asyncio

from aiokafka import AIOKafkaProducer
from aiokafka.admin import AIOKafkaAdminClient, NewTopic
from aiokafka.errors import TopicAlreadyExistsError

from corpus.common.config import Settings, settings as _settings
from corpus.contracts.interfaces import EventEnvelope

PARTITIONS = 6


async def ensure_topic(bootstrap: str, topic: str, partitions: int = PARTITIONS) -> None:
    admin = AIOKafkaAdminClient(bootstrap_servers=bootstrap)
    await admin.start()
    try:
        try:
            await admin.create_topics([NewTopic(name=topic, num_partitions=partitions,
                                                replication_factor=1)])
        except TopicAlreadyExistsError:
            pass
    finally:
        await admin.close()


async def delete_topics(bootstrap: str, topics: list[str]) -> None:
    admin = AIOKafkaAdminClient(bootstrap_servers=bootstrap)
    await admin.start()
    try:
        try:
            await admin.delete_topics(topics)
        except Exception:
            pass
    finally:
        await admin.close()


def encode(event: EventEnvelope) -> bytes:
    return event.model_dump_json().encode()


class KafkaPublisher:
    """Key = aggregate_id (per-aggregate ordering), acks=all, idempotent producer."""

    def __init__(self, settings: Settings | None = None):
        self.cfg = settings or _settings()
        self.topic = self.cfg.events_topic
        self._producer: AIOKafkaProducer | None = None

    async def start(self) -> "KafkaPublisher":
        if self._producer is not None:
            return self
        await ensure_topic(self.cfg.kafka_bootstrap, self.topic)
        p = AIOKafkaProducer(bootstrap_servers=self.cfg.kafka_bootstrap, acks="all",
                             enable_idempotence=True, linger_ms=5, max_batch_size=256 * 1024,
                             request_timeout_ms=15000)
        await p.start()
        self._producer = p
        return self

    async def close(self) -> None:
        if self._producer is not None:
            p, self._producer = self._producer, None
            await p.stop()

    async def publish(self, event: EventEnvelope) -> None:
        await self.publish_many([event])

    async def publish_many(self, events: list[EventEnvelope]) -> None:
        """Enqueue in order (preserves per-key ordering), then wait for every broker ack.
        Raises if any ack fails (caller must treat the whole batch as unpublished)."""
        if self._producer is None:
            await self.start()
        assert self._producer is not None
        futs = []
        for e in events:
            futs.append(await self._producer.send(self.topic, value=encode(e),
                                                  key=str(e.aggregate_id).encode()))
        results = await asyncio.gather(*futs, return_exceptions=True)
        for r in results:
            if isinstance(r, BaseException):
                raise r
