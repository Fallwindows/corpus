"""ConsumerRunner: consumer-group runner with manual commit, retries and a DLQ (behavior.md §9)."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Awaitable, Callable
from uuid import UUID

import asyncpg
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer, TopicPartition
from aiokafka.errors import KafkaError

from corpus.common.config import Settings, settings as _settings
from corpus.common.errors import Unavailable, WrongShard
from corpus.contracts.interfaces import EventEnvelope
from corpus.events.publisher import ensure_topic

log = logging.getLogger("corpus.events.consumer")

MAX_FAILURES = 5

Handler = Callable[[EventEnvelope], Awaitable[None]]

TRANSIENT_BACKOFF_BASE = 0.05
TRANSIENT_BACKOFF_MAX = 5.0


def _default_transient() -> tuple[type[BaseException], ...]:
    """Failures that say "the dependency is unavailable right now", not "this message is bad":
    retrying later can succeed, so the event must neither be dead-lettered nor committed (I8)."""
    types: list[type[BaseException]] = [
        Unavailable, WrongShard, ConnectionError, OSError, asyncio.TimeoutError, TimeoutError,
        KafkaError, asyncpg.PostgresConnectionError, asyncpg.InterfaceError,
        asyncpg.CannotConnectNowError, asyncpg.TooManyConnectionsError,
        asyncpg.QueryCanceledError, asyncpg.exceptions.AdminShutdownError,
        asyncpg.exceptions.CrashShutdownError, asyncpg.exceptions.SerializationError,
        asyncpg.exceptions.DeadlockDetectedError,
    ]
    try:  # redis is optional here; the ladder uses it for its caches
        from redis.exceptions import ConnectionError as RConn, TimeoutError as RTimeout
        types += [RConn, RTimeout]
    except Exception:  # pragma: no cover
        pass
    return tuple(types)


DEFAULT_TRANSIENT = _default_transient()


class _Stopping(Exception):
    """Raised inside _handle when the runner is asked to stop while a message is unfinished."""


async def dedupe_pg(identity_pool: "asyncpg.Pool | asyncpg.Connection", consumer: str,
                    event_id: UUID) -> bool:
    """Record (consumer, event_id) in identity.consumed_events. True = first time (go ahead and
    apply the effect), False = duplicate (skip).

    Pass a Connection that is inside the SAME transaction as the effect, so the dedupe row and the
    effect commit or roll back together. With a bare pool the row commits immediately, so a handler
    that fails AFTER calling this would be skipped on retry — only use the pool form for
    effects that are applied before the call or are themselves idempotent."""
    row = await identity_pool.fetchval(
        "INSERT INTO consumed_events (consumer, event_id) VALUES ($1, $2) "
        "ON CONFLICT DO NOTHING RETURNING 1", consumer, event_id)
    return row is not None


class ConsumerRunner:
    """Calls `handler(envelope)` for every message; commits offsets only after the whole polled
    batch was handled (and `on_batch_end`, if any, succeeded). A message whose handler fails
    MAX_FAILURES times with a POISON error (bad payload, ValueError, ...) goes to
    `{resource_prefix}-dlq` and processing continues. TRANSIENT errors (`transient=` tuple: Unavailable,
    WrongShard, connection/timeout/Kafka/asyncpg errors by default) are retried forever with capped
    backoff, without DLQ and without committing the offset; see `stalled_seconds`. Delivery is
    at-least-once: the handler (or `dedupe_pg`) must be idempotent."""

    def __init__(self, group: str, handler: Handler, settings: Settings | None = None, *,
                 on_batch_end: Callable[[], Awaitable[None]] | None = None,
                 max_failures: int = MAX_FAILURES, backoff_base: float = 0.2,
                 max_records: int = 500, topic: str | None = None, dlq_topic: str | None = None,
                 transient: tuple[type[BaseException], ...] = DEFAULT_TRANSIENT,
                 transient_backoff_base: float = TRANSIENT_BACKOFF_BASE,
                 transient_backoff_max: float = TRANSIENT_BACKOFF_MAX):
        self.group = group
        self.handler = handler
        self.cfg = settings or _settings()
        self.topic = topic or self.cfg.events_topic
        self.dlq_topic = dlq_topic or f"{self.cfg.resource_prefix}-dlq"
        self.on_batch_end = on_batch_end
        self.max_failures = max_failures
        self.backoff_base = backoff_base
        self.max_records = max_records
        self.transient = tuple(transient)
        self.transient_backoff_base = transient_backoff_base
        self.transient_backoff_max = transient_backoff_max
        self.handled = 0
        self.dead_lettered = 0
        self.transient_failures = 0
        self._stalled_since: float | None = None
        self._consumer: AIOKafkaConsumer | None = None
        self._dlq: AIOKafkaProducer | None = None

    @property
    def stalled_seconds(self) -> float:
        """Seconds the current message has been failing with a transient error (0 = healthy)."""
        t = self._stalled_since
        return 0.0 if t is None else time.monotonic() - t

    def is_transient(self, exc: BaseException) -> bool:
        seen = 0
        e: BaseException | None = exc
        while e is not None and seen < 5:  # follow explicit `raise ... from` chains
            if isinstance(e, self.transient):
                return True
            e, seen = e.__cause__, seen + 1
        return False

    async def lag(self) -> int:
        """Messages in the topic not yet committed by this group (needs a started consumer)."""
        c = self._consumer
        if c is None:
            return -1
        total = 0
        for tp in c.assignment():
            end = (await c.end_offsets([tp]))[tp]
            committed = await c.committed(tp)
            total += end - (committed or 0)
        return total

    async def _send_dlq(self, msg, err: BaseException | str) -> None:
        if self._dlq is None:
            await ensure_topic(self.cfg.kafka_bootstrap, self.dlq_topic, partitions=1)
            self._dlq = AIOKafkaProducer(bootstrap_servers=self.cfg.kafka_bootstrap, acks="all",
                                         enable_idempotence=True)
            await self._dlq.start()
        headers = [("group", self.group.encode()), ("error", repr(err).encode()[:1000]),
                   ("source_topic", msg.topic.encode()),
                   ("source_offset", f"{msg.partition}:{msg.offset}".encode())]
        await self._dlq.send_and_wait(self.dlq_topic, value=msg.value, key=msg.key, headers=headers)
        self.dead_lettered += 1

    async def _handle(self, msg, stop_event: asyncio.Event | None = None) -> None:
        try:
            ev = EventEnvelope.model_validate(json.loads(msg.value))
        except Exception as e:  # undecodable: retrying cannot help
            await self._send_dlq(msg, e)
            return
        err: BaseException | None = None
        attempt = 0       # poison-style failures
        t_attempt = 0     # transient failures (unbounded)
        while True:
            try:
                await self.handler(ev)
                self.handled += 1
                if self._stalled_since is not None:
                    log.info("%s: recovered after %.1fs stalled on %s", self.group,
                             self.stalled_seconds, ev.event_id)
                    self._stalled_since = None
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if self.is_transient(e):
                    # Dependency outage: never DLQ, never commit past this message.
                    self.transient_failures += 1
                    if self._stalled_since is None:
                        self._stalled_since = time.monotonic()
                    delay = min(self.transient_backoff_base * 2 ** min(t_attempt, 20),
                                self.transient_backoff_max)
                    t_attempt += 1
                    log.warning("%s: transient failure for %s (stalled %.1fs, retry in %.2fs): %r",
                                self.group, ev.event_id, self.stalled_seconds, delay, e)
                    if stop_event is None:
                        await asyncio.sleep(delay)
                    else:
                        try:
                            await asyncio.wait_for(stop_event.wait(), delay)
                        except asyncio.TimeoutError:
                            continue
                        raise _Stopping()  # leave the message uncommitted
                    continue
                err = e
                attempt += 1
                log.warning("%s: handler failed for %s (attempt %d/%d): %r", self.group,
                            ev.event_id, attempt, self.max_failures, e)
                if attempt >= self.max_failures:
                    break
                await asyncio.sleep(min(self.backoff_base * 2 ** (attempt - 1), 5.0))
        self._stalled_since = None
        await self._send_dlq(msg, err or "unknown")

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        await ensure_topic(self.cfg.kafka_bootstrap, self.topic)
        c = AIOKafkaConsumer(self.topic, bootstrap_servers=self.cfg.kafka_bootstrap,
                             group_id=self.group, enable_auto_commit=False,
                             auto_offset_reset="earliest", max_poll_records=self.max_records,
                             session_timeout_ms=30000, heartbeat_interval_ms=3000)
        await c.start()
        self._consumer = c
        try:
            while not stop_event.is_set():
                batches = await c.getmany(timeout_ms=200, max_records=self.max_records)
                if not batches:
                    continue
                offsets: dict[TopicPartition, int] = {}
                try:
                    for tp, msgs in batches.items():
                        for m in msgs:
                            await self._handle(m, stop_event)
                            offsets[tp] = m.offset + 1
                except _Stopping:
                    return  # uncommitted: the batch is redelivered after restart
                backoff = self.backoff_base
                while self.on_batch_end is not None:
                    try:
                        await self.on_batch_end()
                        break
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        log.warning("%s: on_batch_end failed: %r", self.group, e)
                        if stop_event.is_set():
                            return  # uncommitted: batch will be redelivered
                        await asyncio.sleep(backoff)
                        backoff = min(backoff * 2, 5.0)
                try:
                    await c.commit(offsets)
                except KafkaError as e:  # e.g. rebalanced during a long stall: redelivery is safe
                    log.warning("%s: commit failed (batch will be redelivered): %r", self.group, e)
        finally:
            try:
                if self.on_batch_end is not None:
                    await self.on_batch_end()
            except Exception:
                pass
            await c.stop()
            self._consumer = None
            if self._dlq is not None:
                await self._dlq.stop()
                self._dlq = None


async def dlq_replay(group: str, cfg: Settings | None = None, since: float | None = None,
                     topic: str | None = None, dlq_topic: str | None = None) -> int:
    """Re-publish `group`'s dead-lettered messages (original bytes and key) to the main topic.
    `since` = epoch seconds; only DLQ records produced at/after it are replayed. Safe to repeat:
    every consumer dedupes by event_id. Returns the number of messages re-published."""
    cfg = cfg or _settings()
    topic = topic or cfg.events_topic
    dlq_topic = dlq_topic or f"{cfg.resource_prefix}-dlq"
    await ensure_topic(cfg.kafka_bootstrap, dlq_topic, partitions=1)
    c = AIOKafkaConsumer(bootstrap_servers=cfg.kafka_bootstrap, enable_auto_commit=False,
                         auto_offset_reset="earliest")
    p = AIOKafkaProducer(bootstrap_servers=cfg.kafka_bootstrap, acks="all", enable_idempotence=True)
    await c.start()
    await p.start()
    n = 0
    try:
        parts = c.partitions_for_topic(dlq_topic) or set()
        if not parts:
            await c._client.force_metadata_update()
            parts = c.partitions_for_topic(dlq_topic) or set()
        tps = [TopicPartition(dlq_topic, i) for i in sorted(parts)]
        c.assign(tps)
        await c.seek_to_beginning(*tps)
        ends = await c.end_offsets(tps)
        for tp in tps:
            while await c.position(tp) < ends[tp]:
                for msgs in (await c.getmany(tp, timeout_ms=1000)).values():
                    for m in msgs:
                        if m.offset >= ends[tp]:
                            continue
                        if dict(m.headers or []).get("group") != group.encode():
                            continue
                        if since is not None and m.timestamp / 1000.0 < since:
                            continue
                        await p.send_and_wait(topic, value=m.value, key=m.key)
                        n += 1
    finally:
        await c.stop()
        await p.stop()
    log.info("dlq-replay: group=%s replayed=%d", group, n)
    return n
