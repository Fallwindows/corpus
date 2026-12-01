"""python -m corpus.ingest {setup|synth|run}"""
from __future__ import annotations

import argparse
import asyncio
import signal
from uuid import UUID

from corpus.common.config import settings


def main() -> None:
    ap = argparse.ArgumentParser(prog="corpus.ingest")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup", help="create buckets/queues/table/notification")
    s = sub.add_parser("synth", help="upload synthetic files to the vendor-drop bucket")
    s.add_argument("--n", type=int, required=True)
    s.add_argument("--project", type=UUID, required=True)
    s.add_argument("--gold", type=int, default=0, help="first K files are gold items")
    s.add_argument("--video-every", type=int, default=0, help="every M-th file is a (reused) clip")
    s.add_argument("--seed", type=int, default=0)
    r = sub.add_parser("run", help="run an ingest worker until SIGINT/SIGTERM")
    r.add_argument("--concurrency", type=int, default=8)
    a = ap.parse_args()
    cfg = settings()

    if a.cmd == "setup":
        from corpus.ingest.aws import setup_resources
        print(setup_resources(cfg))
    elif a.cmd == "synth":
        from corpus.ingest.aws import setup_resources
        from corpus.ingest.synth import upload
        setup_resources(cfg)
        res = upload(cfg, a.project, a.n, gold=a.gold, video_every=a.video_every, seed=a.seed)
        print(f"uploaded {len(res['keys'])} files, {res['bytes']} bytes")
    else:
        asyncio.run(_run(cfg, a.concurrency))


async def _run(cfg, concurrency: int) -> None:
    from corpus.common.db import Pools
    from corpus.core.routing import ShardRouter
    from corpus.ingest.aws import setup_resources
    from corpus.ingest.worker import IngestWorker
    import redis.asyncio as aioredis

    setup_resources(cfg)
    pools = await Pools(cfg.identity_dsn, cfg).start()
    rd = aioredis.from_url(cfg.redis_url)
    router = ShardRouter(pools, rd, cfg)
    await router.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        await IngestWorker(pools, router, cfg, concurrency=concurrency).run_forever(stop)
    finally:
        await router.close()
        await rd.aclose()
        await pools.close()


if __name__ == "__main__":
    main()
