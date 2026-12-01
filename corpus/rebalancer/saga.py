"""The bucket-move saga (behavior.md §8), resumable from `bucket_migrations.phase`.

Discipline: every step performs its effect idempotently and only THEN records the next phase, so a
crash between an effect and its phase record just repeats the (idempotent) effect on resume. The one
exception is the switch: the map update, routing_version bump and `phase='switched'` share ONE
identity transaction, so `fenced` ⇔ map not switched (abort allowed) and `switched` ⇔ map switched
(roll forward only).

    planned     -> target owned_buckets(bucket,'incoming',map epoch)   (stale target rows wiped)
    copying     -> full copy pass                                    -> watermark
    catching_up -> passes with mod_seq > watermark until < catchup_min_rows; then FENCE the source
    fenced      -> FULL re-copy + per-table count/pk-checksum/row-checksum verify, budget check,
                   then [map→target, epoch+1, routing_version+1, phase=switched] in one identity tx
    switched    -> target owned_buckets active(new epoch); wait for source outbox drain;
                   delete the bucket on the source (+ its owned_buckets row) in one maintenance tx
    cleaned
Abort (only before `switched`): unfence source → delete target rows + incoming row → phase aborted.
The abort re-validates under the migration row lock (identity) that the map still points to the
source and holds that lock across the unfence/wipe, so it serialises with `_switch` even when the
advisory lock was lost and another driver advanced the saga; a migration found `switched` is
rolled forward instead (FINDING-252). Phase records are guarded by their expected predecessor.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import asyncpg

from corpus.common.db import Pools
from corpus.rebalancer import copy as cp
from corpus.rebalancer.config import RebalancerConfig

log = logging.getLogger("corpus.rebalancer")

LIVE = ("planned", "copying", "catching_up", "fenced", "switched")
PRE_SWITCH = ("planned", "copying", "catching_up", "fenced")
# phase -> phases it may be recorded from (a stale driver cannot resurrect / rewind a migration)
_PREV = {"copying": ("planned", "copying"), "catching_up": ("copying", "catching_up"),
         "fenced": ("catching_up", "fenced"), "cleaned": ("switched", "cleaned")}
_LOCK_NS = 0x52424C  # advisory-lock namespace ("RBL")

Hook = Callable[[str, int], Any]


class MigrationError(Exception):
    """A migration cannot proceed (inconsistent state, verify failure after retries, ...)."""


class MigrationBusy(MigrationError):
    """Another process holds the bucket's migration lock."""


