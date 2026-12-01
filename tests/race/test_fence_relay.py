"""Claims/submits racing bucket moves (real corpus.rebalancer, fenced window widened by a hook),
and two outbox relays running at once against real Redpanda with the real metrics consumer."""
from __future__ import annotations

import asyncio
import random
import uuid
from collections import Counter

import pytest

from corpus.common.errors import Unavailable
from corpus.contracts.interfaces import ClaimRequest, SubmitRequest
from tests.invariants.harness import (MemoryPublisher, make_env, new_project, new_workers,
                                      seed_tasks)
from tests.invariants.procs import outcome

from .common import quiesce_and_check

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_claims_and_submits_during_bucket_fence(tmp_path):
    from corpus.events.relay import OutboxRelay
    from corpus.rebalancer import PgRebalancer

    async with make_env(4, run_dir=tmp_path / "run", pool_max=12) as env:
        bucket = 0x2a8          # owned by shard-0 under round robin
        project = await new_project(env.pools)
        await seed_tasks(env.pools, env.router, project, [bucket] * 1500)
        workers = await new_workers(env.pools, 40)
        stats = Counter()
        stop = asyncio.Event()
        fenced_claims = Counter()
        in_fence = asyncio.Event()

        async def hook(point, b):
            if point == "phase:fenced":
                in_fence.set()
                await asyncio.sleep(0.4)        # widen the fenced window under load
                in_fence.clear()

        from tests.invariants.harness import Pump
        pump = Pump(env)                   # the background relay publishes into pump.pub
        relay = OutboxRelay(env.pools, pump.pub, env.cfg, poll_interval=0.02)
        relay_task = asyncio.create_task(relay.run_forever(stop))
        rb = PgRebalancer(env.pools, None, env.redis, env.cfg, hook=hook)

        async def worker(w):
            while not stop.is_set():
                try:
                    lease = await env.engine.claim(w, ClaimRequest(project_id=project.project_id))
                except BaseException as e:  # noqa: BLE001
                    stats["claim_" + outcome(e)] += 1
                    await asyncio.sleep(0.01)
                    continue
                if lease is None:
                    stats["claim_none"] += 1
                    await asyncio.sleep(0.005)
                    continue
                if in_fence.is_set():
                    fenced_claims["during_fence"] += 1
                env.acks.claim(w, lease)
                await asyncio.sleep(random.uniform(0, 0.6))     # think time: spans the fence
                if in_fence.is_set():
                    fenced_claims["submit_during_fence"] += 1
                key = str(uuid.uuid4())
                req = SubmitRequest(lease_token=lease.lease_token, schema_id="freeform",
                                    schema_version=1, payload={"text": "x"})
                for attempt in range(20):          # client retries 503 with the SAME key
                    try:
                        res, rep = await env.engine.submit(w, lease.task_ref, key, req)
                    except Unavailable:
                        stats["submit_UNAVAILABLE"] += 1
                        await asyncio.sleep(0.05)
                        continue
                    except BaseException as e:  # noqa: BLE001
                        stats["submit_" + outcome(e)] += 1
                        break
                    env.acks.submit(w, lease.task_ref, key, res, rep, lease.lease_token)
                    stats["submit_replay" if rep else "submit_ok"] += 1
                    break

        tasks = [asyncio.create_task(worker(w)) for w in workers]
        moves = []
        try:
            for target in ("shard-1", "shard-2", "shard-3", "shard-0", "shard-2"):
                await asyncio.sleep(0.2)
                out = await rb.move_bucket_outcome(bucket, target, drain_wait_s=20)
                moves.append((target, out.status, out.fence_ms))
        finally:
            await asyncio.sleep(0.3)
            stop.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            await relay_task
        print("\nmoves:", moves, "\nstats:", dict(stats), dict(fenced_claims))
        assert all(s == "cleaned" for _, s, _ in moves), moves
        assert not [k for k in stats if "UNEXPECTED" in k], stats
        assert stats["submit_ok"] > 50
        assert fenced_claims["submit_during_fence"] > 0, "load did not overlap the fenced window"
        await quiesce_and_check(env, pump=pump)


async def test_outbox_relay_double_run_real_kafka(tmp_path):
    from corpus.events.metrics import MetricsCounter
    from corpus.events.publisher import KafkaPublisher, delete_topics
    from corpus.events.relay import OutboxRelay

    async with make_env(4, run_dir=tmp_path / "run") as env:
        project = await new_project(env.pools, spot_check_rate=0.3, double_label_rate=0.3)
        await seed_tasks(env.pools, env.router, project, [random.randrange(4096) for _ in range(300)])
        workers = await new_workers(env.pools, 20)
        pubs = [await KafkaPublisher(env.cfg).start(), await KafkaPublisher(env.cfg).start()]
        stop_relay, stop_metrics = asyncio.Event(), asyncio.Event()
        relays = [OutboxRelay(env.pools, p, env.cfg, poll_interval=0.01, batch=50) for p in pubs]
        rtasks = [asyncio.create_task(r.run_forever(stop_relay)) for r in relays]
        metrics = MetricsCounter(env.run_dir / "metrics.json", env.cfg, write_interval=0.5)
        mtask = asyncio.create_task(metrics.run_forever(stop_metrics))
        try:
            async def worker(w):
                while True:
                    lease = await env.engine.claim(w, ClaimRequest(project_id=project.project_id))
                    if lease is None:
                        return
                    env.acks.claim(w, lease)
                    key = str(uuid.uuid4())
                    res, rep = await env.engine.submit(w, lease.task_ref, key, SubmitRequest(
                        lease_token=lease.lease_token, schema_id="freeform", schema_version=1,
                        payload={"text": random.choice(["a", "b"])}))
                    env.acks.submit(w, lease.task_ref, key, res, rep, lease.lease_token)

            await asyncio.gather(*(worker(w) for w in workers))
            # both relays drain everything; then wait for the consumer to see every id
            want: set[str] = set()
            for _ in range(600):
                lag = sum((await relays[0].lag()).values())
                want = set()
                for sid in env.pools.shard_ids():
                    want |= {str(r["event_id"]) for r in await (await env.pools.shard(sid)).fetch(
                        "SELECT event_id FROM outbox")}
                if lag == 0 and want <= metrics.ids:
                    break
                await asyncio.sleep(0.1)
            pub_counts = [sum(r.published.values()) for r in relays]
            print("\nrelay published:", pub_counts, "outbox:", len(want), "seen:", len(metrics.ids),
                  "deliveries:", metrics.deliveries, "dups:", metrics.duplicates)
            assert all(n > 0 for n in pub_counts), "both relays should have done work"
        finally:
            stop_relay.set()
            stop_metrics.set()
            await asyncio.gather(*rtasks, mtask, return_exceptions=True)
            for p in pubs:
                await p.close()
        # quiesce WITHOUT re-relaying (expire+sweep emit new LeaseExpired rows only if leases
        # remain, and there are none: every claim was submitted)
        from tests.invariants.check import check
        rep = await check(env.identity_dsn, env.run_dir)
        await delete_topics(env.cfg.kafka_bootstrap, [env.cfg.events_topic])
        assert rep.ok, rep.summary(40)
        assert rep.stats["metrics_ids"] >= len(want)
