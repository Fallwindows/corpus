"""GET /v1/admin/decisions with 10,000 open disputes on a 4-shard temp cluster (ui-stage.md:
p95 under 300 ms). Seeds the rows with bulk inserts (no engine), then times the real HTTP route
through the ASGI app with the real PgDecisionService. Set CORPUS_PERF_DISPUTES to change the size."""
from __future__ import annotations

import asyncio
import json
import os
import random
import statistics
import time
import uuid

import httpx
import pytest
import redis.asyncio as aioredis

from corpus.api.app import Services, create_app
from corpus.common.db import Pools
from corpus.common.testing import temp_cluster
from corpus.core.review import PgDecisionService
from corpus.core.review.tests.helpers import FakeRouter, sha_in_bucket

pytestmark = pytest.mark.asyncio(loop_scope="session")
N = int(os.environ.get("CORPUS_PERF_DISPUTES", "10000"))
P95_BUDGET_S = float(os.environ.get("CORPUS_PERF_P95_S", "0.3"))


async def seed(pools: Pools, router: FakeRouter, n: int, labelers: list[uuid.UUID], reviewers: list[uuid.UUID],
               project_id: uuid.UUID) -> int:
    """~n open disputes: 45 % review_rejected (a fifth with a correction), 10 % recheck_failed,
    10 % gold_failed, the rest pairs (two disputes per card). Spread over many buckets."""
    rnd = random.Random(7)
    rows: dict[str, dict[str, list]] = {}
    made = 0
    bucket_pool = list(range(2000, 2400))
    gold_workers = labelers[:20]

    def tab(sid: str, name: str) -> list:
        return rows.setdefault(sid, {}).setdefault(name, [])

    box = {"boxes": [{"x": 0, "y": 0, "w": 100, "h": 100, "cls": "cow"}]}
    box2 = {"boxes": [{"x": 4, "y": 4, "w": 100, "h": 100, "cls": "calf"}]}
    while made < n:
        b = rnd.choice(bucket_pool)
        sid = await router.shard_for_bucket(b)
        kind = rnd.random()
        asset = uuid.uuid4()
        tab(sid, "assets").append((asset, sha_in_bucket(b), b, project_id, "k", "image", 10, 640, 480,
                                   {"work": "work/x.webp"}, None))

        def task(kind_, state, parent=None, assigned=None, excl=()):
            t = uuid.uuid4()
            tab(sid, "tasks").append((t, b, asset, project_id, kind_, state, parent, assigned, list(excl)))
            return t

        def label(t, w, payload):
            l = uuid.uuid4()
            tab(sid, "labels").append((l, t, b, asset, project_id, w, payload))
            return l

        if kind < 0.65:                        # review reject / major fix / recheck
            lab, rev = rnd.choice(labelers), rnd.choice(reviewers)
            recheck = kind >= 0.55
            parent = task("label", "disputed")
            l = label(parent, lab, box)
            rt = task("recheck" if recheck else "review", "approved", parent, None, [lab])
            rid = uuid.uuid4()
            fix = (not recheck) and rnd.random() < 0.2
            tab(sid, "reviews").append((rid, rt, parent, l, b, rev, lab, "fix" if fix else "reject",
                                        "reject" if fix else None, recheck))
            if fix:
                tab(sid, "corr").append((uuid.uuid4(), b, parent, l, rid, rev, box2, 0.5))
            tab(sid, "disputes").append((uuid.uuid4(), b, asset, parent,
                                         "recheck_failed" if recheck else "review_rejected", rid, project_id))
            made += 1
        elif kind < 0.75:                      # gold fail
            w = rnd.choice(gold_workers)
            t = task("gold", "disputed", None, w)
            label(t, w, box)
            tab(sid, "disputes").append((uuid.uuid4(), b, asset, t, "gold_failed", None, project_id))
            tab(sid, "gold_answers").append((asset, box2))
            made += 1
        else:                                  # a disagreement: one card, two disputes
            w1, w2 = rnd.sample(labelers, 2)
            t1 = task("label", "disputed")
            t2 = task("double_label", "disputed", t1, None, [w1])
            l1, l2 = label(t1, w1, box), label(t2, w2, box2)
            pid = uuid.uuid4()
            tab(sid, "pairs").append((pid, b, asset, t1, t2, l1, l2, w1, w2))
            for t in (t1, t2):
                tab(sid, "disputes").append((uuid.uuid4(), b, asset, t, "consensus_disagreement", pid, project_id))
            made += 2
    ins = {
        "assets": "INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes, width, height, renditions, gold_answer) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
        "tasks": "INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, parent_task_id, assigned_worker, excluded_workers) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)",
        "labels": "INSERT INTO label_versions (label_id, task_id, bucket, asset_id, project_id, worker_id, lease_version, schema_id, schema_version, payload, idempotency_key) VALUES ($1,$2,$3,$4,$5,$6,1,'bbox',1,$7,'k')",
        "reviews": "INSERT INTO reviews (review_id, review_task_id, reviewed_task_id, label_id, bucket, reviewer_id, labeler_id, decision, outcome, is_recheck, idempotency_key) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,'k')",
        "corr": "INSERT INTO label_corrections (correction_id, bucket, task_id, label_id, review_id, reviewer_id, payload, score) VALUES ($1,$2,$3,$4,$5,$6,$7,$8)",
        "pairs": "INSERT INTO consensus_pairs (pair_id, bucket, asset_id, first_task_id, second_task_id, first_label_id, second_label_id, first_worker_id, second_worker_id, score, agreed, comparer) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,0.4,false,'bbox_iou@2')",
        "disputes": "INSERT INTO disputes (dispute_id, bucket, asset_id, task_id, kind, ref_id, project_id) VALUES ($1,$2,$3,$4,$5,$6,$7)",
    }
    order = ["assets", "tasks", "labels", "reviews", "corr", "pairs", "disputes"]
    for sid, tabs in rows.items():
        pool = await pools.shard(sid)
        async with pool.acquire() as conn:
            async with conn.transaction():
                # tasks reference parents inserted in the same batch: insert parents first
                tabs["tasks"].sort(key=lambda r: r[6] is not None)
                for name in order:
                    if tabs.get(name):
                        await conn.executemany(ins[name], tabs[name])
                for asset, g in tabs.get("gold_answers", []):
                    await conn.execute("UPDATE assets SET gold_answer=$2 WHERE asset_id=$1", asset, g)
            await conn.execute("ANALYZE")
    return made


