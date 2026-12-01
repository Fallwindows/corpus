"""Duplicate + reorder event delivery (breaker attack).

    python -m stress.attacks.kafka_replay --n 20000 --out DIR

Reads the last --n records of every partition of the events topic with a throw-away consumer
(no group commit), then re-produces them (same key, value and headers) in REVERSE order, shuffled
across partitions in blocks, so every consumer group (identity-ladder, metrics, …) sees each event
again, out of order. The consumers must dedupe on event_id (score_events UNIQUE, metrics id set).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
from pathlib import Path

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer, TopicPartition

from corpus.common.config import settings


async def amain(a):
    cfg = settings()
    topic = cfg.events_topic
    c = AIOKafkaConsumer(bootstrap_servers=cfg.kafka_bootstrap,
                         enable_auto_commit=False, group_id=None)
    await c.start()
    await c.topics()
    parts = [TopicPartition(topic, p) for p in (c.partitions_for_topic(topic) or range(6))]  # topic has 6 partitions (events handoff)
    c.assign(parts)
    ends = await c.end_offsets(parts)
    per = max(1, a.n // max(1, len(parts)))
    for tp in parts:
        c.seek(tp, max(0, ends[tp] - per))
    recs = []
    for tp in parts:
        while (await c.position(tp)) < ends[tp]:
            batch = await c.getmany(tp, timeout_ms=2000, max_records=5000)
            for msgs in batch.values():
                recs.extend(msgs)
            if not batch:
                break
    try:
        await c.stop()
    except BaseException:  # aiokafka raises CancelledError on stop without a group
        pass
    recs.reverse()
    blocks = [recs[i:i + 50] for i in range(0, len(recs), 50)]
    random.shuffle(blocks)
    p = AIOKafkaProducer(bootstrap_servers=cfg.kafka_bootstrap)
    await p.start()
    sent = 0
    for b in blocks:
        for m in b:
            await p.send(topic, key=m.key, value=m.value, headers=m.headers)
            sent += 1
    await p.flush()
    await p.stop()
    types = {}
    for m in recs:
        try:
            t = json.loads(m.value)["event_type"]
            types[t] = types.get(t, 0) + 1
        except Exception:
            pass
    out = {"replayed": sent, "partitions": len(parts), "event_types": types}
    Path(a.out).mkdir(parents=True, exist_ok=True)
    (Path(a.out) / "kafka_replay.json").write_text(json.dumps(out, indent=1))
    print(json.dumps(out))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=20000)
    ap.add_argument("--out", required=True)
    asyncio.run(amain(ap.parse_args()))


if __name__ == "__main__":
    main()
