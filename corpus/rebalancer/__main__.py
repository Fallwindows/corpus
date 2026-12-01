"""CLI:
    python -m corpus.rebalancer run [--interval 5] [--events-log PATH]
    python -m corpus.rebalancer move <bucket> <target_shard>
    python -m corpus.rebalancer status
Connection settings come from CORPUS_* env vars (corpus.common.config); tuning from CORPUS_REBAL_*.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal

from corpus.common.config import settings
from corpus.common.db import Pools
from corpus.rebalancer.config import RebalancerConfig
from corpus.rebalancer.provision import LocalDockerProvisioner
from corpus.rebalancer.rebalancer import PgRebalancer


async def _build(cfg: RebalancerConfig):
    s = settings()
    pools = await Pools(cfg=s).start()
    redis = None
    try:
        import redis.asyncio as aioredis
        redis = aioredis.from_url(s.redis_url)
        await redis.ping()
    except Exception as e:  # Redis is optional for the rebalancer
        logging.warning("redis unavailable (%s); running without apistats/shardload", e)
        redis = None
    return pools, redis, PgRebalancer(pools, LocalDockerProvisioner(s), redis, s, config=cfg)


async def _main(args) -> int:
    over = {}
    if getattr(args, "interval", None) is not None:
        over["interval_s"] = args.interval
    if getattr(args, "events_log", None):
        over["events_log_path"] = args.events_log
    cfg = RebalancerConfig.from_env(**over)
    pools, redis, rb = await _build(cfg)
    try:
        if args.cmd == "run":
            stop = asyncio.Event()
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(sig, stop.set)
            await rb.run_forever(stop)
        elif args.cmd == "move":
            out = await rb.move_bucket_outcome(args.bucket, args.target)
            print(json.dumps({"bucket": out.bucket, "status": out.status, "from": out.source,
                              "to": out.target, "epoch": out.epoch, "fence_ms": out.fence_ms,
                              "rows": out.rows, "attempts": out.attempts}))
        elif args.cmd == "status":
            print(json.dumps(await rb.status(), indent=2, default=str))
        return 0
    finally:
        if redis is not None:
            await redis.aclose()
        await pools.close()


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m corpus.rebalancer")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--interval", type=float, default=None)
    r.add_argument("--events-log", default=None)
    m = sub.add_parser("move")
    m.add_argument("bucket", type=int)
    m.add_argument("target")
    sub.add_parser("status")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    return asyncio.run(_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
