"""Acceptance: 16 concurrent writers on 64 buckets while all 64 move from shard A to shard B."""
from __future__ import annotations

import asyncio
import json
import os
import time

import pytest

from corpus.common.db import Pools
from corpus.common.testing import temp_cluster
from corpus.rebalancer import PgRebalancer, RebalancerConfig, fence_stats
from corpus.rebalancer.tests.workload import Ack, Cluster, FakeRelay, Writer, check_exactly_once

N_WRITERS = 16
BUCKETS = list(range(0, 128, 2))        # 64 buckets owned by shard-0 (round robin over 2 shards)


@pytest.mark.parametrize("mode", ["full", "diff"])
async def test_move_64_buckets_under_16_writers(tmp_path, mode):
    async with temp_cluster(n_shards=2) as c:
        cl = await Cluster(c.identity_dsn, c.shard_dsns, pool_max=24).start()
        pools = await Pools(c.identity_dsn, cfg=c.settings(pool_max=24)).start()
        log_path = tmp_path / "events.jsonl"
        cfg = RebalancerConfig(move_concurrency=4, drain_timeout_s=30, events_log_path=str(log_path),
                               fenced_recopy=mode)
        rb = PgRebalancer(pools, None, None, c.settings(), config=cfg)
        ack = Ack()
        stop, relay_stop = asyncio.Event(), asyncio.Event()
        relay = FakeRelay(cl)
        wtasks, rtask = [], None
        try:
            writers = [Writer(cl, BUCKETS, ack, seed=i) for i in range(N_WRITERS)]
            wtasks = [asyncio.create_task(w.run(stop)) for w in writers]
            rtask = asyncio.create_task(relay.run(relay_stop))
            await asyncio.sleep(3.0)            # build up data first
            ops_before = ack.ops
            t0 = time.monotonic()
            sem = asyncio.Semaphore(cfg.move_concurrency)

            async def mv(b):
                async with sem:
                    return await rb.move_bucket_outcome(b, "shard-1")

            outs = await asyncio.gather(*(mv(b) for b in BUCKETS))
            move_s = time.monotonic() - t0
            ops_during = ack.ops - ops_before
            await asyncio.sleep(1.0)            # writers keep going on the new owner
            stop.set()
            await asyncio.gather(*wtasks)
            relay_stop.set()
            await rtask
            await relay.drain_all()

            assert all(o.status == "cleaned" for o in outs), [(o.bucket, o.status) for o in outs]
            res = await check_exactly_once(cl, ack, BUCKETS)
            assert not res["errors"], "\n".join(res["errors"][:40])
            # every acknowledged event was published at least once (dupes allowed: consumers dedupe)
            assert ack.rows["outbox"] <= {(e,) for e in relay.published}
            # nothing of the moved buckets remains on A
            a = cl.pools["shard-0"]
            for b in BUCKETS:
                assert await a.fetchval("SELECT count(*) FROM owned_buckets WHERE bucket=$1", b) == 0
            assert {(await cl.owner(b)) for b in BUCKETS} == {"shard-1"}
            fs = fence_stats(rb.fence_ms)
            lines = [json.loads(x) for x in log_path.read_text().splitlines()]
            assert sorted(x["bucket"] for x in lines if x["event_type"] == "BucketMoved") == BUCKETS
            summary = {"mode": mode, "loadavg1": round(os.getloadavg()[0], 1), "buckets": len(BUCKETS), "writers": N_WRITERS, "move_s": round(move_s, 2),
                       "ops_total": ack.ops, "ops_during_moves": ops_during,
                       "wrong_shard_retries": cl.wrong_shard_retries, "rows_acked": res["rows"],
                       "fence_ms": fs, "attempts_max": max(o.attempts for o in outs),
                       "rows_per_bucket_avg": round(sum(res["rows"].values()) / len(BUCKETS)),
                       "writer_blocked_ms": fence_stats([x * 1000 for x in cl.blocked_s]),
                       # router contract: 5 retries x 20-200 ms jitter ≈ 0.55 s typical, ≤ 1.0 s
                       "ops_blocked_over_0_55s": sum(1 for x in cl.blocked_s if x > 0.55),
                       "ops_blocked_over_1s": sum(1 for x in cl.blocked_s if x > 1.0)}
            print("\nCONCURRENT MOVE SUMMARY", json.dumps(summary))
            out = os.environ.get("REBAL_SUMMARY_OUT")
            if out:
                with open(out, "a") as f:
                    f.write(json.dumps(summary) + "\n")
            assert fs["n"] == len(BUCKETS)
            assert fs["max"] < cfg.fence_budget_s * 1000
            assert ops_during > 0 and cl.wrong_shard_retries > 0   # writes really raced the fences
        finally:
            stop.set(); relay_stop.set()
            await asyncio.gather(*wtasks, *([rtask] if rtask else []), return_exceptions=True)
            await cl.close()
            await pools.close()
