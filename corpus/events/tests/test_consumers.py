from __future__ import annotations

import asyncio
import collections
import json
import os
import random
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from aiokafka import AIOKafkaConsumer

from corpus.events import AdminReadModel, AuditSink, ConsumerRunner, KafkaPublisher, MetricsCounter
from corpus.events.audit import make_s3, read_audit_lines
from corpus.events.opensearch import Conflict, OpenSearchHttp
from corpus.events.tests.helpers import env, mk_event, wait_until


async def _publish(cfg, events):
    pub = await KafkaPublisher(cfg).start()
    try:
        await pub.publish_many(events)
    finally:
        await pub.close()


async def test_dlq_after_five_failures_and_commit_continues():
    async with env(1) as (c, cfg, pools):
        evs = [mk_event("TaskCreated", {"task_id": str(uuid.uuid4())}) for _ in range(6)]
        poison = evs[2].event_id
        seen = collections.Counter()
        flaky_once = {evs[4].event_id: 1}

        async def handler(ev):
            seen[ev.event_id] += 1
            if ev.event_id == poison:
                raise ValueError("poison")
            if flaky_once.get(ev.event_id):
                flaky_once[ev.event_id] -= 1
                raise ValueError("transient")

        await _publish(cfg, evs)
        stop = asyncio.Event()
        r = ConsumerRunner("t-dlq", handler, cfg, backoff_base=0.01)
        t = asyncio.create_task(r.run_forever(stop))
        await wait_until(lambda: r.dead_lettered == 1 and r.handled == 5)
        stop.set()
        await t
        assert seen[poison] == 5 and seen[evs[4].event_id] == 2 and seen[evs[5].event_id] == 1
        dlq = AIOKafkaConsumer(f"{cfg.resource_prefix}-dlq", bootstrap_servers=cfg.kafka_bootstrap,
                               auto_offset_reset="earliest")
        await dlq.start()
        try:
            msgs = []
            while not msgs:
                for v in (await dlq.getmany(timeout_ms=1000)).values():
                    msgs += v
            assert len(msgs) == 1 and json.loads(msgs[0].value)["event_id"] == str(poison)
            assert dict(msgs[0].headers)["group"] == b"t-dlq"
        finally:
            await dlq.stop()
        # offsets were committed: a restart of the same group sees nothing
        again = collections.Counter()

        async def h2(ev):
            again[ev.event_id] += 1
        stop = asyncio.Event()
        r2 = ConsumerRunner("t-dlq", h2, cfg)
        t = asyncio.create_task(r2.run_forever(stop))
        await asyncio.sleep(4)
        stop.set()
        await t
        assert not again


async def test_undecodable_message_goes_to_dlq():
    async with env(1) as (c, cfg, pools):
        from aiokafka import AIOKafkaProducer
        await KafkaPublisher(cfg).start()  # creates topic
        p = AIOKafkaProducer(bootstrap_servers=cfg.kafka_bootstrap)
        await p.start()
        await p.send_and_wait(cfg.events_topic, b"not json")
        await p.stop()
        stop = asyncio.Event()

        async def h(ev):
            raise AssertionError("must not be called")
        r = ConsumerRunner("t-bad", h, cfg)
        t = asyncio.create_task(r.run_forever(stop))
        await wait_until(lambda: r.dead_lettered == 1)
        stop.set()
        await t


# ------------------------------------------------------------------ read model


class FakeOS:
    """In-memory OpenSearch with seq_no/primary_term optimistic concurrency."""

    def __init__(self):
        self.docs: dict[tuple[str, str], tuple[dict, int]] = {}
        self.seq = 0

    async def ensure_index(self, index, mappings=None):
        pass

    async def get(self, index, doc_id):
        await asyncio.sleep(0)
        d = self.docs.get((index, doc_id))
        return None if d is None else (json.loads(json.dumps(d[0])), d[1], 1)

    async def index(self, index, doc_id, body, if_seq_no=None, if_primary_term=None):
        await asyncio.sleep(0)
        cur = self.docs.get((index, doc_id))
        if (if_seq_no is None and cur is not None) or (if_seq_no is not None and (cur is None or cur[1] != if_seq_no)):
            raise Conflict("409")
        self.seq += 1
        self.docs[(index, doc_id)] = (json.loads(json.dumps(body)), self.seq)

    def snapshot(self):
        return {k: v[0] for k, v in self.docs.items()}


def _dispute_events():
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    did, tid, labeler, proj = (str(uuid.uuid4()) for _ in range(4))
    opened = mk_event("DisputeOpened", {"dispute_id": did, "dispute_ref": "d007x", "task_id": tid,
                                        "kind": "review_rejected", "ref_id": None, "labeler_id": labeler,
                                        "asset_id": str(uuid.uuid4())}, t0)
    resolved = mk_event("DisputeResolved", {"dispute_id": did, "dispute_ref": "d007x", "task_id": tid,
                                            "kind": "review_rejected", "resolution": "reject",
                                            "resolved_by": str(uuid.uuid4()), "labeler_id": labeler,
                                            "label_id": None}, t0 + timedelta(minutes=5))
    created = mk_event("TaskCreated", {"task_id": tid, "task_ref": "t007x", "kind": "label",
                                       "project_id": proj, "asset_id": opened.payload["asset_id"],
                                       "parent_task_id": None}, t0 - timedelta(minutes=5))
    submitted = mk_event("LabelSubmitted", {"task_id": tid, "task_ref": "t007x", "label_id": str(uuid.uuid4()),
                                            "worker_id": labeler, "kind": "label", "project_id": proj,
                                            "asset_id": opened.payload["asset_id"], "next_state": "in_review", "created_at": "x"},
                         t0 - timedelta(minutes=2))
    return [created, submitted, opened, resolved]