class AbortMigration(Exception):
    """Raised inside the saga (or by a test hook at `fenced:verify`) to roll a pre-switch migration
    back: source unfenced, target wiped, phase `aborted`."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


_Abort = AbortMigration


@dataclass
class MoveOutcome:
    bucket: int
    migration_id: uuid.UUID | None
    source: str | None
    target: str
    status: str                  # 'cleaned' | 'switched' (cleanup pending drain) | 'noop'
    epoch: int | None = None
    fence_ms: float | None = None
    rows: int = 0
    attempts: int = 1


class Mover:
    def __init__(self, pools: Pools, cfg: RebalancerConfig,
                 on_moved: Callable[[MoveOutcome], Awaitable[None]] | None = None,
                 hook: Hook | None = None):
        self.pools = pools
        self.cfg = cfg
        self.on_moved = on_moved
        self.hook = hook
        self.fence_ms_log: list[float] = []      # every completed fenced window (ms)
        self._fence_t0: dict[uuid.UUID, float] = {}
        self._rows: dict[uuid.UUID, int] = {}
        self._announced: set[uuid.UUID] = set()   # BucketMoved emitted (once per process)

    # ----------------------------------------------------------------------------- helpers
    async def _hook(self, point: str, bucket: int) -> None:
        if self.hook is not None:
            r = self.hook(point, bucket)
            if inspect.isawaitable(r):
                await r

    @property
    def identity(self) -> asyncpg.Pool:
        assert self.pools.identity is not None
        return self.pools.identity

    async def _shard(self, shard_id: str) -> asyncpg.Pool:
        if shard_id not in self.pools.shard_ids():
            await self.pools.reload_shards()
        return await self.pools.shard(shard_id)

    @asynccontextmanager
    async def bucket_lock(self, bucket: int):
        """Session advisory lock on a dedicated identity connection: one driver per bucket across
        all processes (CLI `move` vs `run`). Released when the connection is released or dies."""
        conn = await self.identity.acquire()
        try:
            deadline = time.monotonic() + self.cfg.lock_wait_s
            while not await conn.fetchval("SELECT pg_try_advisory_lock($1, $2)", _LOCK_NS, bucket):
                if time.monotonic() > deadline:
                    raise MigrationBusy(f"bucket {bucket} is being migrated by another process")
                await asyncio.sleep(0.05)
            try:
                yield
            finally:
                try:
                    await conn.execute("SELECT pg_advisory_unlock($1, $2)", _LOCK_NS, bucket)
                except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as e:
                    # the lock connection died: the lock is gone with it (nothing to release)
                    log.warning("bucket %s: advisory unlock failed (connection lost): %r", bucket, e)
        finally:
            try:
                await self.identity.release(conn)
            except (asyncpg.InterfaceError, OSError):
                pass

    async def live_migration(self, bucket: int) -> asyncpg.Record | None:
        return await self.identity.fetchrow(
            "SELECT * FROM bucket_migrations WHERE bucket = $1 AND phase <> ALL($2::text[])",
            bucket, ["cleaned", "aborted"])

    async def _set_phase(self, mig_id: uuid.UUID, phase: str, watermark: int | None = None) -> None:
        r = await self.identity.fetchval(
            "UPDATE bucket_migrations SET phase = $2, watermark = COALESCE($3, watermark), "
            "updated_at = now() WHERE migration_id = $1 AND phase = ANY($4::text[]) RETURNING phase",
            mig_id, phase, watermark, list(_PREV[phase]))
        if r is None:
            cur = await self.identity.fetchval(
                "SELECT phase FROM bucket_migrations WHERE migration_id = $1", mig_id)
            raise MigrationError(f"migration {mig_id}: cannot record {phase}, phase is {cur} "
                                 "(advanced by another driver?)")

    async def plan(self, bucket: int, target: str) -> asyncpg.Record | None:
        """Create a `planned` migration (no-op if one is live or the bucket is already there)."""
        live = await self.live_migration(bucket)
        if live is not None:
            return live
        cur = await self.identity.fetchrow(
            "SELECT shard_id FROM bucket_shard_map WHERE bucket = $1", bucket)
        if cur is None:
            raise MigrationError(f"bucket {bucket} not in bucket_shard_map")
        if cur["shard_id"] == target:
            return None
        row = await self.identity.fetchrow(
            "INSERT INTO bucket_migrations (migration_id, bucket, source_shard, target_shard, phase) "
            "VALUES ($1,$2,$3,$4,'planned') "
            "ON CONFLICT (bucket) WHERE phase NOT IN ('cleaned','aborted') DO NOTHING RETURNING *",
            uuid.uuid4(), bucket, cur["shard_id"], target)
        return row or await self.live_migration(bucket)

    # ----------------------------------------------------------------------------- entry point
    async def move_bucket(self, bucket: int, target: str, *, drain_wait_s: float | None = None
                          ) -> MoveOutcome:
        drain_wait = self.cfg.drain_timeout_s if drain_wait_s is None else drain_wait_s
        async with self.bucket_lock(bucket):
            attempts = 0
            while True:
                mig = await self.plan(bucket, target)
                if mig is None:
                    return MoveOutcome(bucket, None, None, target, "noop", attempts=attempts)
                attempts += 1
                try:
                    out = await self._drive(mig, drain_wait)
                except _Abort as a:
                    log.warning("bucket %s migration %s aborted: %s", bucket, mig["migration_id"], a.reason)
                    if attempts >= self.cfg.max_attempts:
                        raise MigrationError(f"bucket {bucket}: aborted {attempts}x, last: {a.reason}")
                    await asyncio.sleep(min(2.0, 0.2 * attempts))
                    continue
                out.attempts = attempts
                if out.status == "cleaned" and mig["target_shard"] != target:
                    continue  # resumed someone else's migration; now move to the requested target
                return out

    # ----------------------------------------------------------------------------- the saga
    async def _drive(self, mig: asyncpg.Record, drain_wait: float) -> MoveOutcome:
        b = mig["bucket"]
        mid = mig["migration_id"]
        src_id, dst_id = mig["source_shard"], mig["target_shard"]
        src, dst = await self._shard(src_id), await self._shard(dst_id)
        phase = mig["phase"]
        watermark = mig["watermark"]

        if phase == "planned":
            await self._step_plan(src, dst, b)
            await self._hook("planned:target_written", b)
            await self._set_phase(mid, "copying")
            await self._hook("phase:copying", b)
            phase = "copying"

        if phase in ("copying", "catching_up", "fenced"):
            await self._ensure_incoming(dst, b)   # re-establish the precondition on resume

        if phase == "copying":
            res = await self._pass(src, dst, b, None)
            self._rows[mid] = res.rows
            await self._hook("copying:target_written", b)
            watermark = res.max_mod_seq
            await self._set_phase(mid, "catching_up", watermark)
            await self._hook("phase:catching_up", b)
            phase = "catching_up"

        if phase == "catching_up":
            for _ in range(self.cfg.catchup_max_passes):
                try:
                    res = await self._pass(src, dst, b, watermark)
                except asyncpg.IntegrityConstraintViolationError:
                    # mod_seq passes can miss rows committed out of order: a child newer than the
                    # watermark whose parent was invisible earlier (FK), or a missed dispute
                    # resolution followed by a newer open dispute of the same task
                    # (disputes_one_open_per_task, FINDING-253). The failed pass rolled back as a
                    # whole; fall back to a full pass (ordered resolved-before-open). The fenced
                    # full re-copy + verify stays the correctness step.
                    res = await self._pass(src, dst, b, None)
                watermark = max(watermark, res.max_mod_seq)
                await self._set_phase(mid, "catching_up", watermark)
                if res.rows < self.cfg.catchup_min_rows:
                    break
            await self._hook("catching_up:before_fence", b)
            await self._fence(src, b, mid)
            await self._hook("catching_up:source_fenced", b)
            try:
                await self._set_phase(mid, "fenced")
            except MigrationError:
                # another driver aborted/advanced the migration meanwhile: undo our fence only if
                # that is still legal (re-validated under the identity lock)
                await self._abort(mig, src, dst)
                raise
            await self._hook("phase:fenced", b)
            phase = "fenced"

        if phase == "fenced":
            rolled_forward = False
            try:
                if mid not in self._fence_t0:      # resumed after a crash: re-assert the fence
                    await self._fence(src, b, mid)
                remaining = self.cfg.fence_budget_s - (time.monotonic() - self._fence_t0[mid])
                try:
                    async with asyncio.timeout(max(0.0, remaining)):
                        bad = await self._recopy_verify(src, dst, b, mid)
                except TimeoutError:
                    raise _Abort(f"fenced window over budget ({self.cfg.fence_budget_s}s)")
                if bad:
                    raise _Abort("verify mismatch: " + "; ".join(bad))
            except _Abort:
                if await self._abort(mig, src, dst) != "switched":
                    raise
                rolled_forward = True
            except Exception as e:
                # ANY failure under the fence (timeout, dropped connection, constraint error) rolls
                # back: the source must not stay fenced (§8). If the abort itself fails the
                # migration stays live in 'fenced' and the next drive retries / aborts it.
                if await self._abort(mig, src, dst) != "switched":
                    raise _Abort(f"error under fence: {e!r}") from e
                rolled_forward = True
            if rolled_forward:
                # another driver (we lost the advisory lock) already switched: roll forward only
                log.warning("bucket %s migration %s: abort found it switched; rolling forward", b, mid)
            else:
                await self._switch(mig)
                await self._hook("phase:switched", b)
            phase = "switched"

        if phase == "switched":
            new_epoch = await self._activate(dst, b)
            t0 = self._fence_t0.pop(mid, None)
            fence_ms = (time.monotonic() - t0) * 1000 if t0 is not None else None
            if fence_ms is not None:
                self.fence_ms_log.append(fence_ms)
            await self._hook("switched:target_active", b)
            out = MoveOutcome(b, mid, src_id, dst_id, "switched", new_epoch, fence_ms,
                              self._rows.pop(mid, 0))
            if self.on_moved is not None and mid not in self._announced:
                self._announced.add(mid)
                try:
                    await self.on_moved(out)
                except Exception:  # observational only
                    log.exception("on_moved callback failed")
            if not await self._wait_drain(src, b, drain_wait):
                return out
            await self._cleanup(src, dst, b, dst_id)
            await self._hook("switched:source_cleaned", b)
            await self._set_phase(mid, "cleaned")
            await self._hook("phase:cleaned", b)
            out.status = "cleaned"
            return out

        raise MigrationError(f"migration {mid} in unexpected phase {phase}")

    async def _recopy_verify(self, src: asyncpg.Pool, dst: asyncpg.Pool, b: int,
                             mid: uuid.UUID) -> list[str]:
        """FULL re-copy under the fence, then per-table count + pk checksum + row checksum."""
        if self.cfg.fenced_recopy == "diff":
            async with src.acquire() as sc, dst.acquire() as dc:
                res = await cp.diff_pass(sc, dc, b, self.cfg.page_rows)
        else:
            res = await self._pass(src, dst, b, None)
            self._rows[mid] = res.rows
        await self._hook("fenced:recopied", b)
        async with src.acquire() as sc, dst.acquire() as dc:
            s_dig, d_dig = await asyncio.gather(cp.bucket_digest(sc, b), cp.bucket_digest(dc, b))
        bad = cp.digest_mismatches(s_dig, d_dig)
        if self.hook is not None:
            try:
                await self._hook("fenced:verify", b)
            except _Abort as a:
                bad = [a.reason]
        return bad

    async def abort_live(self, bucket: int) -> bool:
        """Roll back a live pre-switch migration (used by tick after repeated failures)."""
        async with self.bucket_lock(bucket):
            mig = await self.live_migration(bucket)
            if mig is None or mig["phase"] == "switched":
                return False
            src = await self._shard(mig["source_shard"])
            dst = await self._shard(mig["target_shard"])
            return await self._abort(mig, src, dst) == "aborted"

    async def resume(self, mig: asyncpg.Record, drain_wait_s: float) -> MoveOutcome | None:
        """Drive an existing migration (used by tick) under the bucket lock."""
        async with self.bucket_lock(mig["bucket"]):
            cur = await self.live_migration(mig["bucket"])
            if cur is None:
                return None
            try:
                return await self._drive(cur, drain_wait_s)
            except _Abort as a:
                log.warning("bucket %s aborted: %s", cur["bucket"], a.reason)
                return None

    # ----------------------------------------------------------------------------- steps
    async def _pass(self, src: asyncpg.Pool, dst: asyncpg.Pool, b: int, since: int | None):
        async with src.acquire() as sc, dst.acquire() as dc:
            return await cp.copy_pass(sc, dc, b, since, self.cfg.page_rows)

    async def _step_plan(self, src: asyncpg.Pool, dst: asyncpg.Pool, b: int) -> None:
        srow = await src.fetchrow("SELECT state, epoch FROM owned_buckets WHERE bucket = $1", b)
        if srow is None:
            raise MigrationError(f"bucket {b}: source does not own it")
        drow = await dst.fetchrow("SELECT state FROM owned_buckets WHERE bucket = $1", b)
        if drow is not None and drow["state"] == "active":
            raise MigrationError(f"bucket {b}: already ACTIVE on target while map points to source")
        epoch = await self.identity.fetchval("SELECT epoch FROM bucket_shard_map WHERE bucket=$1", b)
        async with dst.acquire() as dc:
            # Wipe leftovers of an earlier aborted/crashed attempt; the target does not own b.
            await cp.delete_bucket_rows(dc, b, owned_row=True)
            await dc.execute(
                "INSERT INTO owned_buckets (bucket, state, epoch) VALUES ($1,'incoming',$2)", b, epoch)

    async def _ensure_incoming(self, dst: asyncpg.Pool, b: int) -> None:
        epoch = await self.identity.fetchval("SELECT epoch FROM bucket_shard_map WHERE bucket=$1", b)
        await dst.execute("INSERT INTO owned_buckets (bucket, state, epoch) VALUES ($1,'incoming',$2) "
                          "ON CONFLICT (bucket) DO NOTHING", b, epoch)
        st = await dst.fetchval("SELECT state FROM owned_buckets WHERE bucket = $1", b)
        if st == "active":
            raise MigrationError(f"bucket {b}: target ACTIVE before switch")

    async def _fence(self, src: asyncpg.Pool, b: int, mid: uuid.UUID) -> None:
        """UPDATE takes the row lock → waits for every in-flight writer holding FOR SHARE."""
        last: Exception | None = None
        for _ in range(self.cfg.fence_attempts):
            try:
                async with src.acquire() as c, c.transaction():
                    await c.execute(f"SET LOCAL lock_timeout = '{int(self.cfg.fence_lock_timeout_ms)}ms'")
                    r = await c.fetchrow(
                        "UPDATE owned_buckets SET state = 'fenced', updated_at = now() "
                        "WHERE bucket = $1 AND state IN ('active','fenced') RETURNING epoch", b)
                    if r is None:
                        raise MigrationError(f"bucket {b}: source has no active/fenced row to fence")
                self._fence_t0[mid] = time.monotonic()
                return
            except asyncpg.LockNotAvailableError as e:
                last = e
                await asyncio.sleep(0.1)
        raise _Abort(f"could not fence within lock_timeout: {last}")

    async def _switch(self, mig: asyncpg.Record) -> int:
        b, mid = mig["bucket"], mig["migration_id"]
        async with self.identity.acquire() as c, c.transaction():
            ph = await c.fetchval(
                "SELECT phase FROM bucket_migrations WHERE migration_id = $1 FOR UPDATE", mid)
            if ph != "fenced":
                raise MigrationError(f"switch of {mid}: phase is {ph}, expected fenced")
            epoch = await c.fetchval(
                "UPDATE bucket_shard_map SET shard_id = $2, epoch = epoch + 1, updated_at = now() "
                "WHERE bucket = $1 AND shard_id = $3 RETURNING epoch",
                b, mig["target_shard"], mig["source_shard"])
            if epoch is None:
                raise MigrationError(f"bucket {b}: map does not point to source {mig['source_shard']}")
            await c.execute("UPDATE routing_version SET version = version + 1 WHERE id = 1")
            await c.execute("UPDATE bucket_migrations SET phase = 'switched', updated_at = now() "
                            "WHERE migration_id = $1", mid)
            return epoch

    async def _activate(self, dst: asyncpg.Pool, b: int) -> int:
        epoch = await self.identity.fetchval("SELECT epoch FROM bucket_shard_map WHERE bucket=$1", b)
        r = await dst.fetchrow(
            "UPDATE owned_buckets SET state = 'active', epoch = $2, updated_at = now() "
            "WHERE bucket = $1 RETURNING state", b, epoch)
        if r is None:
            raise MigrationError(f"bucket {b}: target has no owned_buckets row to activate")
        return epoch

    async def _wait_drain(self, src: asyncpg.Pool, b: int, wait_s: float) -> bool:
        deadline = time.monotonic() + wait_s
        while True:
            n = await src.fetchval(
                "SELECT count(*) FROM outbox WHERE bucket = $1 AND published_at IS NULL", b)
            if n == 0:
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.1)

    async def _cleanup(self, src: asyncpg.Pool, dst: asyncpg.Pool, b: int, dst_id: str) -> None:
        mapped = await self.identity.fetchval("SELECT shard_id FROM bucket_shard_map WHERE bucket=$1", b)
        tstate = await dst.fetchval("SELECT state FROM owned_buckets WHERE bucket = $1", b)
        if mapped != dst_id or tstate != "active":
            raise MigrationError(f"bucket {b}: refusing cleanup (map={mapped}, target state={tstate})")
        async with src.acquire() as c:
            st = await c.fetchval("SELECT state FROM owned_buckets WHERE bucket = $1", b)
            if st == "active":
                raise MigrationError(f"bucket {b}: source still ACTIVE after switch; refusing cleanup")
            await cp.delete_bucket_rows(c, b, owned_row=True)

    async def _abort(self, mig: asyncpg.Record, src: asyncpg.Pool, dst: asyncpg.Pool) -> str:
        """Roll a pre-switch migration back. Returns 'aborted' (rolled back now, or already by
        someone else), 'switched' (switched meanwhile → the caller rolls forward), or 'noop'
        (already aborted and another migration of the bucket is live → leave the shards alone).

        Safe after advisory-lock loss (FINDING-252): the migration row is locked FOR UPDATE (and the
        map row with it) in ONE identity transaction that stays open across unfence → wipe →
        `aborted`, so a concurrent `_switch` (which locks the same row and requires `fenced`) either
        committed before we read the phase — we see `switched` and touch nothing — or waits and
        then sees `aborted`. Order inside the tx is unchanged: unfence first, so a crash mid-abort
        never leaves the bucket fenced with no live migration (the identity tx rolls back → the
        migration is still live and is resumed / aborted again)."""
        b, mid = mig["bucket"], mig["migration_id"]
        async with self.identity.acquire() as ic, ic.transaction():
            ph = await ic.fetchval(
                "SELECT phase FROM bucket_migrations WHERE migration_id = $1 FOR UPDATE", mid)
            mapped = await ic.fetchval(
                "SELECT shard_id FROM bucket_shard_map WHERE bucket = $1 FOR UPDATE", b)
            if ph in ("switched", "cleaned"):
                return "switched"
            if mapped != mig["source_shard"]:
                raise MigrationError(f"abort of {mid}: map points to {mapped}, not source "
                                     f"{mig['source_shard']} (phase {ph}); refusing to unfence")
            if ph == "aborted":
                other = await ic.fetchval(
                    "SELECT count(*) FROM bucket_migrations WHERE bucket = $1 AND migration_id <> $2 "
                    "AND phase <> ALL($3::text[])", b, mid, ["cleaned", "aborted"])
                if other:
                    self._fence_t0.pop(mid, None)
                    return "noop"
            elif ph not in PRE_SWITCH:
                raise MigrationError(f"abort of {mid}: unexpected phase {ph}")
            await src.execute("UPDATE owned_buckets SET state = 'active', updated_at = now() "
                              "WHERE bucket = $1 AND state = 'fenced'", b)
            self._fence_t0.pop(mid, None)
            await self._hook("abort:source_unfenced", b)
            async with dst.acquire() as dc:
                st = await dc.fetchval("SELECT state FROM owned_buckets WHERE bucket = $1", b)
                if st == "active":
                    raise MigrationError(f"bucket {b}: target ACTIVE during abort; refusing to wipe")
                await cp.delete_bucket_rows(dc, b, owned_row=True)
            await self._hook("abort:target_wiped", b)
            await ic.execute(
                "UPDATE bucket_migrations SET phase = 'aborted', updated_at = now() "
                "WHERE migration_id = $1 AND phase = ANY($2::text[])", mid, list(PRE_SWITCH))
        return "aborted"
