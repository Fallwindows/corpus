"""Shared test harness for tests/invariants, tests/property and tests/race.

Always import as `tests.invariants.harness` (never relatively) so there is one module object.

* `make_env()`  — temp_cluster + the REAL services (ShardRouter, PgTaskEngine, PgReviewService,
                  PgAdminService, RedisStatusCache, PgLadder) wired with the cluster's isolated
                  redis_prefix / events_topic.
* `AckLog`      — the canonical `acks.jsonl` writer (one JSON object per 2xx mutating response).
* seeding helpers (projects, workers, assets + queued label tasks, written straight to the owning
  shard as a stand-in for ingest).
* `expire_leases()` — "time travel": moves lease_expires_at into the past (the only product-table
  write the tests do outside the services; it simulates the clock, not a state transition).
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Iterable
from uuid import UUID

import asyncpg
import orjson
import redis.asyncio as aioredis

from corpus.common.config import Settings
from corpus.common.db import Pools
from corpus.common.ids import N_BUCKETS, parse_task_ref
from corpus.common.projects import create_project
from corpus.common.testing import TempCluster, temp_cluster
from corpus.contracts.interfaces import CreateWorker, ProjectConfig, WorkerStatus

# Test databases go to the RAM-backed Postgres `cpx-testpg` (decisions.md #19: SSD protection).
# CORPUS_TEST_SPREAD=1 spreads shards over the compose shard servers (SSD-backed: keep runs short).
RAM_SERVER = "postgresql://corpus:corpus@127.0.0.1:16531/postgres"
DEFAULT_SHARD_SERVERS = ",".join(
    f"postgresql://corpus:corpus@127.0.0.1:{p}/postgres" for p in (16540, 16541, 16542, 16543))


def use_shard_servers() -> None:
    os.environ.setdefault("CORPUS_TEST_PG", RAM_SERVER)
    if os.environ.get("CORPUS_TEST_SPREAD", "0") == "1":
        os.environ.setdefault("CORPUS_TEST_PG_SHARDS", DEFAULT_SHARD_SERVERS)


# --------------------------------------------------------------------------- env


@dataclass
class Env:
    cluster: TempCluster
    cfg: Settings
    pools: Pools
    redis: Any
    router: Any
    cache: Any
    engine: Any
    reviews: Any
    admin: Any
    ladder: Any
    run_dir: Path | None = None
    acks: "AckLog | None" = None
    decisions: Any = None            # PgDecisionService (decision cards), built by make_env

    @property
    def identity_dsn(self) -> str:
        return self.cluster.identity_dsn


async def build_services(cluster: TempCluster, *, pool_max: int = 10, start_router: bool = True,
                         saga_delay_s: float = 0.0, redis: Any = None):
    """Build the real service stack against an existing cluster (also used by child processes)."""
    from corpus.core.review import PgAdminService, PgReviewService
    from corpus.core.routing import ShardRouter
    from corpus.core.tasks import PgTaskEngine
    from corpus.identity import PgLadder, RedisStatusCache

    cfg = cluster.settings(pool_max=pool_max, pool_min=1)
    pools = await Pools(cluster.identity_dsn, cfg).start()
    # Bounded pool: the Redis server is shared with other agents; an unbounded pool opens one
    # connection per concurrent coroutine (hit "Too many connections" at 1,000 claimers).
    r = redis or aioredis.Redis(connection_pool=aioredis.BlockingConnectionPool.from_url(
        cfg.redis_url, max_connections=32, timeout=10))
    router = ShardRouter(pools, r, cfg)
    if start_router:
        await router.start()
    else:
        await router.refresh(force=True)
    cache = RedisStatusCache(pools.identity, r, cfg)
    engine = PgTaskEngine(pools, router, cache, cfg)
    reviews = PgReviewService(pools, router, cache, cfg)
    admin = PgAdminService(pools, router, None, cfg)
    ladder = PgLadder(pools, router, r, cfg, saga_delay_s=saga_delay_s)
    return cfg, pools, r, router, cache, engine, reviews, admin, ladder


async def close_services(pools: Pools, redis: Any, router: Any, cfg: Settings | None = None,
                         purge_prefix: bool = False) -> None:
    try:
        await router.close()
    finally:
        if purge_prefix and cfg is not None:
            try:
                keys = [k async for k in redis.scan_iter(match=f"{cfg.redis_prefix}*", count=1000)]
                for i in range(0, len(keys), 500):
                    await redis.delete(*keys[i:i + 500])
            except Exception:
                pass
        try:
            await redis.aclose()
        except Exception:
            pass
        await pools.close()


@asynccontextmanager
async def make_env(n_shards: int = 4, *, pool_max: int = 10, run_dir: Path | str | None = None,
                   saga_delay_s: float = 0.0, keep: bool = False) -> AsyncIterator[Env]:
    use_shard_servers()
    async with temp_cluster(n_shards=n_shards, keep=keep) as c:
        cfg, pools, r, router, cache, engine, reviews, admin, ladder = await build_services(
            c, pool_max=pool_max, saga_delay_s=saga_delay_s)
        rd = Path(run_dir) if run_dir else None
        if rd:
            rd.mkdir(parents=True, exist_ok=True)
        from corpus.core.review import PgDecisionService
        env = Env(c, cfg, pools, r, router, cache, engine, reviews, admin, ladder, rd,
                  AckLog(rd / "acks.jsonl") if rd else None,
                  decisions=PgDecisionService(pools, router, r, cfg))
        try:
            yield env
        finally:
            await close_services(pools, r, router, cfg, purge_prefix=True)


# --------------------------------------------------------------------------- acks


def body_hash(body: Any) -> str:
    if hasattr(body, "model_dump"):
        body = body.model_dump(mode="json")
    return hashlib.sha256(orjson.dumps(body, option=orjson.OPT_SORT_KEYS, default=str)).hexdigest()


class AckLog:
    """acks.jsonl writer. Each line: {op, task_ref, worker, key, status, replay, body_hash,
    label_id?, review_id?, dispute_ref?, lease_token?, ts}. Written AFTER the response is received.
    Thread/process safe enough for tests: one O_APPEND write per line."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def write(self, **rec: Any) -> None:
        rec.setdefault("ts", time.time())
        rec.setdefault("status", 200)
        line = orjson.dumps(rec, default=str) + b"\n"
        with self._lock:
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            try:
                os.write(fd, line)
            finally:
                os.close(fd)

    def claim(self, worker: UUID, lease) -> None:
        self.write(op="claim", task_ref=lease.task_ref, worker=str(worker),
                   lease_token=lease.lease_token, body_hash=body_hash(lease))

    def submit(self, worker: UUID, ref: str, key: str, res, replayed: bool, token: int) -> None:
        self.write(op="submit", task_ref=ref, worker=str(worker), key=key,
                   label_id=str(res.label_id), next_state=str(res.next_state), replay=replayed,
                   lease_token=token, body_hash=body_hash(res))

    def review(self, worker: UUID, ref: str, key: str, res, replayed: bool) -> None:
        self.write(op="review", task_ref=ref, worker=str(worker), key=key,
                   review_id=str(res.review_id), dispute_ref=None, replay=replayed,
                   reviewed_task_ref=res.reviewed_task_ref, body_hash=body_hash(res))

    def resolve(self, admin: UUID, dref: str, key: str, res, replayed: bool) -> None:
        self.write(op="resolve", task_ref=res.task_ref, worker=str(admin), key=key,
                   dispute_ref=dref, task_state=str(res.task_state), replay=replayed,
                   body_hash=body_hash(res))