async def test_decisions_p95_with_10k_open_disputes(env_unused=None):
    async with temp_cluster(n_shards=int(os.environ.get("CORPUS_PERF_SHARDS", "4"))) as c:
        cfg = c.settings()
        pools = await Pools(c.identity_dsn, cfg=cfg).start()
        router = FakeRouter(pools)
        await router.refresh()
        r = aioredis.from_url(cfg.redis_url)
        try:
            from corpus.common.projects import create_project
            from corpus.contracts.interfaces import ProjectClass, ProjectConfig
            project = ProjectConfig(project_id=uuid.uuid4(), name="perf", schema_id="bbox", schema_version=1,
                                    comparer="bbox_iou", classes=[
                                        ProjectClass(id="cow", label_en="Cow", label_es="Vaca", color="#1f6feb"),
                                        ProjectClass(id="calf", label_en="Calf", label_es="Becerro", color="#e4572e")])
            await create_project(pools.identity, project)
            labelers = [uuid.uuid4() for _ in range(300)]
            reviewers = [uuid.uuid4() for _ in range(12)]
            for w in labelers + reviewers:
                await pools.identity.execute(
                    "INSERT INTO workers (worker_id, display_name, country, status, checks_passed, checks_failed) "
                    "VALUES ($1,$2,'US',$3,40,5)", w, f"w-{w.hex[:6]}", "reviewer" if w in reviewers else "standard")
            for w in reviewers:
                await pools.identity.execute("INSERT INTO reviewer_stats (worker_id, calls, upheld, overturned) "
                                             "VALUES ($1, 120, 100, 20)", w)
            t0 = time.perf_counter()
            made = await seed(pools, router, N, labelers, reviewers, project.project_id)
            seed_s = time.perf_counter() - t0
            opens = sum([await (await pools.shard(s)).fetchval("SELECT count(*) FROM disputes WHERE state='open'")
                         for s in pools.shard_ids()])
            svc = PgDecisionService(pools, router, r, cfg)
            app = create_app(cfg, services=Services(engine=None, reviews=None, admin=None, ladder=None,
                                                    decisions=svc))
            client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
            queries = ["", "?kind=review_reject", "?kind=gold_fail", "?order=labeler", "?kind=disagreement",
                       f"?labeler_id={labelers[3]}", "?order=class_pair", "?limit=50"]
            lat: list[float] = []
            per_q: dict[str, list[float]] = {}
            for i in range(80):
                admin = uuid.uuid4()
                q = queries[i % len(queries)]
                t = time.perf_counter()
                resp = await client.get("/v1/admin/decisions" + q,
                                        headers={"X-Admin": "1", "X-Worker-Id": str(admin)})
                dt = time.perf_counter() - t
                assert resp.status_code == 200, resp.text
                body = resp.json()
                if i >= len(queries):          # the first pass warms pools and caches
                    lat.append(dt)
                    per_q.setdefault(q.split("=")[0] or "(none)", []).append(dt)
                if q == "":
                    assert len(body["cards"]) == 20 and body["queue_size"] >= 5000, body["queue_size"]
            lat.sort()
            p50, p95 = statistics.median(lat), lat[int(len(lat) * 0.95) - 1]
            out = {"open_disputes": opens, "seeded_s": round(seed_s, 1), "requests": len(lat),
                   "p50_ms": round(p50 * 1000, 1), "p95_ms": round(p95 * 1000, 1), "max_ms": round(lat[-1] * 1000, 1)}
            out["by_query_ms"] = {k: round(max(v) * 1000, 1) for k, v in per_q.items()}
            print("\nPERF decisions", json.dumps(out))
            assert opens >= N * 0.95
            assert p95 < P95_BUDGET_S, out
        finally:
            await r.aclose()
            await pools.close()
