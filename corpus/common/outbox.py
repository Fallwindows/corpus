"""The ONE way to write an event (behavior.md §9). Call inside the same transaction as the change."""
from __future__ import annotations

import uuid
from typing import Any
from uuid import UUID

import asyncpg


async def emit(conn: asyncpg.Connection, *, bucket: int, event_type: str, aggregate_id: UUID,
               payload: dict[str, Any], event_id: UUID | None = None) -> UUID:
    eid = event_id or uuid.uuid4()
    await conn.execute(
        "INSERT INTO outbox (event_id, bucket, event_type, aggregate_id, payload) "
        "VALUES ($1, $2, $3, $4, $5)",
        eid, bucket, event_type, aggregate_id, _jsonable(payload))
    return eid


def _jsonable(v: Any) -> Any:
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, UUID):
        return str(v)
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return v