async def _fold(events):
    fake = FakeOS()
    rm = AdminReadModel(client=fake)
    for e in events:
        await rm.handle(e)
    return fake.snapshot(), rm


async def test_readmodel_ordering_and_duplicates_are_harmless():
    evs = _dispute_events()
    ref, _ = await _fold(evs)
    d = next(v for k, v in ref.items() if k[0].endswith("-disputes"))
    assert d["state"] == "resolved" and d["resolution"] == "reject" and d["asset_id"] and d["kind"]
    tk = next(v for k, v in ref.items() if k[0].endswith("-tasks"))
    assert tk["state"] == "rejected" and tk["task_ref"] == "t007x"
    rnd = random.Random(1)
    for _ in range(20):
        shuffled = evs + rnd.choices(evs, k=6)          # duplicates
        rnd.shuffle(shuffled)                           # reordering
        snap, rm = await _fold(shuffled)
        for k in ref:
            r, s = dict(ref[k]), dict(snap[k])
            assert r == s, k
    # a duplicate costs no write
    _, rm = await _fold(evs + evs)
    assert rm.writes <= 8 and rm.skipped >= 4


async def test_readmodel_concurrent_updates_with_conflicts():
    evs = _dispute_events()
    fake = FakeOS()
    rms = [AdminReadModel(client=fake) for _ in range(3)]
    await asyncio.gather(*[rms[i % 3].handle(e) for i, e in enumerate(evs * 5)])
    ref, _ = await _fold(evs)
    assert fake.snapshot() == ref


async def test_readmodel_real_opensearch_if_available():
    cfg_url = "http://127.0.0.1:16920"
    client = OpenSearchHttp(cfg_url)
    if not await client.reachable():
        await client.close()
        pytest.skip("OpenSearch not reachable on 16920")
    async with env(1) as (c, cfg, pools):
        rm = AdminReadModel(cfg, client=client)
        await rm.ensure_indices()
        try:
            for e in reversed(_dispute_events()):
                await rm.handle(e)
                await rm.handle(e)
            await client.refresh(rm.disputes_index)
            docs = await client.search(rm.disputes_index)
            assert len(docs) == 1 and docs[0]["state"] == "resolved"
        finally:
            await client.delete_index(rm.disputes_index)
            await client.delete_index(rm.tasks_index)
            await client.close()


# ------------------------------------------------------------------ audit + metrics


async def test_audit_sink_and_metrics_end_to_end(tmp_path):
    async with env(1) as (c, cfg, pools):
        evs = [mk_event("TaskCreated", {"task_id": str(uuid.uuid4())}) for _ in range(30)]
        await _publish(cfg, evs + evs[:10])           # 10 redelivered duplicates
        sink = AuditSink(cfg)
        mpath = tmp_path / "metrics.json"
        metrics = MetricsCounter(mpath, cfg, write_interval=0.2)
        stop = asyncio.Event()
        ts = [asyncio.create_task(sink.run_forever(stop)), asyncio.create_task(metrics.run_forever(stop))]
        try:
            await wait_until(lambda: sink.lines_written + sink.duplicates_skipped >= 40 and metrics.deliveries >= 40)
            stop.set()
            await asyncio.gather(*ts)
            lines = read_audit_lines(sink.s3, sink.bucket)
            ids = [l["event_id"] for l in lines]
            assert len(ids) == len(set(ids)) == 30 and set(ids) == {str(e.event_id) for e in evs}
            m = json.loads(mpath.read_text())
            assert m["counts"] == {"TaskCreated": 30} and m["deliveries"] == 40 and m["duplicates"] == 10
            assert set(m["event_ids"]) == set(ids)
            # restart: accumulates, redelivery is a duplicate, journal/JSON reload
            m2 = MetricsCounter(mpath, cfg)
            assert m2.counts == {"TaskCreated": 30} and len(m2.ids) == 30
        finally:
            s3 = sink.s3
            for o in s3.list_objects_v2(Bucket=sink.bucket).get("Contents", []):
                s3.delete_object(Bucket=sink.bucket, Key=o["Key"])
            s3.delete_bucket(Bucket=sink.bucket)


async def test_metrics_journal_survives_crash(tmp_path):
    async with env(1) as (c, cfg, pools):
        m = MetricsCounter(tmp_path / "m.json", cfg, write_interval=3600)
        e = mk_event("TaskCreated", {})
        await m.handle(e)
        await m.flush()                      # journal only (no JSON write yet), then "crash"
        m2 = MetricsCounter(tmp_path / "m.json", cfg)
        assert str(e.event_id) in m2.ids and m2.counts == {"TaskCreated": 1}


