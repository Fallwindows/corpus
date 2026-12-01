"""PgRebalancer: load policy + bucket moves (behavior.md §8). Implements `Rebalancer`."""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from corpus.common.config import Settings, settings as default_settings
from corpus.common.db import Pools
from corpus.contracts.interfaces import EventEnvelope, Provisioner
from corpus.rebalancer import policy
from corpus.rebalancer.config import RebalancerConfig
from corpus.rebalancer.saga import (LIVE, AbortMigration, MigrationBusy, MigrationError, MoveOutcome,
                                    Mover, Hook)

log = logging.getLogger("corpus.rebalancer")
_NS = uuid.UUID("6f0c1a52-7d0e-4c55-9a39-2b0f5e0c7a11")

Publisher = Callable[[EventEnvelope], Awaitable[None]]


async def _noop_publisher(_: EventEnvelope) -> None:
    return None


class PgRebalancer:
    """`PgRebalancer(pools, provisioner, redis, settings=None)` per wiring.md. Keyword-only extras
    (after `settings`): `config` (RebalancerConfig, default from env), `publisher` (async callable
    or EventPublisher receiving BucketMoved / ShardProvisioned envelopes; default no-op), `hook`
    (test crash injection), `clock` (monotonic seconds)."""

    def __init__(self, pools: Pools, provisioner: Provisioner | None, redis: Any,
                 settings: Settings | None = None, *, config: RebalancerConfig | None = None,
                 publisher: Publisher | Any | None = None, hook: Hook | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self.pools = pools
        self.provisioner = provisioner
        self.redis = redis
        self.settings = settings or default_settings()
        self.cfg = config or RebalancerConfig.from_env()
        if publisher is not None and hasattr(publisher, "publish"):
            publisher = publisher.publish
        self.publisher: Publisher = publisher or _noop_publisher
        self.clock = clock
        self.mover = Mover(pools, self.cfg, on_moved=self._on_moved, hook=hook)
        self.tracker = policy.SustainTracker(self.cfg)
        self._prev: dict[str, policy.ShardSample] = {}
        self._last_seq: dict[str, int] = {}
        self.write_counts: dict[str, dict[int, float]] = {}
        self.pressures: dict[str, float] = {}
        self.components: dict[str, dict[str, float]] = {}
        self.throttle = policy.MoveThrottle(self.cfg)
        self._had_live = False
        self._cooldown_until = 0.0
        self.moves: list[MoveOutcome] = []
        self._drive_failures: dict[uuid.UUID, int] = {}

    @property
    def fence_ms(self) -> list[float]:
        return self.mover.fence_ms_log

    # ------------------------------------------------------------------------- Rebalancer API
    async def move_bucket(self, bucket: int, target_shard: str) -> None:
        await self.move_bucket_outcome(bucket, target_shard)

    async def move_bucket_outcome(self, bucket: int, target_shard: str,
                                  drain_wait_s: float | None = None) -> MoveOutcome:
        if target_shard not in self.pools.shard_ids():
            await self.pools.reload_shards()
        if target_shard not in self.pools.shard_ids():
            raise MigrationError(f"unknown or inactive target shard {target_shard}")
        return await self.mover.move_bucket(bucket, target_shard, drain_wait_s=drain_wait_s)

    async def tick(self) -> None:
        await self.pools.reload_shards()
        live = await self._progress_migrations()          # resume first (crash recovery)
        await self._sample_and_publish()
        now = self.clock()
        if self._had_live and live == 0:
            self._cooldown_until = now + self.cfg.split_cooldown_s
            self.tracker.reset()
        self._had_live = live > 0
        if live == 0 and now >= self._cooldown_until:
            await self._maybe_split(now)

    async def run_forever(self, stop: asyncio.Event | None = None) -> None:
        stop = stop or asyncio.Event()
        while not stop.is_set():
            t0 = time.monotonic()
            try:
                await self.tick()
            except Exception:
                log.exception("rebalancer tick failed")
            try:
                await asyncio.wait_for(stop.wait(), max(0.0, self.cfg.interval_s - (time.monotonic() - t0)))
            except asyncio.TimeoutError:
                pass

    # ------------------------------------------------------------------------- migrations
    async def _live_migrations(self) -> list:
        return await self.pools.identity.fetch(
            "SELECT * FROM bucket_migrations WHERE phase = ANY($1::text[]) "
            "ORDER BY (phase = 'planned'), started_at, bucket", list(LIVE))

    async def _progress_migrations(self) -> int:
        migs = await self._live_migrations()
        if not migs:
            self.throttle.idle()
            return 0
        now = self.clock()
        in_flight = [m for m in migs if m["phase"] != "planned"]
        planned = [m for m in migs if m["phase"] == "planned"]
        shards = {m["source_shard"] for m in migs} | {m["target_shard"] for m in migs}
        p95s = {s: (self._prev[s].p95_ms if s in self._prev else None) for s in shards}
        allow = self.throttle.planned_allowance(shards, p95s, now)
        if self.throttle.throttled:
            # Minimum progress (FINDING-301): planned slots come on top of in-flight moves, so
            # drain-stuck in-flight migrations can't crowd them out.
            n_planned = allow
            log.info("throttled: API p95 %s > %.1fx baseline %s and > %.0f ms; %s",
                     {s: p95s[s] for s in sorted(shards)}, self.cfg.throttle_factor,
                     {s: self.throttle.baseline(s, now) for s in sorted(shards)},
                     self.cfg.throttle_min_p95_ms,
                     f"minimum-progress batch of {allow}" if allow else "finishing in-flight moves only")
        else:
            n_planned = max(0, allow - len(in_flight))
        planned = planned[:n_planned]
        if planned:
            self.throttle.started(now)
        batch = in_flight + planned
        sem = asyncio.Semaphore(self.cfg.move_concurrency)

        async def one(m):
            async with sem:
                try:
                    out = await self.mover.resume(m, self.cfg.tick_drain_wait_s)
                    if out is not None and out.status == "cleaned":
                        self.moves.append(out)
                    self._drive_failures.pop(m["migration_id"], None)
                except MigrationBusy:
                    pass
                except Exception as e:   # one bad bucket must not stall the tick / the split
                    n = self._drive_failures.get(m["migration_id"], 0) + 1
                    self._drive_failures[m["migration_id"]] = n
                    log.error("migration of bucket %s failed (%d/%d): %r", m["bucket"], n,
                              self.cfg.max_drive_failures, e)
                    if n >= self.cfg.max_drive_failures:
                        try:
                            if await self.mover.abort_live(m["bucket"]):
                                log.error("bucket %s: migration aborted after %d failed drives", m["bucket"], n)
                        except Exception as e2:
                            log.error("bucket %s: abort failed: %r", m["bucket"], e2)
                if self.cfg.move_pause_s:
                    await asyncio.sleep(self.cfg.move_pause_s)

        await asyncio.gather(*(one(m) for m in batch))
        return await self.pools.identity.fetchval(
            "SELECT count(*) FROM bucket_migrations WHERE phase = ANY($1::text[])", list(LIVE))

    # ------------------------------------------------------------------------- load sampling
    async def _read_apistats(self, sids: list[str]) -> dict[str, tuple[float | None, float | None]]:
        """(p95_ms, inflight) per shard, aggregated over the per-process hashes
        `{prefix}apistats:{shard}:{proc}` (one SCAN per tick). Shards without per-process keys fall
        back to the legacy single hash `{prefix}apistats:{shard}` (older routers; the min-count filter
        applies when it carries `count_10s`, so a sweeper's sample is ignored there too)."""
        out: dict[str, tuple[float | None, float | None]] = {}
        if self.redis is None or not sids:
            return out
        pre = f"{self.settings.redis_prefix}apistats:"
        per: dict[str, list] = {}
        try:
            found: list[tuple[str, Any]] = []
            async for k in self.redis.scan_iter(match=pre + "*", count=1000):
                rest = (k.decode() if isinstance(k, bytes) else k)[len(pre):]
                for sid in sids:
                    if rest.startswith(sid + ":"):      # ':' separates shard-1 from shard-10
                        found.append((sid, k))
                        break
            if found:
                pipe = self.redis.pipeline(transaction=False)
                for _, k in found:
                    pipe.hgetall(k)
                for (sid, _), h in zip(found, await pipe.execute()):
                    if h:
                        per.setdefault(sid, []).append(h)
        except Exception as e:
            log.debug("per-process apistats unavailable: %s", e)
        for sid in sids:
            if sid in per:
                out[sid] = policy.aggregate_apistats(per[sid], self.cfg)
                continue
            try:
                h = await self.redis.hgetall(f"{pre}{sid}") or {}
                if policy._num(h, "count_10s") is not None:     # same min-count filter
                    out[sid] = policy.aggregate_apistats([h], self.cfg)
                else:
                    out[sid] = (policy._num(h, "p95_ms"), policy._num(h, "inflight"))
            except Exception as e:
                log.debug("apistats unavailable for %s: %s", sid, e)
        return out

    async def _sample(self, sid: str, api: tuple[float | None, float | None] = (None, None)
                      ) -> policy.ShardSample | None:
        try:
            pool = await self.pools.shard(sid)
            r = await pool.fetchrow(
                "SELECT d.xact_commit + d.xact_rollback AS xacts, pg_database_size(current_database()) AS bytes, "
                "(SELECT count(*) FROM pg_stat_activity a WHERE a.datname = current_database() "
                "  AND a.state = 'active' AND a.pid <> pg_backend_pid()) AS active "
                "FROM pg_stat_database d WHERE d.datname = current_database()")
            await self._count_writes(sid, pool)
        except Exception as e:  # unreachable shard: no sample this tick
            log.warning("cannot sample %s: %s", sid, e)
            return None
        p95, inflight = api
        return policy.ShardSample(sid, self.clock(), int(r["xacts"]), int(r["active"]),
                                  int(r["bytes"]), p95, inflight)

    async def _count_writes(self, sid: str, pool) -> None:
        """Recent writes per bucket from outbox `seq` deltas (seq is the PK → index range scan).
        Every write path emits an outbox event, so this tracks write load per bucket."""
        top = await pool.fetchval("SELECT COALESCE(max(seq), 0) FROM outbox")
        last = self._last_seq.get(sid)
        counts = self.write_counts.setdefault(sid, {})
        for b in list(counts):
            counts[b] *= self.cfg.count_decay
            if counts[b] < 0.01:
                del counts[b]
        if last is not None and top > last:
            hi = min(top, last + self.cfg.count_scan_max)
            for r in await pool.fetch(
                    "SELECT bucket, count(*) AS n FROM outbox WHERE seq > $1 AND seq <= $2 GROUP BY bucket",
                    last, hi):
                counts[r["bucket"]] = counts.get(r["bucket"], 0.0) + r["n"]
            top = hi
        self._last_seq[sid] = top

    async def _sample_and_publish(self) -> None:
        sids = list(self.pools.shard_ids())
        api = await self._read_apistats(sids)
        for sid in sids:
            cur = await self._sample(sid, api.get(sid, (None, None)))
            if cur is None:
                continue
            self.throttle.observe(sid, cur.p95_ms, cur.t)
            p, comp = policy.pressure(self._prev.get(sid), cur, self.cfg)
            self._prev[sid] = cur
            self.pressures[sid] = p
            self.components[sid] = comp
            if self.redis is not None:
                try:
                    pre = self.settings.redis_prefix
                    await self.redis.set(f"{pre}shardload:{sid}", f"{p:.4f}", ex=self.cfg.shardload_ttl_s)
                    await self.redis.hset(f"{pre}shardstats:{sid}", mapping={
                        **{k: round(v, 4) for k, v in comp.items()}, "pressure": round(p, 4),
                        "ts": time.time()})
                    await self.redis.expire(f"{pre}shardstats:{sid}", self.cfg.shardload_ttl_s)
                except Exception as e:
                    log.debug("redis publish failed: %s", e)

    # ------------------------------------------------------------------------- split decision
    async def _maybe_split(self, now: float) -> str | None:
        sustained = {s: self.tracker.update(s, p, now) for s, p in self.pressures.items()}
        if not any(sustained.values()):
            return None
        idc = self.pools.identity
        active = self.pools.shard_ids()
        bucket_counts = {r["shard_id"]: r["n"] for r in await idc.fetch(
            "SELECT shard_id, count(*) AS n FROM bucket_shard_map GROUP BY shard_id")}
        # FINDING-303: near-ties in pressure are broken by owned bucket count.
        hot = policy.choose_hot(self.pressures, sustained, bucket_counts)
        if hot is None:
            return None
        # Re-use an active shard that owns nothing (e.g. provisioned before a crash).
        empty = [s for s in active if bucket_counts.get(s, 0) == 0]
        if empty:
            target = sorted(empty)[0]
        else:
            if len(active) >= self.cfg.max_shards or self.provisioner is None:
                return None
            all_ids = [r["shard_id"] for r in await idc.fetch("SELECT shard_id FROM shards")]
            target = policy.next_shard_id(all_ids)
            if int(target.rsplit("-", 1)[1]) >= self.cfg.max_shards:
                return None
            dsn = await self.provisioner.provision(target)
            await idc.execute(
                "INSERT INTO shards (shard_id, dsn, state) VALUES ($1,$2,'active') "
                "ON CONFLICT (shard_id) DO UPDATE SET dsn = EXCLUDED.dsn, state = 'active'", target, dsn)
            await self.pools.reload_shards()
            await self._emit("ShardProvisioned", -1, uuid.uuid5(_NS, f"shard:{target}"),
                             {"shard_id": target, "reason": f"split of {hot} (pressure "
                              f"{self.pressures[hot]:.2f} > {self.cfg.split_high} for "
                              f"{self.cfg.split_sustain_s}s)"})
        owned = [r["bucket"] for r in await idc.fetch(
            "SELECT bucket FROM bucket_shard_map WHERE shard_id = $1", hot)]
        moved = policy.choose_buckets(owned, self.write_counts.get(hot, {}), self.cfg.split_strategy)
        if not moved:
            return None
        # Busiest first: started_at encodes the order in which tick() picks planned moves.
        counts = self.write_counts.get(hot, {})
        moved.sort(key=lambda b: (-counts.get(b, 0.0), b))
        await idc.execute(
            "INSERT INTO bucket_migrations (migration_id, bucket, source_shard, target_shard, phase, started_at) "
            "SELECT gen_random_uuid(), m.bucket, m.shard_id, $2, 'planned', "
            "       now() + u.ord * interval '1 microsecond' "
            "FROM unnest($1::int[]) WITH ORDINALITY AS u(bucket, ord) "
            "JOIN bucket_shard_map m ON m.bucket = u.bucket WHERE m.shard_id = $3 "
            "ON CONFLICT (bucket) WHERE phase NOT IN ('cleaned','aborted') DO NOTHING",
            moved, target, hot)
        self.tracker.reset()
        log.info("split: %s -> %s, %d buckets planned", hot, target, len(moved))
        return target

    # ------------------------------------------------------------------------- events
    async def _on_moved(self, out: MoveOutcome) -> None:
        await self._emit("BucketMoved", out.bucket, out.migration_id or uuid.uuid4(), {
            "bucket": out.bucket, "from_shard": out.source, "to_shard": out.target,
            "epoch": out.epoch, "fence_ms": int(round(out.fence_ms)) if out.fence_ms is not None else -1,
            "rows": out.rows})

    async def _emit(self, event_type: str, bucket: int, aggregate_id: uuid.UUID,
                    payload: dict[str, Any]) -> None:
        env = EventEnvelope(event_id=uuid.uuid5(_NS, f"{event_type}:{aggregate_id}"),
                            event_type=event_type, occurred_at=datetime.now(timezone.utc),
                            shard_id="identity", bucket=bucket, aggregate_id=aggregate_id,
                            payload=payload)
        if self.cfg.events_log_path:
            try:
                with open(self.cfg.events_log_path, "a") as f:
                    f.write(json.dumps({"ts": env.occurred_at.isoformat(), "event_id": str(env.event_id),
                                        "event_type": event_type, **payload}) + "\n")
            except OSError as e:
                log.warning("events log write failed: %s", e)
        try:
            r = self.publisher(env)
            if inspect.isawaitable(r):
                await r
        except Exception:
            log.exception("publishing %s failed", event_type)

    # ------------------------------------------------------------------------- status
    async def status(self) -> dict[str, Any]:
        idc = self.pools.identity
        shards = [dict(r) for r in await idc.fetch(
            "SELECT s.shard_id, s.state, s.dsn, count(m.bucket) AS buckets FROM shards s "
            "LEFT JOIN bucket_shard_map m ON m.shard_id = s.shard_id GROUP BY 1,2,3 ORDER BY 1")]
        for s in shards:
            s["dsn"] = s["dsn"].split("@")[-1]
            s["pressure"] = self.pressures.get(s["shard_id"])
            if s["pressure"] is None and self.redis is not None:
                try:
                    v = await self.redis.get(f"{self.settings.redis_prefix}shardload:{s['shard_id']}")
                    s["pressure"] = float(v) if v is not None else None
                except Exception:
                    pass
        phases = {r["phase"]: r["n"] for r in await idc.fetch(
            "SELECT phase, count(*) AS n FROM bucket_migrations GROUP BY phase")}
        version = await idc.fetchval("SELECT version FROM routing_version WHERE id = 1")
        now = self.clock()
        throttle = {"throttled": self.throttle.throttled,
                    "baseline_p95_ms": {s: self.throttle.baseline(s, now) for s in self.throttle.hist},
                    "api_p95_ms": {s: p.p95_ms for s, p in self._prev.items()}}
        return {"routing_version": version, "shards": shards, "migrations": phases,
                "fence_ms": fence_stats(self.fence_ms), "throttle": throttle}


def fence_stats(xs: list[float]) -> dict[str, float]:
    if not xs:
        return {"n": 0}
    s = sorted(xs)

    def q(p: float) -> float:
        return round(s[min(len(s) - 1, int(p * len(s)))], 2)

    return {"n": len(s), "p50": q(0.50), "p95": q(0.95), "p99": q(0.99), "max": round(s[-1], 2)}
