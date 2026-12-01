"""Database access shared by all modules: identity pool, per-shard pools, ownership-checked
transactions (behavior.md §1). Only this module creates asyncpg pools."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from typing import AsyncIterator

import asyncpg

from corpus.common.config import Settings, settings
from corpus.common.errors import Unavailable, WrongShard


async def _init_conn(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
    await conn.set_type_codec("json", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def create_pool(dsn: str, cfg: Settings | None = None, **kw) -> asyncpg.Pool:
    cfg = cfg or settings()
    return await asyncpg.create_pool(
        dsn, min_size=kw.pop("min_size", cfg.pool_min), max_size=kw.pop("max_size", cfg.pool_max),
        init=_init_conn, command_timeout=kw.pop("command_timeout", 30), **kw)


def _rewrite_host(dsn: str) -> str:
    """Optional host rewrite for processes that see the shards under another hostname, e.g. k3d
    pods: CORPUS_DSN_HOST_MAP="127.0.0.1=host.k3d.internal" (comma-separated pairs). The DSNs stored
    in identity.shards stay host-local (127.0.0.1:1654x)."""
    import os
    spec = os.environ.get("CORPUS_DSN_HOST_MAP", "")
    for pair in filter(None, spec.split(",")):
        src, dst = pair.split("=", 1)
        dsn = dsn.replace(f"@{src}:", f"@{dst}:")
    return dsn


class Pools:
    """Identity pool + lazily created shard pools keyed by shard_id (DSNs from identity.shards)."""

    def __init__(self, identity_dsn: str | None = None, cfg: Settings | None = None):
        self.cfg = cfg or settings()
        self.identity_dsn = identity_dsn or self.cfg.identity_dsn
        self.identity: asyncpg.Pool | None = None
        self._shards: dict[str, asyncpg.Pool] = {}
        self._dsns: dict[str, str] = {}
        self._lock = asyncio.Lock()

    async def start(self) -> "Pools":
        self.identity = await create_pool(self.identity_dsn, self.cfg)
        await self.reload_shards()
        return self

    async def reload_shards(self) -> dict[str, str]:
        assert self.identity is not None
        rows = await self.identity.fetch(
            "SELECT shard_id, dsn FROM shards WHERE state IN ('active','draining')")
        self._dsns = {r["shard_id"]: _rewrite_host(r["dsn"]) for r in rows}
        return dict(self._dsns)

    def shard_ids(self) -> list[str]:
        return sorted(self._dsns)

    async def shard(self, shard_id: str) -> asyncpg.Pool:
        pool = self._shards.get(shard_id)
        if pool is not None:
            return pool
        async with self._lock:
            pool = self._shards.get(shard_id)
            if pool is None:
                if shard_id not in self._dsns:
                    await self.reload_shards()
                if shard_id not in self._dsns:
                    raise Unavailable(f"unknown shard {shard_id}")
                try:
                    pool = await create_pool(self._dsns[shard_id], self.cfg)
                except (OSError, asyncpg.PostgresError) as e:
                    raise Unavailable(f"shard {shard_id} unreachable: {e}") from e
                self._shards[shard_id] = pool
            return pool

    async def close(self) -> None:
        for p in self._shards.values():
            await p.close()
        self._shards.clear()
        if self.identity is not None:
            await self.identity.close()


# --------------------------------------------------------------------------- connection death
# FINDING-305: errors that mean "the database connection died / is unusable" (shard or identity
# crashed mid-request). The API maps these to 503 UNAVAILABLE + Retry-After: 1 (behavior.md §11,
# decisions #27) so a client retries with the same Idempotency-Key — safe, because the transaction
# either committed (replay returns it) or rolled back.

# Types that by themselves mean the connection is gone. PostgresConnectionError covers
# ConnectionDoesNotExistError, ConnectionFailureError, ClientCannotConnectError,
# ConnectionRejectionError, TransactionResolutionUnknownError, ProtocolViolationError.
# NOT OperatorInterventionError wholesale (that includes QueryCanceledError).
_DEATH_TYPES: tuple[type[BaseException], ...] = (
    OSError,                       # incl. ConnectionError (refused/reset/broken pipe)
    asyncio.TimeoutError,          # == builtin TimeoutError on 3.11+ (decisions #27)
    asyncpg.PostgresConnectionError,
    asyncpg.CannotConnectNowError,
    asyncpg.TooManyConnectionsError,
    asyncpg.AdminShutdownError,
    asyncpg.CrashShutdownError,
)

# asyncpg client-side errors are only connection death when their message says so (or they were
# raised while handling a death error). InterfaceError's subclasses (DataError,
# ClientConfigurationError, ...) are programming errors and are matched by EXACT type only.
_DEATH_MESSAGES = (
    "connection is closed",            # Connection._check_open / connresource ("the underlying ...")
    "connection was closed",           # ConnectionDoesNotExistError text, re-raised as InterfaceError
    "not connected",                   # protocol after the socket dropped
    "cannot switch to state",          # protocol state machine left mid-operation by a dead socket
    "pool is closing",                 # pod shutting down
)


def _is_death_type(e: BaseException) -> bool:
    return isinstance(e, _DEATH_TYPES)


def is_connection_death(e: BaseException) -> bool:
    """True if `e` means a DB connection died or became unusable (→ 503, retryable).

    * Any of `_DEATH_TYPES` (OSError/ConnectionError, TimeoutError, PostgresConnectionError
      family, AdminShutdownError, CrashShutdownError, CannotConnectNow, TooManyConnections).
    * `asyncpg.InterfaceError` / `asyncpg.InternalClientError` of EXACTLY that type, when the message
      names a closed/broken connection, or when the error was raised while handling (or from) a
      death-type error (e.g. `Transaction.__aexit__` after AdminShutdownError).
    Everything else — including InterfaceError subclasses such as DataError, and unrelated errors
    raised while handling a connection error — is NOT connection death (stays 500)."""
    if _is_death_type(e):
        return True
    if type(e) in (asyncpg.InterfaceError, asyncpg.InternalClientError):
        msg = str(e).lower()
        if any(m in msg for m in _DEATH_MESSAGES):
            return True
        seen: set[int] = set()
        link = e.__cause__ or e.__context__
        while link is not None and id(link) not in seen:
            seen.add(id(link))
            if _is_death_type(link):
                return True
            link = link.__cause__ or link.__context__
    return False


async def assert_bucket_active(conn: asyncpg.Connection, bucket: int) -> int:
    """Must be called INSIDE a write transaction before touching rows of `bucket`.
    Returns the bucket epoch; raises WrongShard unless the bucket is active here."""
    row = await conn.fetchrow(
        "SELECT state, epoch FROM owned_buckets WHERE bucket = $1 FOR SHARE", bucket)
    if row is None or row["state"] != "active":
        raise WrongShard(f"bucket {bucket} not active on this shard")
    return row["epoch"]


@asynccontextmanager
async def bucket_tx(pool: asyncpg.Pool, bucket: int) -> AsyncIterator[asyncpg.Connection]:
    """Transaction on a shard with the ownership check already done."""
    try:
        conn_cm = pool.acquire()
        conn = await conn_cm.__aenter__()
    except (OSError, asyncpg.PostgresError, asyncio.TimeoutError) as e:
        raise Unavailable(str(e)) from e
    try:
        async with conn.transaction():
            await assert_bucket_active(conn, bucket)
            yield conn
    finally:
        await conn_cm.__aexit__(None, None, None)


_READABLE_STATES = ("active", "fenced")


async def assert_bucket_readable(conn: asyncpg.Connection, bucket: int) -> None:
    """Ownership check for bucket-scoped READS (plain SELECT, no lock). `active` and `fenced`
    buckets hold the bucket's complete data here; a missing row (moved + cleaned, or never owned)
    or `incoming` raises WrongShard so `router.with_bucket` refreshes its map and retries.
    Run it in the same snapshot as the read (see `bucket_read`), otherwise a cleanup can commit
    between the check and the read."""
    state = await conn.fetchval("SELECT state FROM owned_buckets WHERE bucket = $1", bucket)
    if state not in _READABLE_STATES:
        raise WrongShard(f"bucket {bucket} not readable on this shard (state={state})")


@asynccontextmanager
async def bucket_read(pool: asyncpg.Pool, bucket: int) -> AsyncIterator[asyncpg.Connection]:
    """Read-only REPEATABLE READ transaction with the read ownership check done first, so the
    check and every following read see one snapshot (the rebalancer deletes the bucket's rows and
    its owned_buckets row in ONE transaction)."""
    try:
        conn_cm = pool.acquire()
        conn = await conn_cm.__aenter__()
    except (OSError, asyncpg.PostgresError, asyncio.TimeoutError) as e:
        raise Unavailable(str(e)) from e
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            await assert_bucket_readable(conn, bucket)
            yield conn
    finally:
        await conn_cm.__aexit__(None, None, None)


@asynccontextmanager
async def maintenance(conn: asyncpg.Connection) -> AsyncIterator[asyncpg.Connection]:
    """Transaction in maintenance mode (append-only + transition triggers bypassed).
    ONLY the rebalancer may use this (schema.sql header)."""
    async with conn.transaction():
        await conn.execute("SET LOCAL corpus.maintenance = 'on'")
        yield conn