# --------------------------------------------------------------------------- seeding


async def new_project(pools: Pools, **kw: Any) -> ProjectConfig:
    base = dict(project_id=uuid.uuid4(), name="prop", schema_id="freeform", schema_version=1,
                double_label_rate=0.0, spot_check_rate=0.0, trial_size=100,
                comparer="freeform_exact", comparer_params={}, lease_seconds=600)
    base.update(kw)
    p = ProjectConfig(**base)
    await create_project(pools.identity, p)
    return p


async def new_workers(pools: Pools, n: int, status: WorkerStatus = WorkerStatus.STANDARD) -> list[UUID]:
    ids = [uuid.uuid4() for _ in range(n)]
    await pools.identity.executemany(
        "INSERT INTO workers (worker_id, display_name, country, status, flagged) "
        "VALUES ($1,$2,'US',$3,$4)",
        [(w, f"w-{w.hex[:6]}", status.value, status == WorkerStatus.FLAGGED) for w in ids])
    return ids


async def new_worker(ladder, status: WorkerStatus = WorkerStatus.STANDARD) -> UUID:
    w = uuid.uuid4()
    await ladder.create_worker(CreateWorker(worker_id=w, display_name=f"w-{w.hex[:6]}", status=status))
    return w


def sha_in_bucket(bucket: int) -> str:
    return f"{bucket:03x}" + os.urandom(32).hex()[:61]


