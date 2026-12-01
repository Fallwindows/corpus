"""Finalize a partial seed without loading more (breaker; C on the ~17.1M-asset shard, decisions #40).

    python -m stress.attacks.seed_finalize --shards DSN[,DSN] [--vacuum]

Calls stress.seed.gen.finalize(): rebuild the deferred secondary indexes from schema.sql, then ANALYZE
(VACUUM only with --vacuum) and CHECKPOINT. Prints DB size before/after."""
import argparse
import asyncio
import time

import asyncpg

from stress.seed import gen


async def amain(a):
    dsns = a.shards.split(",")
    for d in dsns:
        c = await asyncpg.connect(d)
        print(d, "before", await c.fetchval("SELECT pg_size_pretty(pg_database_size(current_database()))"),
              "index state", await c.fetchval("SELECT v FROM cpx_seed_meta WHERE k='indexes'"), flush=True)
        await c.close()
    t0 = time.monotonic()
    await gen.finalize(dsns, vacuum=a.vacuum, log=lambda m: print(m, flush=True))
    for d in dsns:
        c = await asyncpg.connect(d)
        print(d, "after", await c.fetchval("SELECT pg_size_pretty(pg_database_size(current_database()))"),
              "assets", await c.fetchval("SELECT count(*) FROM assets"),
              "tasks", await c.fetchval("SELECT count(*) FROM tasks"), flush=True)
        await c.close()
    print(f"total {time.monotonic() - t0:.0f}s")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--shards", required=True)
    ap.add_argument("--vacuum", action="store_true")
    asyncio.run(amain(ap.parse_args()))


if __name__ == "__main__":
    main()
