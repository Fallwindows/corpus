"""Test workload for migration tests: raw-SQL writers that follow the ownership rule
(`assert_bucket_active` first in every write transaction, WrongShard → re-read bucket_shard_map and
retry the same operation), a fake outbox relay, and an exactly-once checker."""
from __future__ import annotations

import asyncio
import random
import secrets
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field

import asyncpg

from corpus.common.db import assert_bucket_active, create_pool
from corpus.common.errors import WrongShard
from corpus.rebalancer.copy import TABLES

PROJECT = uuid.UUID("00000000-0000-4000-8000-00000000c0de")
ADMIN = uuid.UUID("00000000-0000-4000-8000-0000000000ad")
PK = dict(TABLES)


class Cluster:
    """Writer-side view of the cluster (like an API process): own pools, cached map."""

    def __init__(self, identity_dsn: str, shard_dsns: dict[str, str], pool_max: int = 20):
        self.identity_dsn = identity_dsn
        self.shard_dsns = dict(shard_dsns)
        self.pool_max = pool_max
        self.identity: asyncpg.Pool | None = None
        self.pools: dict[str, asyncpg.Pool] = {}
        self._map: dict[int, str] = {}
        self.wrong_shard_retries = 0
        self.blocked_s: list[float] = []   # per op: first WrongShard → success

    async def start(self) -> "Cluster":
        self.identity = await create_pool(self.identity_dsn, min_size=1, max_size=self.pool_max)
        for sid, dsn in self.shard_dsns.items():
            self.pools[sid] = await create_pool(dsn, min_size=1, max_size=self.pool_max)
        await self.refresh()
        return self

    async def add_shard(self, sid: str, dsn: str) -> None:
        self.shard_dsns[sid] = dsn
        self.pools[sid] = await create_pool(dsn, min_size=1, max_size=self.pool_max)

    async def refresh(self) -> None:
        rows = await self.identity.fetch("SELECT bucket, shard_id FROM bucket_shard_map")
        self._map = {r["bucket"]: r["shard_id"] for r in rows}

    async def owner(self, b: int) -> str:
        sid = self._map.get(b)
        if sid is None:
            sid = await self.identity.fetchval("SELECT shard_id FROM bucket_shard_map WHERE bucket=$1", b)
            self._map[b] = sid
        return sid

    async def tx(self, b: int, fn, max_tries: int = 2000):
        """Run fn(conn) in a write transaction on the owner of b; WrongShard → refresh + retry."""
        first_wrong: float | None = None
        for _ in range(max_tries):
            sid = await self.owner(b)
            try:
                async with self.pools[sid].acquire() as c:
                    async with c.transaction():
                        await assert_bucket_active(c, b)
                        res = await fn(c)
                if first_wrong is not None:
                    self.blocked_s.append(time.monotonic() - first_wrong)
                return res
            except WrongShard:
                if first_wrong is None:
                    first_wrong = time.monotonic()
                self.wrong_shard_retries += 1
                self._map.pop(b, None)
                await asyncio.sleep(random.uniform(0.005, 0.03))
        raise RuntimeError(f"bucket {b}: gave up after {max_tries} WrongShard retries")

    async def close(self) -> None:
        for p in self.pools.values():
            await p.close()
        if self.identity is not None:
            await self.identity.close()


@dataclass
class Ack:
    rows: dict[str, set] = field(default_factory=lambda: defaultdict(set))   # table -> pk tuples
    task_state: dict[uuid.UUID, str] = field(default_factory=dict)
    dispute_state: dict[uuid.UUID, str] = field(default_factory=dict)
    bucket_of: dict[uuid.UUID, int] = field(default_factory=dict)
    ops: int = 0

    def add(self, table: str, *pk) -> None:
        self.rows[table].add(tuple(str(x) for x in pk))


async def _emit(c, b, etype, agg) -> uuid.UUID:
    eid = uuid.uuid4()
    await c.execute("INSERT INTO outbox (event_id, bucket, event_type, aggregate_id, payload) "
                    "VALUES ($1,$2,$3,$4,$5)", eid, b, etype, agg, {"t": etype})
    return eid


