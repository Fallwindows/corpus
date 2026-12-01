"""python -m corpus.events relay | consume <admin|audit|metrics> [--out PATH] | dlq-replay --group G [--since T]"""
from __future__ import annotations

import argparse
import asyncio
import logging
import signal

from corpus.common.config import settings
from corpus.common.db import Pools
from corpus.events import AdminReadModel, AuditSink, KafkaPublisher, MetricsCounter, OutboxRelay


async def _main(args: argparse.Namespace) -> None:
    cfg = settings()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for s in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(s, stop.set)
    if args.cmd == "relay":
        pools = await Pools(cfg=cfg).start()
        pub = await KafkaPublisher(cfg).start()
        try:
            await OutboxRelay(pools, pub, cfg).run_forever(stop)
        finally:
            await pub.close()
            await pools.close()
    elif args.cmd == "dlq-replay":
        from corpus.events.consumer import dlq_replay
        n = await dlq_replay(args.group, cfg, _parse_since(args.since))
        print(f"replayed {n} message(s) for group {args.group}")
    elif args.which == "admin":
        await AdminReadModel(cfg).run_forever(stop)
    elif args.which == "audit":
        await AuditSink(cfg).run_forever(stop)
    else:
        await MetricsCounter(args.out, cfg).run_forever(stop)


def _parse_since(v: str | None) -> float | None:
    """Epoch seconds, or an ISO-8601 timestamp (naive = UTC)."""
    if v is None:
        return None
    try:
        return float(v)
    except ValueError:
        from datetime import datetime, timezone
        d = datetime.fromisoformat(v)
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def main() -> None:
    ap = argparse.ArgumentParser(prog="python -m corpus.events")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("relay")
    c = sub.add_parser("consume")
    c.add_argument("which", choices=["admin", "audit", "metrics"])
    c.add_argument("--out", default="metrics.json", help="metrics: JSON output path")
    d = sub.add_parser("dlq-replay", help="re-publish a group's DLQ messages to the main topic")
    d.add_argument("--group", required=True)
    d.add_argument("--since", default=None, help="epoch seconds or ISO-8601; default: everything")
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_main(ap.parse_args()))


if __name__ == "__main__":
    main()
