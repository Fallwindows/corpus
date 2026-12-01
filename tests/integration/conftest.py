"""Integration harness: real Postgres (temp cluster, 4 shards), Redis, Redpanda, LocalStack, OpenSearch.

One `stack` per session: the real FastAPI app (corpus.api.app.create_app) with its real lifespan, an
httpx ASGI client, the outbox relay, the identity-ladder consumer and the OpenSearch read-model
consumer. Every test makes its own project / workers so tests never see each other's rows.
"""
from __future__ import annotations

import asyncio
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import httpx
import pytest_asyncio

from corpus.api.app import create_app
from corpus.common.config import Settings
from corpus.common.ids import bucket_of, parse_task_ref
from corpus.common.projects import create_project
from corpus.common.testing import temp_cluster
from corpus.contracts.interfaces import ProjectConfig
from corpus.events import AdminReadModel, KafkaPublisher, OutboxRelay
from corpus.events.consumer import ConsumerRunner
from corpus.events.opensearch import OpenSearchHttp
from corpus.events.publisher import delete_topics
from corpus.ingest import IngestWorker, setup_resources, teardown_resources

from it_helpers import COMPARER, sha_in_bucket, until  # noqa: E402,F401

_UNUSED = {"classify": "classify_exact", "bbox": "bbox_iou", "segment": "segment_overlap",
            "freeform": "freeform_exact"}


