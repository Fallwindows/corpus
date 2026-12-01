"""Bounded-staleness worker status reads for shard transactions (FINDING-201, behavior.md §2, I8).

The 2×TTL `not_before` margin assumes the status a mutating request acts on is at most
STATUS_CACHE_TTL_S old when the cache returns it AND that the request commits "immediately" after
the read. The router's WRONG_SHARD retry loop (up to 7 s) and fence waits break the second half, so:

* `StatusGuard.read()` is called at the start of EVERY attempt (inside the function passed to
  `router.with_bucket`), so each retry re-checks;
* `StatusGuard.confirm()` is called right before the idempotency store / commit: if the read is
  older than `max_age_s` (STATUS_CACHE_TTL_S) it is re-read, and if the status changed the attempt
  aborts with `StatusChanged` and the caller re-runs it with the fresh status.

So a label commits at most TTL (cache staleness) + TTL (read → commit) after a status change.
"""
from __future__ import annotations

import time
from uuid import UUID

from corpus.common.config import STATUS_CACHE_TTL_S
from corpus.common.errors import Unavailable
from corpus.contracts.interfaces import StatusCache, WorkerStatus

# How many times an attempt is re-run because the status changed under it before we give up.
MAX_STATUS_RERUNS = 3


class StatusChanged(Exception):
    """Internal: the worker's status changed between the attempt's read and its commit."""


class StatusGuard:
    def __init__(self, cache: StatusCache, worker_id: UUID, max_age_s: float = STATUS_CACHE_TTL_S):
        self.cache = cache
        self.worker_id = worker_id
        self.max_age_s = max_age_s
        self.status: WorkerStatus | None = None
        self.read_at = 0.0

    async def read(self) -> WorkerStatus:
        self.status = WorkerStatus((await self.cache.get(self.worker_id)).status)
        self.read_at = time.monotonic()
        return self.status

    def stale(self) -> bool:
        return time.monotonic() - self.read_at > self.max_age_s

    async def confirm(self) -> None:
        """Call right before commit. Re-reads a stale status; raises StatusChanged if it moved."""
        if not self.stale():
            return
        used = self.status
        fresh = await self.read()
        if fresh != used:
            raise StatusChanged(f"worker {self.worker_id}: {used} -> {fresh}")


async def rerun_on_status_change(attempt, what: str):
    """Run `attempt()` (one shard transaction that reads/confirms a StatusGuard); re-run it when the
    status changed between its read and its commit (the transaction has rolled back by then)."""
    for _ in range(MAX_STATUS_RERUNS):
        try:
            return await attempt()
        except StatusChanged:
            continue
    raise Unavailable(f"{what}: worker status kept changing; retry with the same key")
