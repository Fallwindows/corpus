"""Worker status cache (behavior.md §2).

Redis key `{redis_prefix}wstatus:{worker_id}` = {"status", "status_version", "flagged"} with TTL
STATUS_CACHE_TTL_S (5 s). Miss → identity DB → set. The ladder deletes the key on every status
change (`invalidate`). Redis trouble never blocks a read: we fall back to the identity DB.
"""
from __future__ import annotations

import logging
from uuid import UUID

import asyncpg

from corpus.common.config import STATUS_CACHE_TTL_S, Settings, settings as default_settings
from corpus.common.errors import NotFound, Unavailable
from corpus.contracts.interfaces import CachedStatus
from corpus.core.routing.router import map_db_error

log = logging.getLogger(__name__)


def status_key(prefix: str, worker_id: UUID) -> str:
    return f"{prefix}wstatus:{worker_id}"


class RedisStatusCache:
    """Implements `StatusCache`."""

    def __init__(self, identity_pool: asyncpg.Pool, redis, settings: Settings | None = None,
                 *, ttl_s: int = STATUS_CACHE_TTL_S):
        self.identity = identity_pool
        self.redis = redis
        self.cfg = settings or default_settings()
        self.ttl_s = ttl_s

    def key(self, worker_id: UUID) -> str:
        return status_key(self.cfg.redis_prefix, worker_id)

    async def get(self, worker_id: UUID) -> CachedStatus:
        key = self.key(worker_id)
        if self.redis is not None:
            try:
                raw = await self.redis.get(key)
                if raw:
                    return CachedStatus.model_validate_json(raw)
            except Exception as e:  # cache is speed only; DB is the truth
                log.warning("status cache read failed for %s: %s", worker_id, e)
        try:
            row = await self.identity.fetchrow(
                "SELECT status, status_version, flagged FROM workers WHERE worker_id=$1", worker_id)
        except Exception as e:
            # FINDING-202: identity unreachable on a miss → UNAVAILABLE (503, retry same key),
            # never a raw connection error (→ 500).
            mapped = map_db_error(e)
            if isinstance(mapped, Unavailable):
                raise Unavailable(f"identity unreachable: {e}") from e
            raise
        if row is None:
            raise NotFound(f"worker {worker_id}")
        cs = CachedStatus(status=row["status"], status_version=row["status_version"],
                          flagged=row["flagged"])
        if self.redis is not None:
            try:
                await self.redis.set(key, cs.model_dump_json(), ex=self.ttl_s)
            except Exception as e:
                log.warning("status cache write failed for %s: %s", worker_id, e)
        return cs

    async def invalidate(self, worker_id: UUID) -> None:
        if self.redis is None:
            return
        try:
            await self.redis.delete(self.key(worker_id))
        except Exception as e:  # TTL (5 s) bounds staleness anyway
            log.warning("status cache invalidate failed for %s: %s", worker_id, e)