@dataclass
class _Task:
    task_id: uuid.UUID
    bucket: int
    asset_id: uuid.UUID
    kind: str
    state: str
    lease_version: int = 0
    parent: uuid.UUID | None = None
    label_id: uuid.UUID | None = None
    labeler: uuid.UUID | None = None
    open_dispute: uuid.UUID | None = None


class Writer:
    """One simulated client. Two worker identities (labeler `wa`, double-labeler `wb`) so blind
    pairs are by two people. Every op is one transaction; results recorded only after commit."""

    def __init__(self, cl: Cluster, buckets: list[int], ack: Ack, seed: int):
        self.cl, self.buckets, self.ack = cl, buckets, ack
        self.rng = random.Random(seed)
        self.wa, self.wb = uuid.uuid4(), uuid.uuid4()
        self.tasks: dict[uuid.UUID, _Task] = {}

    def _pick(self, pred):
        c = [t for t in self.tasks.values() if pred(t)]
        return self.rng.choice(c) if c else None

    async def step(self) -> None:
        r = self.rng.random()
        t = None
        if r < 0.25 or not self.tasks:
            return await self.create(self.rng.choice(self.buckets))
        if r < 0.45 and (t := self._pick(lambda t: t.state == "queued")):
            return await self.claim(t)
        if r < 0.70 and (t := self._pick(lambda t: t.state == "leased")):
            return await self.submit(t)
        if r < 0.80 and (t := self._pick(lambda t: t.open_dispute is not None and t.state == "disputed")):
            return await self.resolve(t)
        if r < 0.88 and (t := self._pick(lambda t: t.state == "approved" and t.label_id is not None)):
            return await self.recheck_start(t)
        if r < 0.95 and (t := self._pick(lambda t: t.state == "recheck_pending")):
            return await self.recheck_reject(t)
        return await self.create(self.rng.choice(self.buckets))

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await self.step()
            self.ack.ops += 1
            await asyncio.sleep(0)

    # ---- operations ---------------------------------------------------------------------
    async def create(self, b: int) -> None:
        aid, tid = uuid.uuid4(), uuid.uuid4()
        sha = f"{b:03x}" + secrets.token_hex(31)[:61]

        async def fn(c):
            await c.execute("INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes) "
                            "VALUES ($1,$2,$3,$4,$5,'image',123)", aid, sha, b, PROJECT, f"orig/{sha}")
            await c.execute("INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state) "
                            "VALUES ($1,$2,$3,$4,'label','queued')", tid, b, aid, PROJECT)
            return await _emit(c, b, "TaskCreated", tid)

        eid = await self.cl.tx(b, fn)
        self.ack.add("assets", aid); self.ack.add("tasks", tid); self.ack.add("outbox", eid)
        self.tasks[tid] = _Task(tid, b, aid, "label", "queued")
        self._state(self.tasks[tid])

    def _state(self, t: _Task) -> None:
        self.ack.task_state[t.task_id] = t.state
        self.ack.bucket_of[t.task_id] = t.bucket

    async def claim(self, t: _Task) -> None:
        w = self.wa if t.kind == "label" else self.wb

        async def fn(c):
            v = await c.fetchval(
                "UPDATE tasks SET state='leased', lease_version=lease_version+1, leased_by=$2, "
                "lease_expires_at=now()+interval '1 hour' WHERE task_id=$1 AND state='queued' "
                "RETURNING lease_version", t.task_id, w)
            assert v is not None, "claim lost its task (state diverged)"
            await c.execute("INSERT INTO leases (task_id, lease_version, bucket, worker_id, expires_at) "
                            "VALUES ($1,$2,$3,$4, now()+interval '1 hour')", t.task_id, v, t.bucket, w)
            return v, await _emit(c, t.bucket, "TaskLeased", t.task_id)

        v, eid = await self.cl.tx(t.bucket, fn)
        self.ack.add("leases", t.task_id, v); self.ack.add("outbox", eid)
        t.state, t.lease_version = "leased", v
        self._state(t)

    async def submit(self, t: _Task) -> None:
        w = self.wa if t.kind == "label" else self.wb
        lid, key = uuid.uuid4(), secrets.token_hex(8)
        double = t.kind == "label" and self.rng.random() < 0.35
        agreed = self.rng.random() < 0.5
        child = uuid.uuid4()
        pair = uuid.uuid4()
        d1, d2 = uuid.uuid4(), uuid.uuid4()
        e1, e2 = uuid.uuid4(), uuid.uuid4()
        parent = self.tasks.get(t.parent) if t.parent else None
        acks: list[tuple] = []

        async def fn(c):
            acks.clear()
            st = await c.fetchval("SELECT state FROM tasks WHERE task_id=$1 FOR UPDATE", t.task_id)
            assert st == "leased", st
            await c.execute(
                "INSERT INTO label_versions (label_id, task_id, bucket, asset_id, project_id, worker_id, "
                "lease_version, schema_id, schema_version, payload, idempotency_key) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7,'classify',1,$8,$9)",
                lid, t.task_id, t.bucket, t.asset_id, PROJECT, w, t.lease_version, {"c": "x"}, key)
            await c.execute("UPDATE tasks SET state='submitted', leased_by=NULL, lease_expires_at=NULL "
                            "WHERE task_id=$1", t.task_id)
            await c.execute("INSERT INTO idempotency_keys (worker_id, key, bucket, operation, request_hash, response) "
                            "VALUES ($1,$2,$3,'submit','h',$4)", w, key, t.bucket, {"label_id": str(lid)})
            acks.extend([("label_versions", lid), ("idempotency_keys", w, t.bucket, key)])
            if t.kind == "label" and double:
                await c.execute(
                    "INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, parent_task_id, "
                    "excluded_workers, priority) VALUES ($1,$2,$3,$4,'double_label','queued',$5,$6,10)",
                    child, t.bucket, t.asset_id, PROJECT, t.task_id, [w])
                await c.execute("UPDATE tasks SET state='in_consensus' WHERE task_id=$1", t.task_id)
                acks.append(("tasks", child))
            elif t.kind == "label":
                await c.execute("UPDATE tasks SET state='approved' WHERE task_id=$1", t.task_id)
                await c.execute("INSERT INTO work_ledger (entry_id, bucket, task_id, worker_id, entry_type) "
                                "VALUES ($1,$2,$3,$4,'approved')", e1, t.bucket, t.task_id, w)
                acks.append(("work_ledger", e1))
            else:  # double_label: compare with the parent's label
                await c.fetchval("SELECT state FROM tasks WHERE task_id=$1 FOR UPDATE", parent.task_id)
                await c.execute(
                    "INSERT INTO consensus_pairs (pair_id, bucket, asset_id, first_task_id, second_task_id, "
                    "first_label_id, second_label_id, first_worker_id, second_worker_id, score, agreed, comparer) "
                    "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,'classify_exact@1')",
                    pair, t.bucket, t.asset_id, parent.task_id, t.task_id, parent.label_id, lid,
                    parent.labeler, w, 1.0 if agreed else 0.0, agreed)
                acks.append(("consensus_pairs", pair))
                if agreed:
                    await c.execute("UPDATE tasks SET state='approved' WHERE task_id = ANY($1::uuid[])",
                                    [parent.task_id, t.task_id])
                    await c.execute("INSERT INTO work_ledger (entry_id, bucket, task_id, worker_id, entry_type) "
                                    "VALUES ($1,$2,$3,$4,'approved'), ($5,$2,$6,$7,'approved')",
                                    e1, t.bucket, parent.task_id, parent.labeler, e2, t.task_id, w)
                    acks.extend([("work_ledger", e1), ("work_ledger", e2)])
                else:
                    await c.execute("UPDATE tasks SET state='disputed' WHERE task_id = ANY($1::uuid[])",
                                    [parent.task_id, t.task_id])
                    await c.execute(
                        "INSERT INTO disputes (dispute_id, bucket, asset_id, task_id, kind, ref_id) VALUES "
                        "($1,$2,$3,$4,'consensus_disagreement',$5), ($6,$2,$3,$7,'consensus_disagreement',$5)",
                        d1, t.bucket, t.asset_id, parent.task_id, pair, d2, t.task_id)
                    acks.extend([("disputes", d1), ("disputes", d2)])
            acks.append(("outbox", await _emit(c, t.bucket, "LabelSubmitted", t.task_id)))

        await self.cl.tx(t.bucket, fn)
        for a in acks:
            self.ack.add(*a)
        t.label_id, t.labeler = lid, w
        if t.kind == "label" and double:
            t.state = "in_consensus"
            self.tasks[child] = _Task(child, t.bucket, t.asset_id, "double_label", "queued", parent=t.task_id)
            self._state(self.tasks[child])
        elif t.kind == "label":
            t.state = "approved"
        elif agreed:
            t.state = parent.state = "approved"
            self._state(parent)
        else:
            t.state = parent.state = "disputed"
            parent.open_dispute, t.open_dispute = d1, d2
            self.ack.dispute_state[d1] = self.ack.dispute_state[d2] = "open"
            self._state(parent)
        self._state(t)

    async def resolve(self, t: _Task) -> None:
        d = t.open_dispute
        eid = uuid.uuid4()
        inserted = []

        async def fn(c):
            inserted.clear()
            n = await c.execute("UPDATE disputes SET state='resolved', resolution='approve', resolved_by=$2, "
                                "resolved_at=now() WHERE dispute_id=$1 AND state='open'", d, ADMIN)
            assert n == "UPDATE 1", n
            await c.execute("UPDATE tasks SET state='approved' WHERE task_id=$1", t.task_id)
            r = await c.fetchval("INSERT INTO work_ledger (entry_id, bucket, task_id, worker_id, entry_type) "
                                 "VALUES ($1,$2,$3,$4,'approved') ON CONFLICT DO NOTHING RETURNING entry_id",
                                 eid, t.bucket, t.task_id, t.labeler)
            if r:
                inserted.append(r)
            return await _emit(c, t.bucket, "DisputeResolved", d)

        ev = await self.cl.tx(t.bucket, fn)
        self.ack.add("outbox", ev)
        for r in inserted:
            self.ack.add("work_ledger", r)
        t.state, t.open_dispute = "approved", None
        self.ack.dispute_state[d] = "resolved"
        self._state(t)

    async def recheck_start(self, t: _Task) -> None:
        async def fn(c):
            await c.execute("UPDATE tasks SET state='recheck_pending' WHERE task_id=$1", t.task_id)
            return await _emit(c, t.bucket, "RecheckQueued", t.task_id)

        self.ack.add("outbox", await self.cl.tx(t.bucket, fn))
        t.state = "recheck_pending"
        self._state(t)

    async def recheck_reject(self, t: _Task) -> None:
        d, rev = uuid.uuid4(), uuid.uuid4()
        ins = []

        async def fn(c):
            ins.clear()
            await c.execute("UPDATE tasks SET state='disputed' WHERE task_id=$1", t.task_id)
            await c.execute("INSERT INTO disputes (dispute_id, bucket, asset_id, task_id, kind) "
                            "VALUES ($1,$2,$3,$4,'recheck_failed')", d, t.bucket, t.asset_id, t.task_id)
            r = await c.fetchval("INSERT INTO work_ledger (entry_id, bucket, task_id, worker_id, entry_type) "
                                 "VALUES ($1,$2,$3,$4,'reversal') ON CONFLICT DO NOTHING RETURNING entry_id",
                                 rev, t.bucket, t.task_id, t.labeler)
            if r:
                ins.append(("work_ledger", r))
            r = await c.fetchval("INSERT INTO export_exclusions (label_id, bucket, reason) VALUES ($1,$2,'recheck_failed') "
                                 "ON CONFLICT DO NOTHING RETURNING label_id", t.label_id, t.bucket)
            if r:
                ins.append(("export_exclusions", r))
            ins.append(("outbox", await _emit(c, t.bucket, "DisputeOpened", d)))

        await self.cl.tx(t.bucket, fn)
        for a in ins:
            self.ack.add(*a)
        self.ack.add("disputes", d)
        self.ack.dispute_state[d] = "open"
        t.state, t.open_dispute = "disputed", d
        self._state(t)


