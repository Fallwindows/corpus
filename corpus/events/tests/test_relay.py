from __future__ import annotations

import asyncio
import collections
import time
import uuid

from aiokafka import AIOKafkaConsumer

from corpus.events import KafkaPublisher, OutboxRelay, dedupe_pg
from corpus.events.tests.helpers import Collector, env, seed, wait_until


async def _drain(relay: OutboxRelay, timeout=60):
    async def done():
        return all(v == 0 for v in (await relay.lag()).values())
    stop = asyncio.Event()
    t = asyncio.create_task(relay.run_forever(stop))
    try:
        await wait_until(done, timeout, 0.05)
    finally:
        stop.set()
        await asyncio.wait_for(t, 10)


async def test_relay_publishes_every_row_exactly_once_with_envelope_and_key():
    async with env(3) as (c, cfg, pools):
        sent = {}
        for sid in pools.shard_ids():
            for eid in await seed(pools, sid, 40):
                sent[eid] = sid
        pub = await KafkaPublisher(cfg).start()
        try:
            relay = OutboxRelay(pools, pub, cfg, discover_interval=0.2)
            await _drain(relay)
        finally:
            await pub.close()
        async with Collector(cfg) as col:
            await wait_until(lambda: len(col.events) >= 120)
            await asyncio.sleep(1)
        got = collections.Counter(e.event_id for e in col.events)
        assert set(got) == set(sent) and set(got.values()) == {1}
        for e in col.events:
            assert e.shard_id == sent[e.event_id] and e.bucket == 7 and e.schema_version == 1
            assert str(e.aggregate_id) == str(e.payload["task_id"])
        # outbox rows marked published, occurred_at == created_at
        for sid in pools.shard_ids():
            pool = await pools.shard(sid)
            assert await pool.fetchval("SELECT count(*) FROM outbox WHERE published_at IS NULL") == 0
            rows = {r["event_id"]: r["created_at"] for r in await pool.fetch("SELECT event_id, created_at FROM outbox")}
            for e in col.events:
                if e.event_id in rows:
                    assert e.occurred_at == rows[e.event_id]
        # message key is aggregate_id
        raw = AIOKafkaConsumer(cfg.events_topic, bootstrap_servers=cfg.kafka_bootstrap,
                               auto_offset_reset="earliest", enable_auto_commit=False)
        await raw.start()
        try:
            msgs = []
            while len(msgs) < 120:
                for v in (await raw.getmany(timeout_ms=1000)).values():
                    msgs += v
            assert all(m.key.decode() == str(__import__("json").loads(m.value)["aggregate_id"]) for m in msgs)
            part = {}
            for m in msgs:
                assert part.setdefault(m.key, m.partition) == m.partition
        finally:
            await raw.stop()


async def test_two_relays_same_shard_do_not_double_publish():
    async with env(1) as (c, cfg, pools):
        ids = await seed(pools, "shard-0", 3000)
        pub1 = await KafkaPublisher(cfg).start()
        pub2 = await KafkaPublisher(cfg).start()
        try:
            r1 = OutboxRelay(pools, pub1, cfg, batch=200)
            r2 = OutboxRelay(pools, pub2, cfg, batch=200)
            stop = asyncio.Event()
            ts = [asyncio.create_task(r.run_forever(stop)) for r in (r1, r2)]

            async def done():
                return (await r1.lag())["shard-0"] == 0
            await wait_until(done, 60, 0.05)
            stop.set()
            await asyncio.gather(*ts)
        finally:
            await pub1.close()
            await pub2.close()
        async with Collector(cfg) as col:
            await wait_until(lambda: len(col.events) >= 3000)
            await asyncio.sleep(1)
        got = collections.Counter(e.event_id for e in col.events)
        assert set(got) == set(ids) and set(got.values()) == {1}
        assert r1.published["shard-0"] > 0 and r2.published["shard-0"] > 0


class CrashAfterPublish:
    """Publishes to the broker, then 'crashes' before the relay can mark rows published."""

    def __init__(self, inner, crashes=1):
        self.inner, self.crashes = inner, crashes

    async def publish_many(self, events):
        await self.inner.publish_many(events)
        if self.crashes > 0:
            self.crashes -= 1
            raise RuntimeError("simulated crash between publish and mark")

    async def publish(self, event):
        await self.publish_many([event])