@dataclass
class Stack:
    cluster: Any
    cfg: Settings
    app: Any
    client: httpx.AsyncClient
    svc: Any
    res: dict
    os: OpenSearchHttp
    tasks: list = field(default_factory=list)

    @property
    def pools(self):
        return self.svc.pools

    @property
    def redis(self):
        return self.svc.redis

    # ---------------------------------------------------------------- http
    async def call(self, method: str, path: str, *, worker: UUID | str | None = None, admin: bool = False,
                   key: str | None = "auto", json: Any = None, params: dict | None = None,
                   headers: dict | None = None) -> httpx.Response:
        h = dict(headers or {})
        if worker is not None:
            h["X-Worker-Id"] = str(worker)
        if admin:
            h["X-Admin"] = "1"
        if key == "auto" and method == "POST":
            h["Idempotency-Key"] = uuid.uuid4().hex
        elif key not in (None, "auto"):
            h["Idempotency-Key"] = key
        return await self.client.request(method, path, headers=h, json=json, params=params)

    async def claim(self, worker, project, role: str = "labeler") -> httpx.Response:
        return await self.call("POST", "/v1/tasks/claim", worker=worker, key=None,
                               json={"project_id": str(project), "role": role})

    async def submit(self, worker, lease: dict, payload: dict, key: str | None = "auto",
                     token: int | None = None) -> httpx.Response:
        return await self.call("POST", f"/v1/tasks/{lease['task_ref']}/submit", worker=worker, key=key,
                               json={"lease_token": lease["lease_token"] if token is None else token,
                                     "schema_id": lease["schema_id"], "schema_version": lease["schema_version"],
                                     "payload": payload})

    async def decide(self, worker, lease: dict, decision: str, reason: str | None = None,
                     key: str | None = "auto") -> httpx.Response:
        return await self.call("POST", f"/v1/reviews/{lease['task_ref']}/decide", worker=worker, key=key,
                               json={"lease_token": lease["lease_token"], "decision": decision,
                                     "reason": reason})

    async def resolve(self, admin_worker, dispute_ref: str, resolution: str, key: str | None = "auto"):
        return await self.call("POST", f"/v1/admin/disputes/{dispute_ref}/resolve", worker=admin_worker,
                               admin=True, key=key, json={"resolution": resolution, "note": "t"})

    async def open_disputes(self, **params) -> list[dict]:
        r = await self.call("GET", "/v1/admin/disputes", admin=True, params={"limit": 1000, **params})
        assert r.status_code == 200, r.text
        return r.json()

    # ---------------------------------------------------------------- fixtures data
    async def make_project(self, schema: str = "classify", *, double: float = 0.0, spot: float = 0.0,
                           trial: int = 3, lease: int = 600, comparer: str | None = None,
                           params: dict | None = None) -> UUID:
        pid = uuid.uuid4()
        await create_project(self.pools.identity, ProjectConfig(
            project_id=pid, name=f"it-{pid.hex[:8]}", schema_id=schema, schema_version=1,
            double_label_rate=double, spot_check_rate=spot, trial_size=trial, lease_seconds=lease,
            comparer=comparer or COMPARER[schema], comparer_params=params or {}))
        return pid

    async def make_worker(self, status: str = "standard", country: str = "US") -> UUID:
        wid = uuid.uuid4()
        r = await self.call("POST", "/v1/admin/workers", admin=True, key=None, json={
            "worker_id": str(wid), "display_name": f"w-{wid.hex[:6]}", "country": country, "status": status})
        assert r.status_code == 200, r.text
        return wid

    async def shard_pool(self, bucket: int):
        return await self.pools.shard(await self.svc.router.shard_for_bucket(bucket))

    async def seed_asset(self, project: UUID, *, bucket: int | None = None, gold: dict | None = None,
                         media_type: str = "image") -> dict:
        """Equivalent of what the ingest worker commits (behavior.md 10): asset (+ label task unless
        gold) + outbox events, in one transaction on the owning shard."""
        from corpus.common import outbox
        from corpus.common.db import bucket_tx
        from corpus.common.ids import task_ref
        b = secrets.randbelow(4096) if bucket is None else bucket
        sha = sha_in_bucket(b)
        assert bucket_of(sha) == b
        asset_id, task_id = uuid.uuid4(), uuid.uuid4()
        pool = await self.shard_pool(b)
        async with bucket_tx(pool, b) as conn:
            await conn.execute(
                "INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes, "
                "width, height, renditions, gold_answer) VALUES ($1,$2,$3,$4,$5,$6,1234,96,64,$7,$8)",
                asset_id, sha, b, project, f"orig/{sha}", media_type, {"thumb": f"thumbs/{sha}.jpg"}, gold)
            await outbox.emit(conn, bucket=b, event_type="AssetIngested", aggregate_id=asset_id,
                              payload={"asset_id": asset_id, "sha256": sha, "project_id": project,
                                       "bytes": 1234, "media_type": media_type})
            ref = None
            if gold is None:
                await conn.execute("INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state) "
                                   "VALUES ($1,$2,$3,$4,'label','queued')", task_id, b, asset_id, project)
                ref = task_ref(b, task_id)
                await outbox.emit(conn, bucket=b, event_type="TaskCreated", aggregate_id=task_id,
                                  payload={"task_id": task_id, "task_ref": ref, "kind": "label",
                                           "project_id": project, "asset_id": asset_id,
                                           "parent_task_id": None})
        return {"asset_id": asset_id, "bucket": b, "sha": sha, "task_id": task_id, "task_ref": ref}

    # ---------------------------------------------------------------- inspection
    async def task_row(self, ref: str):
        b, tid = parse_task_ref(ref)
        return await (await self.shard_pool(b)).fetchrow("SELECT * FROM tasks WHERE task_id=$1", tid)

    async def task_state(self, ref: str) -> str:
        return (await self.task_row(ref))["state"]

    async def rows(self, sql: str, *args) -> list:
        out = []
        for sid in self.pools.shard_ids():
            out += [(sid, r) for r in await (await self.pools.shard(sid)).fetch(sql, *args)]
        return out

    async def worker_status(self, wid) -> str:
        return await self.pools.identity.fetchval("SELECT status FROM workers WHERE worker_id=$1", wid)

    async def expire_lease(self, ref: str) -> None:
        b, tid = parse_task_ref(ref)
        pool = await self.shard_pool(b)
        async with pool.acquire() as c:
            await c.execute("UPDATE tasks SET lease_expires_at = now() - interval '1 minute' "
                            "WHERE task_id=$1", tid)

    async def unpublished(self) -> int:
        return sum(r["n"] for _, r in await self.rows(
            "SELECT count(*) AS n FROM outbox WHERE published_at IS NULL"))

    async def os_search(self, index_suffix: str, query: dict | None = None) -> list[dict]:
        idx = f"{self.cfg.resource_prefix}-{index_suffix}"
        try:
            await self.os.refresh(idx)
            return await self.os.search(idx, query, size=1000)
        except httpx.HTTPStatusError:
            return []

    def ingest_worker(self) -> IngestWorker:
        return IngestWorker(self.pools, self.svc.router, self.cfg)


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def stack():
    async with temp_cluster(n_shards=4) as cluster:
        cfg = cluster.settings()
        res = setup_resources(cfg)
        app = create_app(settings=cfg)
        lifespan = app.router.lifespan_context(app)
        await lifespan.__aenter__()
        svc = app.state.services
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                   base_url="http://corpus.test", timeout=30)
        osc = OpenSearchHttp(cfg.opensearch_url)
        st = Stack(cluster, cfg, app, client, svc, res, osc)
        stop = asyncio.Event()
        pub = await KafkaPublisher(cfg).start()
        relay = OutboxRelay(svc.pools, pub, cfg, poll_interval=0.05)
        gid = uuid.uuid4().hex[:8]
        ladder_runner = ConsumerRunner(f"identity-ladder-{gid}", svc.ladder.handle_event, cfg)
        readmodel = AdminReadModel(cfg)
        st.tasks = [asyncio.create_task(relay.run_forever(stop)),
                    asyncio.create_task(ladder_runner.run_forever(stop)),
                    asyncio.create_task(readmodel.run_forever(stop))]
        try:
            yield st
        finally:
            stop.set()
            await asyncio.gather(*[asyncio.wait_for(t, 30) for t in st.tasks], return_exceptions=True)
            for t in st.tasks:
                t.cancel()
            await pub.close()
            await client.aclose()
            async for k in svc.redis.scan_iter(match=f"{cfg.redis_prefix}*"):
                await svc.redis.delete(k)
            await lifespan.__aexit__(None, None, None)
            for suffix in ("disputes", "tasks"):
                try:
                    await osc.delete_index(f"{cfg.resource_prefix}-{suffix}")
                except Exception:
                    pass
            await osc.close()
            await delete_topics(cfg.kafka_bootstrap, [cfg.events_topic, f"{cfg.resource_prefix}-dlq"])
            teardown_resources(cfg)
