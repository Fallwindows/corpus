"""Idempotency helpers (behavior.md §4 step 1/7). Use INSIDE the effect's transaction:

    replay = await idem.lookup(conn, worker_id, key, request_hash, bucket=b)  # raises IdempotencyConflict
    if replay is not None: return replay, True
    ... do the effect ...
    await idem.store(conn, worker_id, key, bucket, operation, request_hash, response_dict)

Race safety: two concurrent requests with the same key both miss the lookup; the second one's
store() hits the PRIMARY KEY and raises UniqueViolationError → its transaction rolls back. Callers
must then retry ONCE from the top (the retry finds the stored row and replays). `run_idempotent`
does exactly that.
"""
from __future__ import annotations

import hashlib
from typing import Any, Awaitable, Callable
from uuid import UUID

import asyncpg
import orjson

from corpus.common.errors import IdempotencyConflict


def request_hash(operation: str, target: str, body: dict[str, Any]) -> str:
    canon = orjson.dumps({"op": operation, "target": target, "body": body},
                         option=orjson.OPT_SORT_KEYS, default=str)
    return hashlib.sha256(canon).hexdigest()


async def lookup(conn: asyncpg.Connection, worker_id: UUID, key: str, req_hash: str, *,
                 bucket: int) -> dict | None:
    row = await conn.fetchrow(
        "SELECT request_hash, response FROM idempotency_keys "
        "WHERE worker_id=$1 AND bucket=$2 AND key=$3", worker_id, bucket, key)
    if row is None:
        return None
    if row["request_hash"] != req_hash:
        raise IdempotencyConflict(f"idempotency key {key!r} reused with a different request")
    return row["response"]


async def store(conn: asyncpg.Connection, worker_id: UUID, key: str, bucket: int, operation: str,
                req_hash: str, response: dict[str, Any]) -> None:
    await conn.execute(
        "INSERT INTO idempotency_keys (worker_id, key, bucket, operation, request_hash, response) "
        "VALUES ($1,$2,$3,$4,$5,$6)",
        worker_id, key, bucket, operation, req_hash, orjson.loads(orjson.dumps(response, default=str)))


async def run_idempotent(attempt: Callable[[], Awaitable[Any]]) -> Any:
    """Run attempt(); on a same-key race (UniqueViolation on idempotency_keys) retry once."""
    try:
        return await attempt()
    except asyncpg.UniqueViolationError as e:
        if "idempotency_keys" not in str(e.table_name or "") and "idempotency_keys_pkey" not in str(e):
            raise
        return await attempt()