async def test_crash_between_publish_and_mark_is_at_least_once_and_consumer_dedupes():
    async with env(1) as (c, cfg, pools):
        ids = await seed(pools, "shard-0", 50)
        pub = await KafkaPublisher(cfg).start()
        try:
            # first relay "dies" right after the broker ack
            relay1 = OutboxRelay(pools, CrashAfterPublish(pub), cfg, batch=500)
            try:
                await relay1.relay_once("shard-0")
                raise AssertionError("expected simulated crash")
            except RuntimeError:
                pass
            pool = await pools.shard("shard-0")
            assert await pool.fetchval("SELECT count(*) FROM outbox WHERE published_at IS NULL") == 50
            # restart: new relay republishes
            await _drain(OutboxRelay(pools, pub, cfg, discover_interval=0.2))
        finally:
            await pub.close()

        effects = collections.Counter()

        async def handler(ev):
            if await dedupe_pg(pools.identity, "t-effect", ev.event_id):
                effects[ev.event_id] += 1

        from corpus.events import ConsumerRunner
        stop = asyncio.Event()
        runner = ConsumerRunner("t-crash", handler, cfg)
        t = asyncio.create_task(runner.run_forever(stop))
        await wait_until(lambda: runner.handled >= 100, 30)
        stop.set()
        await t
        assert runner.handled == 100                       # every row delivered twice (at-least-once)
        assert set(effects) == set(ids) and set(effects.values()) == {1}   # one effect each


class Flaky:
    def __init__(self, inner, fail=3):
        self.inner, self.fail = inner, fail

    async def publish_many(self, events):
        if self.fail > 0:
            self.fail -= 1
            raise ConnectionError("broker down")
        await self.inner.publish_many(events)

    async def publish(self, e):
        await self.publish_many([e])


async def test_survives_broker_outage_with_backoff():
    async with env(2) as (c, cfg, pools):
        for sid in pools.shard_ids():
            await seed(pools, sid, 10)
        pub = await KafkaPublisher(cfg).start()
        try:
            relay = OutboxRelay(pools, Flaky(pub, fail=4), cfg, discover_interval=0.2, max_backoff=0.3)
            await _drain(relay)
            assert sum(relay.published.values()) == 20
        finally:
            await pub.close()


async def test_shard_discovery_pickup_and_disappearance():
    async with env(2) as (c, cfg, pools):
        await pools.identity.execute("UPDATE shards SET state='provisioning' WHERE shard_id='shard-1'")
        await seed(pools, "shard-0", 5)
        await seed(pools, "shard-1", 5)
        pub = await KafkaPublisher(cfg).start()
        relay = OutboxRelay(pools, pub, cfg, discover_interval=0.2)
        stop = asyncio.Event()
        t = asyncio.create_task(relay.run_forever(stop))
        try:
            await wait_until(lambda: relay.published.get("shard-0") == 5)
            assert "shard-1" not in relay._tasks
            await pools.identity.execute("UPDATE shards SET state='active' WHERE shard_id='shard-1'")
            await wait_until(lambda: relay.published.get("shard-1") == 5)
            await pools.identity.execute("UPDATE shards SET state='retired' WHERE shard_id='shard-1'")
            await wait_until(lambda: "shard-1" not in relay._tasks)
            assert (await relay.lag()).keys() == {"shard-0"}
        finally:
            stop.set()
            await t
            await pub.close()


async def test_throughput_10k():
    async with env(4) as (c, cfg, pools):
        for sid in pools.shard_ids():
            await seed(pools, sid, 2500)
        pub = await KafkaPublisher(cfg).start()
        try:
            relay = OutboxRelay(pools, pub, cfg, discover_interval=0.2)
            t0 = time.monotonic()
            await _drain(relay, 120)
            dt = time.monotonic() - t0
        finally:
            await pub.close()
        assert sum(relay.published.values()) == 10_000
        print(f"\nTHROUGHPUT relay 10000 events / 4 shards: {dt:.2f}s = {10000 / dt:.0f} events/s")
