"""Metrics consumer with a long snapshot interval (FINDING-306 workaround; product untouched).

    python -m stress.attacks.metrics_consumer --out PATH [--write-interval 600]

Same as `python -m corpus.events consume metrics --out PATH` but MetricsCounter(write_interval=...).
New ids are still appended to <PATH>.journal at every batch end (before the offset commit), and the
checker unions JSON + journal, so nothing is lost; only the full JSON rewrite is rarer."""
import argparse
import asyncio
import signal

from corpus.common.config import settings
from corpus.events.metrics import MetricsCounter


async def amain(a):
    mc = MetricsCounter(a.out, settings(), write_interval=a.write_interval)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for s in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(s, stop.set)
    await mc.run_forever(stop)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--write-interval", type=float, default=600)
    asyncio.run(amain(ap.parse_args()))


if __name__ == "__main__":
    main()
