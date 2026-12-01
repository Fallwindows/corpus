"""ShardRouter — bucket → shard routing, claim ordering, WRONG_SHARD retry (behavior.md §0, §1).

* Caches identity `bucket_shard_map` + `routing_version`; a background loop polls
  `routing_version` every ROUTING_POLL_S (1 s) and reloads the map when it changes. Any
  `WrongShard` forces an immediate reload.
* `with_bucket(bucket, fn)` is the only way to run bucket-scoped work: it resolves the shard,
  calls fn(pool, shard_id), and on `WrongShard` refreshes + retries (WRONG_SHARD_MAX_RETRIES
  retries, 20–200 ms jitter). Exhausted retries / unreachable shard → `Unavailable`.
  asyncpg connection errors → `Unavailable`; trigger SQLSTATE P0002 → `InvalidState`.
* Claim ordering: per-process load score per shard =
      ewma_inflight + p95_latency_s * LATENCY_WEIGHT + redis_pressure
  where redis_pressure is the float in Redis `{prefix}shardload:{shard_id}` (published by the
  rebalancer; missing → 0).
* Publishes this process's per-shard stats to the per-process Redis hash
  `{prefix}apistats:{shard_id}:{proc}` (TTL 10 s) with fields `p95_ms`, `inflight`,
  `inflight_ewma`, `count_10s`, `errors_10s`, `ts` and `proc`; the rebalancer SCANs and aggregates
  these across live processes (FINDING-301). For one release it ALSO writes the legacy single hash
  `{prefix}apistats:{shard_id}` (same fields, last writer wins) for older readers. Best effort,
  Redis failures never fail a request.
"""
from __future__ import annotations

import asyncio
import logging
import os
import random
import socket
import time
from collections import deque
from contextlib import contextmanager
from typing import Any, Awaitable, Callable, Iterator, TypeVar

import asyncpg

from corpus.common.config import ROUTING_POLL_S, WRONG_SHARD_MAX_RETRIES, WRONG_SHARD_RETRY_BUDGET_S, Settings
from corpus.common.config import settings as _default_settings
from corpus.common.db import Pools
from corpus.common.errors import CorpusError, InvalidState, Unavailable, WrongShard

log = logging.getLogger(__name__)
T = TypeVar("T")

STATS_WINDOW_S = 10.0
STATS_MAX_SAMPLES = 4096
EWMA_ALPHA = 0.2
LATENCY_WEIGHT = 100.0        # 10 ms of p95 latency weighs like 1 in-flight request
APISTATS_TTL_S = 10
REDIS_TIMEOUT_S = 0.25
BACKOFF_MIN_S, BACKOFF_MAX_S = 0.020, 0.200

# asyncpg / OS errors that mean "the shard is unreachable" (not a logical error).
_CONN_ERRORS: tuple[type[BaseException], ...] = (
    OSError,
    asyncio.TimeoutError,
    asyncpg.PostgresConnectionError,
    asyncpg.CannotConnectNowError,
    asyncpg.TooManyConnectionsError,
    asyncpg.AdminShutdownError,
    asyncpg.CrashShutdownError,
)


def map_db_error(e: BaseException) -> BaseException:
    """Translate a raw DB exception into a CorpusError where the contract says so; else return e."""
    if isinstance(e, CorpusError):
        return e
    if isinstance(e, asyncpg.PostgresError) and getattr(e, "sqlstate", None) == "P0002":
        return InvalidState(str(e))
    if isinstance(e, asyncpg.UniqueViolationError):
        return e  # run_idempotent / callers handle these
    if isinstance(e, _CONN_ERRORS):
        return Unavailable(f"shard unreachable: {e}")
    return e


class _ShardStats:
    __slots__ = ("inflight", "ewma", "samples")

    def __init__(self) -> None:
        self.inflight = 0
        self.ewma = 0.0
        self.samples: deque[tuple[float, float, bool]] = deque(maxlen=STATS_MAX_SAMPLES)

    def _prune(self, now: float) -> None:
        cutoff = now - STATS_WINDOW_S
        while self.samples and self.samples[0][0] < cutoff:
            self.samples.popleft()

    def tick_ewma(self) -> None:
        self.ewma = EWMA_ALPHA * self.inflight + (1 - EWMA_ALPHA) * self.ewma

    def p95(self, now: float) -> float:
        self._prune(now)
        if not self.samples:
            return 0.0
        xs = sorted(s[1] for s in self.samples)
        return xs[min(len(xs) - 1, int(0.95 * len(xs)))]

    def counts(self, now: float) -> tuple[int, int]:
        self._prune(now)
        return len(self.samples), sum(1 for s in self.samples if not s[2])


