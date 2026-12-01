"""Worker entrypoints:  python -m corpus.cli <sweeper|ladder|relay|rebalancer|ingest|bootstrap> [opts]

All heavy imports are lazy so a missing sibling module only breaks the command that needs it.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import uuid
from typing import Any

log = logging.getLogger("corpus.cli")

DEMO_PROJECT_ID = uuid.uuid5(uuid.NAMESPACE_DNS, "corpus-demo-project")
SHARD_BASE_PORT = 16540
IDENTITY_DSN = "postgresql://corpus:corpus@127.0.0.1:16530/corpus_identity"


def shard_dsn(i: int) -> str:
    return f"postgresql://corpus:corpus@127.0.0.1:{SHARD_BASE_PORT + i}/corpus"


def _stop_event() -> asyncio.Event:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover
            pass
    return stop


async def _run(component: Any, stop: asyncio.Event) -> None:
    """Run a component exposing run_forever(stop) or start()/stop()/close()."""
    if hasattr(component, "run_forever"):
        await component.run_forever(stop)
        return
    await component.start()
    try:
        await stop.wait()
    finally:
        for name in ("stop", "close"):
            if hasattr(component, name):
                await getattr(component, name)()
                break


async def _maybe_close(obj: Any) -> None:
    for name in ("close", "stop", "aclose"):
        if hasattr(obj, name):
            r = getattr(obj, name)()
            if asyncio.iscoroutine(r):
                await r
            return


# --------------------------------------------------------------------------- sweeper


async def sweeper_loop(engine: Any, shard_ids: Any, stop: asyncio.Event, interval: float = 1.0) -> None:
    """Every `interval` s call engine.sweep_expired per shard (concurrently). `shard_ids` is a
    callable returning the current list so newly provisioned shards are picked up."""
    async def one(sid: str) -> None:
        try:
            n = await engine.sweep_expired(sid)
            if n:
                log.info("swept %d expired leases on %s", n, sid)
        except Exception:  # noqa: BLE001
            log.exception("sweep failed on %s", sid)

    while not stop.is_set():
        await asyncio.gather(*(one(s) for s in shard_ids()))
        try:
            await asyncio.wait_for(stop.wait(), interval)
        except asyncio.TimeoutError:
            pass


async def cmd_sweeper(args) -> None:
    from corpus.api.app import build_engine_stack
    from corpus.common.config import settings

    pools, redis, router, cache, engine, close = await build_engine_stack(settings())
    stop = _stop_event()

    async def refresh() -> None:
        while not stop.is_set():
            try:
                await pools.reload_shards()
            except Exception:  # noqa: BLE001
                log.exception("reload_shards failed")
            try:
                await asyncio.wait_for(stop.wait(), 5)
            except asyncio.TimeoutError:
                pass

    rt = asyncio.create_task(refresh())
    try:
        await sweeper_loop(engine, pools.shard_ids, stop, args.interval)
    finally:
        rt.cancel()
        await close()


# --------------------------------------------------------------------------- ladder


async def cmd_ladder(args) -> None:
    import redis.asyncio as aioredis

    from corpus.common.config import settings
    from corpus.common.db import Pools
    from corpus.core.routing import ShardRouter
    from corpus.events import ConsumerRunner
    from corpus.identity import PgLadder

    cfg = settings()
    pools = await Pools(cfg.identity_dsn, cfg).start()
    redis = aioredis.from_url(cfg.redis_url, decode_responses=False, max_connections=cfg.redis_max_connections)
    router = ShardRouter(pools, redis, cfg)
    await router.start()
    from corpus.events import KafkaPublisher
    publisher = await KafkaPublisher(cfg).start()  # decisions.md #21 (FINDING-102)
    ladder = PgLadder(pools, router, redis, cfg, publisher=publisher.publish)
    runner = ConsumerRunner("identity-ladder", ladder.handle_event, cfg)
    stop = _stop_event()
    tasks = [asyncio.create_task(_run(ladder, stop)), asyncio.create_task(_run(runner, stop))]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        for d in done:
            d.result()
    finally:
        stop.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await router.close()
        await redis.aclose()
        await pools.close()
        await publisher.close()


# --------------------------------------------------------------------------- relay / rebalancer / ingest


async def cmd_relay(args) -> None:
    from corpus.common.config import settings
    from corpus.common.db import Pools
    from corpus.events import KafkaPublisher, OutboxRelay

    cfg = settings()
    pools = await Pools(cfg.identity_dsn, cfg).start()
    publisher = KafkaPublisher(cfg)
    if hasattr(publisher, "start"):
        await publisher.start()
    stop = _stop_event()
    try:
        await _run(OutboxRelay(pools, publisher, cfg), stop)
    finally:
        await _maybe_close(publisher)
        await pools.close()


async def cmd_rebalancer(args) -> None:
    import redis.asyncio as aioredis

    from corpus.common.config import settings
    from corpus.common.db import Pools
    from corpus.rebalancer import LocalDockerProvisioner, PgRebalancer

    cfg = settings()
    pools = await Pools(cfg.identity_dsn, cfg).start()
    redis = aioredis.from_url(cfg.redis_url, decode_responses=False, max_connections=cfg.redis_max_connections)
    reb = PgRebalancer(pools, LocalDockerProvisioner(cfg), redis, cfg)
    stop = _stop_event()
    try:
        if hasattr(reb, "run_forever"):
            await reb.run_forever(stop)
        else:   # Rebalancer protocol only guarantees tick(); behavior.md §8: policy every 5 s
            while not stop.is_set():
                try:
                    await reb.tick()
                except Exception:  # noqa: BLE001
                    log.exception("rebalancer tick failed")
                try:
                    await asyncio.wait_for(stop.wait(), args.interval)
                except asyncio.TimeoutError:
                    pass
    finally:
        await redis.aclose()
        await pools.close()


async def cmd_ingest(args) -> None:
    import redis.asyncio as aioredis

    from corpus.common.config import settings
    from corpus.common.db import Pools
    from corpus.core.routing import ShardRouter
    from corpus.ingest import IngestWorker

    cfg = settings()
    pools = await Pools(cfg.identity_dsn, cfg).start()
    redis = aioredis.from_url(cfg.redis_url, decode_responses=False, max_connections=cfg.redis_max_connections)
    router = ShardRouter(pools, redis, cfg)
    await router.start()
    try:
        await _run(IngestWorker(pools, router, cfg), _stop_event())
    finally:
        await router.close()
        await redis.aclose()
        await pools.close()


# --------------------------------------------------------------------------- bootstrap


async def bootstrap(identity_dsn: str, shard_dsns: dict[str, str], *, force_routing: bool = False,
                    project_id: uuid.UUID = DEMO_PROJECT_ID, project_name: str = "demo-bbox") -> dict:
    """Apply schemas, initialise routing, create the demo project. Safe to re-run: routing is only
    (re)initialised when bucket_shard_map is empty (or force_routing)."""
    import asyncpg

    from corpus.common.db import create_pool
    from corpus.common.migrate import apply_identity, apply_shard, init_routing
    from corpus.common.projects import create_project
    from corpus.contracts.interfaces import ProjectConfig

    await apply_identity(identity_dsn)
    for dsn in shard_dsns.values():
        await apply_shard(dsn)
    c = await asyncpg.connect(identity_dsn)
    try:
        mapped = await c.fetchval("SELECT count(*) FROM bucket_shard_map")
    finally:
        await c.close()
    routed = False
    if mapped == 0 or force_routing:
        await init_routing(identity_dsn, shard_dsns, assign="single" if len(shard_dsns) == 1 else "round_robin")
        routed = True
    pool = await create_pool(identity_dsn, min_size=1, max_size=2)
    try:
        await create_project(pool, ProjectConfig(project_id=project_id, name=project_name,
                                                 schema_id="bbox", schema_version=1))
    finally:
        await pool.close()
    return {"project_id": str(project_id), "shards": list(shard_dsns), "routing_initialised": routed}


async def cmd_bootstrap(args) -> None:
    n = args.shards
    shards = {f"shard-{i}": shard_dsn(i) for i in range(n)}
    out = await bootstrap(args.identity_dsn, shards, force_routing=args.force_routing)
    print(f"bootstrapped {n} shard(s); demo project_id={out['project_id']} "
          f"routing_initialised={out['routing_initialised']}")


# --------------------------------------------------------------------------- main


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="corpus.cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sweeper", help="return expired leases to queued, every --interval s per shard")
    s.add_argument("--interval", type=float, default=1.0)
    sub.add_parser("ladder", help="ladder sagas + identity-ladder event consumer")
    sub.add_parser("relay", help="outbox relay to Kafka")
    r = sub.add_parser("rebalancer", help="shard rebalancer")
    r.add_argument("--interval", type=float, default=5.0)
    sub.add_parser("ingest", help="ingest worker")
    b = sub.add_parser("bootstrap", help="apply schemas, init routing, create demo project")
    b.add_argument("--shards", type=int, default=1)
    b.add_argument("--identity-dsn", default=IDENTITY_DSN)
    b.add_argument("--force-routing", action="store_true",
                   help="re-assign all buckets even if bucket_shard_map is populated (DESTRUCTIVE)")
    return p


COMMANDS = {"sweeper": cmd_sweeper, "ladder": cmd_ladder, "relay": cmd_relay,
            "rebalancer": cmd_rebalancer, "ingest": cmd_ingest, "bootstrap": cmd_bootstrap}


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    args = build_parser().parse_args(argv)
    asyncio.run(COMMANDS[args.cmd](args))


if __name__ == "__main__":
    main()