async def test_audit_flush_failure_retries_without_loss():
    async with env(1) as (c, cfg, pools):
        class S3:
            def __init__(self):
                self.fail, self.puts = 2, []

            def put_object(self, **kw):
                if self.fail:
                    self.fail -= 1
                    raise ConnectionError("s3 down")
                self.puts.append(kw)
        s3 = S3()
        sink = AuditSink(cfg, s3=s3)
        e = mk_event("TaskCreated", {})
        await sink.handle(e)
        for _ in range(2):
            with pytest.raises(ConnectionError):
                await sink.flush()
        await sink.flush()
        assert len(s3.puts) == 1 and str(e.event_id).encode() in s3.puts[0]["Body"]


# ------------------------------------------------------------------ transient vs poison (FINDING-250)


async def _dlq_msgs(cfg, wait: float = 3.0):
    c = AIOKafkaConsumer(f"{cfg.resource_prefix}-dlq", bootstrap_servers=cfg.kafka_bootstrap,
                         auto_offset_reset="earliest")
    await c.start()
    try:
        msgs = []
        end = asyncio.get_running_loop().time() + wait
        while asyncio.get_running_loop().time() < end:
            for v in (await c.getmany(timeout_ms=500)).values():
                msgs += v
        return msgs
    finally:
        await c.stop()


async def _lag0(r):
    return await r.lag() == 0


async def test_transient_outage_retries_without_dlq_or_commit():
    from corpus.common.errors import Unavailable
    async with env(1) as (c, cfg, pools):
        evs = [mk_event("TaskCreated", {"task_id": str(uuid.uuid4())}) for _ in range(3)]
        applied = collections.Counter()
        t0 = time.monotonic()

        async def handler(ev):
            if time.monotonic() - t0 < 10:
                raise Unavailable("identity down")
            applied[ev.event_id] += 1

        await _publish(cfg, evs)
        stop = asyncio.Event()
        r = ConsumerRunner("t-transient", handler, cfg, backoff_base=0.01)
        t = asyncio.create_task(r.run_forever(stop))
        await asyncio.sleep(6)  # well past the old ~3 s DLQ threshold
        assert r.dead_lettered == 0 and not applied
        assert r.stalled_seconds > 3 and r.transient_failures > 5
        assert await r.lag() == 3  # nothing committed during the outage
        await wait_until(lambda: len(applied) == 3, timeout=30)
        await wait_until(lambda: r.stalled_seconds == 0)
        await wait_until(lambda: _lag0(r), timeout=10)
        stop.set()
        await t
        assert all(applied[e.event_id] == 1 for e in evs) and r.dead_lettered == 0
        assert not await _dlq_msgs(cfg, 2)


async def test_poison_still_dead_lettered_and_transient_override():
    from corpus.common.errors import InvalidPayload, Unavailable
    async with env(1) as (c, cfg, pools):
        evs = [mk_event("TaskCreated", {"task_id": str(uuid.uuid4())}) for _ in range(2)]
        await _publish(cfg, evs)
        calls = collections.Counter()

        async def handler(ev):
            calls[ev.event_id] += 1
            if ev.event_id == evs[0].event_id:
                raise InvalidPayload("bad")
            raise Unavailable("x")

        stop = asyncio.Event()
        # override: Unavailable is NOT transient here, so both go to the DLQ after N attempts
        r = ConsumerRunner("t-override", handler, cfg, backoff_base=0.01, max_failures=3,
                           transient=(ConnectionError,))
        t = asyncio.create_task(r.run_forever(stop))
        await wait_until(lambda: r.dead_lettered == 2)
        stop.set()
        await t
        assert all(v == 3 for v in calls.values())


async def test_dlq_replay_round_trip():
    from corpus.events.consumer import dlq_replay
    async with env(1) as (c, cfg, pools):
        evs = [mk_event("TaskCreated", {"task_id": str(uuid.uuid4())}) for _ in range(3)]
        bad = evs[1].event_id
        await _publish(cfg, evs)
        fail = {"on": True}
        applied = collections.Counter()

        async def handler(ev):
            if ev.event_id == bad and fail["on"]:
                raise ValueError("poison until fixed")
            applied[ev.event_id] += 1

        stop = asyncio.Event()
        r = ConsumerRunner("t-replay", handler, cfg, backoff_base=0.01, max_failures=2)
        t = asyncio.create_task(r.run_forever(stop))
        await wait_until(lambda: r.dead_lettered == 1 and len(applied) == 2)
        assert await dlq_replay("other-group", cfg) == 0  # other groups' records are not replayed
        fail["on"] = False
        assert await dlq_replay("t-replay", cfg, since=time.time() + 3600) == 0
        assert await dlq_replay("t-replay", cfg, since=0) == 1
        await wait_until(lambda: applied[bad] == 1)
        stop.set()
        await t
        assert all(applied[e.event_id] == 1 for e in evs)