class ShardRouter:
    """Implements corpus.contracts.interfaces.Router."""

    def __init__(self, pools: Pools, redis: Any | None, settings: Settings | None = None):
        self.pools = pools
        self.redis = redis
        self.cfg = settings or _default_settings()
        self.poll_s = ROUTING_POLL_S
        self._map: dict[int, str] = {}
        self._version: int = -1
        self._active_shards: list[str] = []
        self._stats: dict[str, _ShardStats] = {}
        self._pressure: dict[str, float] = {}
        self._refresh_lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._proc = f"{socket.gethostname()}:{os.getpid()}:{id(self):x}"

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> "ShardRouter":
        await self.refresh(force=True)
        if self._task is None:
            self._task = asyncio.create_task(self._poll_loop(), name="shard-router-poll")
        return self

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    async def _poll_loop(self) -> None:
        while True:
            await asyncio.sleep(self.poll_s)
            try:
                await self.refresh()
            except Exception as e:  # identity down: keep serving from the cached map
                log.warning("routing refresh failed: %s", e)
            for st in self._stats.values():
                st.tick_ewma()
            await self._sync_redis()

    # ------------------------------------------------------------------ map
    @property
    def version(self) -> int:
        return self._version

    async def refresh(self, force: bool = False) -> int:
        assert self.pools.identity is not None, "Pools.start() first"
        async with self._refresh_lock:
            try:
                if not force and self._map:
                    v = await self.pools.identity.fetchval(
                        "SELECT version FROM routing_version WHERE id = 1")
                    if v == self._version:
                        return self._version
                async with self.pools.identity.acquire() as conn:
                    async with conn.transaction(isolation="repeatable_read", readonly=True):
                        v = await conn.fetchval("SELECT version FROM routing_version WHERE id = 1")
                        rows = await conn.fetch("SELECT bucket, shard_id FROM bucket_shard_map")
                        shards = await conn.fetch(
                            "SELECT shard_id FROM shards WHERE state = 'active' ORDER BY shard_id")
                new_map = {r["bucket"]: r["shard_id"] for r in rows}
                if set(new_map.values()) - set(self.pools.shard_ids()) or force:
                    await self.pools.reload_shards()
            except _CONN_ERRORS as e:
                raise Unavailable(f"identity unreachable: {e}") from e
            self._map = new_map
            self._active_shards = [r["shard_id"] for r in shards]
            self._version = v
            return v

    async def shard_for_bucket(self, bucket: int) -> str:
        if not self._map:
            await self.refresh(force=True)
        try:
            return self._map[bucket]
        except KeyError:
            raise Unavailable(f"bucket {bucket} has no shard") from None

    # ------------------------------------------------------------------ load / ordering
    def _st(self, shard_id: str) -> _ShardStats:
        st = self._stats.get(shard_id)
        if st is None:
            st = self._stats[shard_id] = _ShardStats()
        return st

    def record_latency(self, shard_id: str, seconds: float, ok: bool) -> None:
        self._st(shard_id).samples.append((time.monotonic(), seconds, ok))

    @contextmanager
    def track(self, shard_id: str) -> Iterator[None]:
        """Count an in-flight request against shard_id and record its latency."""
        st = self._st(shard_id)
        st.inflight += 1
        st.tick_ewma()
        t0 = time.monotonic()
        ok = False
        try:
            yield
            ok = True
        finally:
            st.inflight -= 1
            self.record_latency(shard_id, time.monotonic() - t0, ok)

    def load_score(self, shard_id: str) -> float:
        st = self._st(shard_id)
        return (st.ewma + st.p95(time.monotonic()) * LATENCY_WEIGHT
                + self._pressure.get(shard_id, 0.0))

    async def claim_order(self) -> list[str]:
        if not self._active_shards:
            await self.refresh(force=True)
        shards = list(self._active_shards)
        random.shuffle(shards)  # break ties randomly so equal shards share claim traffic
        return sorted(shards, key=self.load_score)

    # ------------------------------------------------------------------ redis (best effort)
    def _key(self, kind: str, shard_id: str) -> str:
        return f"{self.cfg.redis_prefix}{kind}:{shard_id}"

    def apistats_key(self, shard_id: str) -> str:
        """This process's per-process stats hash for `shard_id`."""
        return f"{self.cfg.redis_prefix}apistats:{shard_id}:{self._proc}"

    async def _sync_redis(self) -> None:
        if self.redis is None:
            return
        shards = sorted(set(self._active_shards) | set(self._stats))
        if not shards:
            return
        try:
            vals = await asyncio.wait_for(
                self.redis.mget([self._key("shardload", s) for s in shards]), REDIS_TIMEOUT_S)
            pressure = {}
            for s, v in zip(shards, vals):
                try:
                    pressure[s] = float(v) if v is not None else 0.0
                except (TypeError, ValueError):
                    pressure[s] = 0.0
            self._pressure = pressure
            now = time.monotonic()
            pipe = self.redis.pipeline(transaction=False)
            for s in self._stats:
                st = self._stats[s]
                n, errs = st.counts(now)
                mapping = {"p95_ms": round(st.p95(now) * 1000, 3),
                           "inflight": st.inflight,
                           "inflight_ewma": round(st.ewma, 3),
                           "count_10s": n, "errors_10s": errs,
                           "ts": time.time(), "proc": self._proc}
                # Per-process key (FINDING-301): the rebalancer aggregates across processes.
                # The legacy single key (last writer wins) is kept for one release.
                for key in (self.apistats_key(s), self._key("apistats", s)):
                    pipe.hset(key, mapping=mapping)
                    pipe.expire(key, APISTATS_TTL_S)
            await asyncio.wait_for(pipe.execute(), REDIS_TIMEOUT_S)
        except Exception as e:
            log.debug("redis stats sync skipped: %s", e)

    async def publish_stats_now(self) -> None:
        """Test/ops hook: run one Redis sync immediately."""
        await self._sync_redis()

    # ------------------------------------------------------------------ bucket-scoped execution
    async def with_bucket(self, bucket: int, fn: Callable[[asyncpg.Pool, str], Awaitable[T]]) -> T:
        last: BaseException | None = None
        deadline = time.monotonic() + WRONG_SHARD_RETRY_BUDGET_S
        attempt = -1
        while True:
            attempt += 1
            if attempt > WRONG_SHARD_MAX_RETRIES and time.monotonic() >= deadline:
                break
            if attempt:
                await asyncio.sleep(random.uniform(BACKOFF_MIN_S, BACKOFF_MAX_S))
                try:
                    await self.refresh(force=True)
                except Unavailable as e:
                    last = e
                    continue
            shard_id = await self.shard_for_bucket(bucket)
            pool = await self.pools.shard(shard_id)     # raises Unavailable if unreachable
            try:
                with self.track(shard_id):
                    return await fn(pool, shard_id)
            except WrongShard as e:
                last = e
                continue
            except BaseException as e:
                # Orchestrator change (decisions.md #14): map connection errors → Unavailable and
                # P0002 → InvalidState here so every caller (review, admin, ingest, ladder) gets
                # contract errors. map_db_error returns UniqueViolationError UNCHANGED, which
                # idem.run_idempotent relies on.
                mapped = map_db_error(e)
                if mapped is e:
                    raise
                raise mapped from e
        raise Unavailable(f"bucket {bucket}: routing did not settle within "
                          f"{WRONG_SHARD_RETRY_BUDGET_S}s / {attempt} attempts ({last})")

    async def with_shard(self, shard_id: str, fn: Callable[[asyncpg.Pool], Awaitable[T]]) -> T:
        """Shard-scoped (not bucket-scoped) work, e.g. a claim attempt or a sweep. Tracks load,
        maps errors; no WrongShard retry (callers check ownership per row)."""
        try:
            pool = await self.pools.shard(shard_id)
            with self.track(shard_id):
                return await fn(pool)
        except BaseException as e:
            mapped = map_db_error(e)
            if mapped is e:
                raise
            raise mapped from e
