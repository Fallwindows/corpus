#!/usr/bin/env python3
"""Time the progress page's per-shard queries (corpus/core/progress.py `aggregate`) on ONE shard database.

    python3 scripts/time_progress.py <shard dsn> [--days 14] [--timeout 30]

Read-only (REPEATABLE READ, READ ONLY) with a statement timeout, so it is safe on a huge shard: a query that
does not finish in --timeout seconds is reported as "> N s" and cancelled. Decisions.md #82: the target is
2 s for the whole page; above that, add a rollup or read the counts from the OpenSearch task index.
Needs the repo's Python environment (asyncpg).
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncpg  # noqa: E402

from corpus.core.progress import aggregate  # noqa: E402


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("dsn")
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--timeout", type=float, default=30.0, help="statement timeout per query, seconds")
    a = ap.parse_args()
    conn = await asyncpg.connect(a.dsn, command_timeout=a.timeout + 5)
    since = datetime.now(timezone.utc) - timedelta(days=a.days)
    try:
        await conn.execute(f"SET statement_timeout = {int(a.timeout * 1000)}")
        t0 = time.monotonic()
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            n = {t: await conn.fetchval(f"SELECT reltuples::bigint FROM pg_class WHERE relname = '{t}'")
                 for t in ("tasks", "assets", "label_versions", "consensus_pairs")}
            print("planner row estimates:", n)
            try:
                out = await aggregate(conn, bucket=None, project_id=None, since=since)
            except asyncpg.QueryCanceledError:
                print(f"RESULT: the aggregate did not finish in {a.timeout:.0f} s (cancelled): over the 2 s budget")
                return 2
        secs = time.monotonic() - t0
        print({k: len(v) for k, v in out.items()}, f"-> {secs:.2f} s for this shard")
        print("RESULT:", "within" if secs <= 2 else "OVER", "the 2 s budget (one shard; shards are read in parallel)")
        return 0 if secs <= 2 else 2
    finally:
        await conn.close()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