async def seed_tasks(pools: Pools, router, project: ProjectConfig, buckets: Iterable[int], *,
                     gold_answer: dict | None = None, with_task: bool = True,
                     priority: int = 0) -> list[tuple[UUID, int, UUID | None]]:
    """One asset (+ one queued `label` task) per bucket in `buckets`, inserted on the owning shard
    through router.with_bucket (stand-in for ingest). Returns [(asset_id, bucket, task_id)]."""
    out = []
    by_bucket: dict[int, list] = {}
    for b in buckets:
        aid, tid = uuid.uuid4(), (uuid.uuid4() if with_task else None)
        by_bucket.setdefault(b, []).append((aid, sha_in_bucket(b), b, tid))
        out.append((aid, b, tid))
    for b, rows in by_bucket.items():
        async def ins(pool, sid, rows=rows):
            async with pool.acquire() as conn, conn.transaction():
                ob = await conn.fetchval(
                    "SELECT state FROM owned_buckets WHERE bucket=$1 FOR SHARE", rows[0][2])
                if ob != "active":
                    from corpus.common.errors import WrongShard
                    raise WrongShard("seed")
                await conn.executemany(
                    "INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, "
                    "bytes, renditions, gold_answer) VALUES ($1,$2,$3,$4,$5,'image',100,$6,$7)",
                    [(aid, sha, bb, project.project_id, f"orig/{sha}", {"thumb": f"thumbs/{sha}.jpg"},
                      gold_answer) for aid, sha, bb, _ in rows])
                await conn.executemany(
                    "INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, priority) "
                    "VALUES ($1,$2,$3,$4,'label','queued',$5)",
                    [(tid, bb, aid, project.project_id, priority) for aid, _, bb, tid in rows if tid])
        await router.with_bucket(b, ins)
    return out


async def owner_pool(env_or_pools, router, bucket: int) -> asyncpg.Pool:
    pools = env_or_pools.pools if hasattr(env_or_pools, "pools") else env_or_pools
    return await pools.shard(await router.shard_for_bucket(bucket))


async def task_row(pools: Pools, router, ref: str) -> asyncpg.Record | None:
    b, tid = parse_task_ref(ref)
    pool = await owner_pool(pools, router, b)
    return await pool.fetchrow("SELECT * FROM tasks WHERE task_id=$1", tid)


