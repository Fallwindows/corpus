"""Apply docs/contracts/schema.sql to shards / identity and initialise routing.

    python -m corpus.common.migrate identity <dsn>
    python -m corpus.common.migrate shard <dsn>
    python -m corpus.common.migrate init-routing <identity_dsn> shard-0=<dsn> [shard-1=<dsn> ...]
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import asyncpg

SCHEMA = Path(__file__).resolve().parents[2] / "docs" / "contracts" / "schema.sql"
_SPLIT = "-- >>> PART 2: IDENTITY SCHEMA"


def schema_parts() -> tuple[str, str]:
    text = SCHEMA.read_text()
    shard, identity = text.split(_SPLIT, 1)
    identity = identity.split("\n", 1)[1]  # drop the rest of the marker comment line
    return shard, "CREATE EXTENSION IF NOT EXISTS pgcrypto;\n" + identity


def _idempotent(sql: str) -> str:
    # Triggers have no IF NOT EXISTS in PG16: make CREATE TRIGGER re-runnable.
    return sql.replace("CREATE TRIGGER", "CREATE OR REPLACE TRIGGER")


async def apply_shard(dsn_or_conn) -> None:
    await _apply(dsn_or_conn, _idempotent(schema_parts()[0]))


async def apply_identity(dsn_or_conn) -> None:
    await _apply(dsn_or_conn, _idempotent(schema_parts()[1]))


async def _apply(dsn_or_conn, sql: str) -> None:
    if isinstance(dsn_or_conn, str):
        conn = await asyncpg.connect(dsn_or_conn)
        try:
            async with conn.transaction():
                await conn.execute(sql)
        finally:
            await conn.close()
    else:
        async with dsn_or_conn.transaction():
            await dsn_or_conn.execute(sql)


async def init_routing(identity_dsn: str, shards: dict[str, str], assign: str = "round_robin") -> None:
    """Register shards and assign all 4096 buckets (round_robin: bucket % n; single: all to first).
    Writes identity bucket_shard_map and each shard's owned_buckets. Idempotent for a fresh setup."""
    ids = list(shards)
    idc = await asyncpg.connect(identity_dsn)
    try:
        async with idc.transaction():
            for sid, dsn in shards.items():
                await idc.execute(
                    "INSERT INTO shards (shard_id, dsn, state) VALUES ($1,$2,'active') "
                    "ON CONFLICT (shard_id) DO UPDATE SET dsn = EXCLUDED.dsn, state='active'", sid, dsn)
            rows = [(b, ids[b % len(ids)] if assign == "round_robin" else ids[0]) for b in range(4096)]
            await idc.executemany(
                "INSERT INTO bucket_shard_map (bucket, shard_id, epoch) VALUES ($1,$2,1) "
                "ON CONFLICT (bucket) DO UPDATE SET shard_id = EXCLUDED.shard_id", rows)
            await idc.execute("UPDATE routing_version SET version = version + 1 WHERE id = 1")
    finally:
        await idc.close()
    for sid, dsn in shards.items():
        c = await asyncpg.connect(dsn)
        try:
            owned = [(b,) for b, s in rows if s == sid]
            async with c.transaction():
                await c.executemany(
                    "INSERT INTO owned_buckets (bucket, state, epoch) VALUES ($1,'active',1) "
                    "ON CONFLICT (bucket) DO UPDATE SET state='active', epoch=1", owned)
        finally:
            await c.close()


def main(argv: list[str]) -> None:
    cmd = argv[0]
    if cmd == "identity":
        asyncio.run(apply_identity(argv[1]))
    elif cmd == "shard":
        asyncio.run(apply_shard(argv[1]))
    elif cmd == "init-routing":
        shards = dict(a.split("=", 1) for a in argv[2:])
        asyncio.run(init_routing(argv[1], shards,
                                 assign="single" if len(shards) == 1 else "round_robin"))
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