class FakeRelay:
    """Marks outbox rows published (like corpus/events' relay) and records event ids."""

    def __init__(self, cl: Cluster):
        self.cl = cl
        self.published: list[str] = []

    async def drain_once(self, sid: str) -> int:
        rows = await self.cl.pools[sid].fetch(
            "UPDATE outbox SET published_at = now() WHERE seq IN (SELECT seq FROM outbox "
            "WHERE published_at IS NULL ORDER BY seq LIMIT 500 FOR UPDATE SKIP LOCKED) RETURNING event_id")
        self.published += [str(r["event_id"]) for r in rows]
        return len(rows)

    async def run(self, stop: asyncio.Event, period: float = 0.05) -> None:
        while not stop.is_set():
            for sid in list(self.cl.pools):
                await self.drain_once(sid)
            await asyncio.sleep(period)

    async def drain_all(self) -> None:
        while sum([await self.drain_once(s) for s in list(self.cl.pools)]):
            pass


def _pk_sql(table: str) -> str:
    # aliased so a PK containing `bucket` doesn't collide with the selected bucket column
    return ", ".join(f"{k}::text AS pk_{k}" for k in PK[table])


async def check_exactly_once(cl: Cluster, ack: Ack, buckets: list[int]) -> dict:
    """Every acknowledged row exists exactly once, on the shard owning its bucket; no other rows
    of these buckets exist anywhere (no phantoms / duplicates); task & dispute states match the
    last acknowledged state; I6 holds for all 4096 buckets."""
    await cl.refresh()
    errors: list[str] = []
    seen: dict[str, dict[tuple, list[str]]] = {t: defaultdict(list) for t in PK}
    for sid, pool in cl.pools.items():
        for table in PK:
            for r in await pool.fetch(f"SELECT bucket, {_pk_sql(table)} FROM {table} WHERE bucket = ANY($1::int[])",
                                      buckets):
                pk = tuple(r[f"pk_{k}"] for k in PK[table])
                seen[table][pk].append(sid)
                if cl._map[r["bucket"]] != sid:
                    errors.append(f"{table}{pk} on non-owner {sid} (bucket {r['bucket']} owned by {cl._map[r['bucket']]})")
    for table in PK:
        acked = ack.rows.get(table, set())
        for pk in acked:
            if len(seen[table].get(pk, [])) != 1:
                errors.append(f"acked {table}{pk} present {len(seen[table].get(pk, []))}x")
        for pk, where in seen[table].items():
            if pk not in acked:
                errors.append(f"unacknowledged row {table}{pk} on {where}")
            elif len(where) > 1:
                errors.append(f"duplicate {table}{pk} on {where}")
    # last acknowledged states (catches lost updates)
    for tid, st in ack.task_state.items():
        sid = cl._map[ack.bucket_of[tid]]
        got = await cl.pools[sid].fetchval("SELECT state FROM tasks WHERE task_id=$1", tid)
        if got != st:
            errors.append(f"task {tid}: state {got}, acknowledged {st}")
    for did, st in ack.dispute_state.items():
        got = None
        for pool in cl.pools.values():
            got = got or await pool.fetchval("SELECT state FROM disputes WHERE dispute_id=$1", did)
        if got != st:
            errors.append(f"dispute {did}: state {got}, acknowledged {st}")
    errors += await check_i6(cl)
    return {"errors": errors, "rows": {t: len(v) for t, v in ack.rows.items()}}