async def expire_leases(pools: Pools, task_ids: Iterable[UUID] | None = None, *,
                        seconds_ago: float = 5.0) -> int:
    """Simulated clock: make leases expired. The task's `lease_expires_at` moves, and so does the
    current lease's row in `leases` (history is append-only: maintenance mode, as the rebalancer
    does), because late submit (decisions.md #72) judges a swept task by its lease row."""
    n = 0
    tids = list(task_ids) if task_ids is not None else None
    for sid in pools.shard_ids():
        pool = await pools.shard(sid)
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute("SET LOCAL corpus.maintenance = 'on'")
            if tids is None:
                rows = await conn.fetch(
                    "UPDATE tasks SET lease_expires_at = now() - make_interval(secs => $1) "
                    "WHERE state='leased' RETURNING task_id, lease_version", seconds_ago)
            else:
                rows = await conn.fetch(
                    "UPDATE tasks SET lease_expires_at = now() - make_interval(secs => $2) "
                    "WHERE state='leased' AND task_id = ANY($1::uuid[]) RETURNING task_id, lease_version",
                    tids, seconds_ago)
            for r in rows:
                await conn.execute(
                    "UPDATE leases SET expires_at = now() - make_interval(secs => $3) "
                    "WHERE task_id=$1 AND lease_version=$2", r["task_id"], r["lease_version"], seconds_ago)
            n += len(rows)
    return n


async def sweep_all(env: Env) -> int:
    n = 0
    for sid in env.pools.shard_ids():
        while True:
            k = await env.engine.sweep_expired(sid)
            n += k
            if k < 1000:
                break
    return n


class MemoryPublisher:
    """EventPublisher that records envelopes (in order) — stands in for Kafka where the test only
    needs at-least-once delivery semantics."""

    def __init__(self) -> None:
        self.events: list = []

    async def publish(self, event) -> None:
        self.events.append(event)

    async def publish_many(self, events) -> None:
        self.events.extend(events)


async def relay_all(env: Env, publisher) -> int:
    from corpus.events.relay import OutboxRelay
    relay = OutboxRelay(env.pools, publisher, env.cfg)
    n = 0
    for sid in env.pools.shard_ids():
        while True:
            k = await relay.relay_once(sid)
            n += k
            if k == 0:
                break
    return n


def write_metrics(run_dir: Path, events: Iterable) -> Path:
    """Write a metrics-consumer-shaped JSON (counts/deliveries/duplicates/event_ids)."""
    ids: dict[str, str] = {}
    deliveries = 0
    for e in events:
        deliveries += 1
        ids.setdefault(str(e.event_id), e.event_type)
    counts: dict[str, int] = {}
    for t in ids.values():
        counts[t] = counts.get(t, 0) + 1
    p = Path(run_dir) / "metrics.json"
    p.write_text(json.dumps({"counts": counts, "deliveries": deliveries,
                             "duplicates": deliveries - len(ids), "event_ids": sorted(ids),
                             "updated_at": time.time()}))
    return p


def buckets_of_shard(shard_index: int, n_shards: int = 4, k: int = 1, start: int = 0) -> list[int]:
    """k buckets owned by shard-<i> under round-robin assignment."""
    out, b = [], start
    while len(out) < k:
        if b % n_shards == shard_index:
            out.append(b)
        b += 1
        if b >= N_BUCKETS:
            raise ValueError("ran out of buckets")
    return out


# --------------------------------------------------------------------------- scenario


async def deliver(env: Env, events, *, dup: float = 0.0, shuffle: bool = False, rng=None) -> int:
    """Feed envelopes to the ladder (optionally duplicated / reordered). Returns deliveries."""
    import random as _r
    rng = rng or _r.Random(0)
    evs = list(events)
    if dup:
        evs += [e for e in evs if rng.random() < dup]
    if shuffle:
        rng.shuffle(evs)
    for e in evs:
        await env.ladder.handle_event(e)
    return len(evs)


class Pump:
    """Relay every shard's outbox into memory and deliver NEW events to the ladder; run sagas."""

    def __init__(self, env: Env):
        self.env = env
        self.pub = MemoryPublisher()
        self.delivered = 0

    async def __call__(self, *, dup: float = 0.0, shuffle: bool = False, rng=None,
                       sagas: bool = True) -> int:
        await relay_all(self.env, self.pub)
        new = self.pub.events[self.delivered:]
        self.delivered = len(self.pub.events)
        n = await deliver(self.env, new, dup=dup, shuffle=shuffle, rng=rng)
        if sagas:
            for _ in range(20):
                if not await self.env.ladder.run_sagas_once():
                    break
        return n


