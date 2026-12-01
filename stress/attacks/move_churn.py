"""Bucket-move churn with SIGKILLed movers, to run alongside load (breaker attack).

    python -m stress.attacks.move_churn --out DIR --seconds 300 [--parallel 3]

`--parallel` independent loops each pick a random bucket and move it to a random other shard with
`python -m corpus.rebalancer move`; every 3rd mover is SIGKILLed 50-600 ms in (any saga phase) and
then re-driven to completion. Writes DIR/move_churn.json.
"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from stress.attacks.ladder_attack import churn


async def amain(a):
    stop = asyncio.Event()
    logs: list = []
    buckets = list(range(4096))
    ts = [asyncio.create_task(churn(stop, buckets, logs)) for _ in range(a.parallel)]
    await asyncio.sleep(a.seconds)
    stop.set()
    await asyncio.gather(*ts)
    fails = [x for x in logs if (x["rc"] != 0 and not x["killed"]) or x.get("redrive_rc") not in (None, 0)]
    out = {"moves": len(logs), "killed": sum(x["killed"] for x in logs), "failures": fails[:50],
           "n_failures": len(fails), "log": logs}
    Path(a.out).mkdir(parents=True, exist_ok=True)
    (Path(a.out) / "move_churn.json").write_text(json.dumps(out, indent=1))
    print(json.dumps({k: v for k, v in out.items() if k != "log"}, indent=1)[:3000])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--seconds", type=float, default=300)
    ap.add_argument("--parallel", type=int, default=3)
    asyncio.run(amain(ap.parse_args()))


if __name__ == "__main__":
    main()