async def check_i6(cl: Cluster) -> list[str]:
    errors = []
    mp = {r["bucket"]: (r["shard_id"], r["epoch"]) for r in
          await cl.identity.fetch("SELECT bucket, shard_id, epoch FROM bucket_shard_map")}
    active: dict[int, list] = defaultdict(list)
    for sid, pool in cl.pools.items():
        for r in await pool.fetch("SELECT bucket, state, epoch FROM owned_buckets"):
            if r["state"] == "active":
                active[r["bucket"]].append((sid, r["epoch"]))
            else:
                errors.append(f"I6: bucket {r['bucket']} left in state {r['state']} on {sid}")
        for table in PK:
            for r in await pool.fetch(f"SELECT DISTINCT bucket FROM {table}"):
                if mp[r["bucket"]][0] != sid:
                    errors.append(f"I6: {table} has rows of bucket {r['bucket']} on non-owner {sid}")
    for b in range(4096):
        if active.get(b) != [mp[b]]:
            errors.append(f"I6: bucket {b} active on {active.get(b)} but map says {mp[b]}")
    live = await cl.identity.fetchval(
        "SELECT count(*) FROM bucket_migrations WHERE phase NOT IN ('cleaned','aborted')")
    if live:
        errors.append(f"{live} migrations still live")
    return errors