async def run_scenario(env: Env, *, n_tasks: int = 40, n_labelers: int = 4, n_reviewers: int = 2,
                       double_label_rate: float = 0.5, spot_check_rate: float = 0.5,
                       reject_rate: float = 0.3, admin_reject_rate: float = 0.5, seed: int = 0,
                       buckets: list[int] | None = None, pump: "Pump | None" = None):
    """A small end-to-end run through the real services, logging every 2xx to env.acks.
    Labelers drain the label pool, reviewers drain the review pool, an admin resolves open
    disputes, the outbox is relayed and events are delivered to the ladder (+ sagas) between
    rounds. Returns (project, labelers, reviewers, admin, pump)."""
    import random as _r

    from corpus.common.errors import CorpusError
    from corpus.contracts.interfaces import (ClaimRequest, Decision, ResolveRequest,
                                             ReviewRequest, Role, SubmitRequest)
    rng = _r.Random(seed)
    project = await new_project(env.pools, double_label_rate=double_label_rate,
                                spot_check_rate=spot_check_rate)
    labelers = [await new_worker(env.ladder) for _ in range(n_labelers)]
    reviewers = [await new_worker(env.ladder, WorkerStatus.REVIEWER) for _ in range(n_reviewers)]
    admin = uuid.uuid4()
    bks = buckets or [rng.randrange(N_BUCKETS) for _ in range(n_tasks)]
    await seed_tasks(env.pools, env.router, project, bks)
    acks = env.acks
    pump = pump or Pump(env)

    async def label_round() -> int:
        done = 0
        for w in labelers:
            try:
                lease = await env.engine.claim(w, ClaimRequest(project_id=project.project_id))
            except CorpusError:
                continue          # e.g. cut_off by the ladder meanwhile
            if lease is None:
                continue
            if acks:
                acks.claim(w, lease)
            key = str(uuid.uuid4())
            text = "cow" if rng.random() < 0.7 else rng.choice(["calf", "bull", "steer"])
            req = SubmitRequest(lease_token=lease.lease_token, schema_id="freeform",
                                schema_version=1, payload={"text": text})
            try:
                res, rep = await env.engine.submit(w, lease.task_ref, key, req)
            except CorpusError:
                await env.engine.release(w, lease.task_ref, str(uuid.uuid4()), lease.lease_token)
                continue
            if acks:
                acks.submit(w, lease.task_ref, key, res, rep, lease.lease_token)
            done += 1
        return done

    async def review_round() -> int:
        done = 0
        for r in reviewers:
            lease = await env.engine.claim(r, ClaimRequest(project_id=project.project_id,
                                                           role=Role.REVIEWER))
            if lease is None:
                continue
            if acks:
                acks.claim(r, lease)
            key = str(uuid.uuid4())
            dec = Decision.REJECT if rng.random() < reject_rate else Decision.APPROVE
            res, rep = await env.reviews.decide(r, lease.task_ref, key,
                                                ReviewRequest(lease_token=lease.lease_token,
                                                              decision=dec))
            if acks:
                acks.review(r, lease.task_ref, key, res, rep)
            done += 1
        return done

    async def admin_round() -> int:
        done = 0
        for d in await env.admin.list_open_disputes(limit=1000):
            key = str(uuid.uuid4())
            res_ = Decision.REJECT if rng.random() < admin_reject_rate else Decision.APPROVE
            res, rep = await env.admin.resolve(admin, d.dispute_ref, key,
                                               ResolveRequest(resolution=res_))
            if acks:
                acks.resolve(admin, d.dispute_ref, key, res, rep)
            done += 1
        return done

    for _ in range(500):
        n = await label_round() + await review_round()
        await pump()
        if n == 0:
            n = await admin_round()
            await pump()
        if n == 0:
            break
    return project, labelers, reviewers, admin, pump
