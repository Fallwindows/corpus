"""label_corrections rows of a moved bucket arrive on the target unchanged and leave the source
(decisions.md #43, #49). Modelled on test_outbox.py."""
from __future__ import annotations

import uuid

import asyncpg
import pytest

from corpus.common.db import Pools
from corpus.common.testing import temp_cluster
from corpus.rebalancer import PgRebalancer, RebalancerConfig
from corpus.rebalancer import copy as cp
from corpus.rebalancer.tests.workload import Cluster, check_i6

_ROW = ("SELECT correction_id, bucket, task_id, label_id, review_id, reviewer_id, payload, score, "
        "created_at FROM label_corrections WHERE bucket = $1 ORDER BY correction_id")


async def _reviewed_with_correction(cl: Cluster, b: int, i: int) -> uuid.UUID:
    """asset → label task (approved) + label → review task → review 'fix' (minor) → correction."""
    asset, task, review_task = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    label, review, corr = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    labeler, reviewer, project = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    sha = f"{b:03x}{i:061x}"

    async def fn(c):
        await c.execute("INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, "
                        "bytes) VALUES ($1,$2,$3,$4,'orig/x','image',1)", asset, sha, b, project)
        await c.execute("INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, "
                        "lease_version) VALUES ($1,$2,$3,$4,'label','approved',1)", task, b, asset, project)
        await c.execute("INSERT INTO leases (task_id, lease_version, bucket, worker_id, expires_at) "
                        "VALUES ($1,1,$2,$3,now() + interval '10 minutes')", task, b, labeler)
        await c.execute("INSERT INTO label_versions (label_id, task_id, bucket, asset_id, project_id, "
                        "worker_id, lease_version, schema_id, schema_version, payload, idempotency_key) "
                        "VALUES ($1,$2,$3,$4,$5,$6,1,'classify',2,$7,'k')", label, task, b, asset,
                        project, labeler, {"tags": ["lame"]})
        await c.execute("INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, "
                        "parent_task_id, excluded_workers, lease_version) "
                        "VALUES ($1,$2,$3,$4,'review','approved',$5,$6,1)", review_task, b, asset,
                        project, task, [labeler])
        await c.execute("INSERT INTO reviews (review_id, review_task_id, reviewed_task_id, label_id, "
                        "bucket, reviewer_id, labeler_id, decision, outcome, idempotency_key) "
                        "VALUES ($1,$2,$3,$4,$5,$6,$7,'fix','approve','r')", review, review_task, task,
                        label, b, reviewer, labeler)
        await c.execute("INSERT INTO label_corrections (correction_id, bucket, task_id, label_id, "
                        "review_id, reviewer_id, payload, score) VALUES ($1,$2,$3,$4,$5,$6,$7,0.5)",
                        corr, b, task, label, review, reviewer, {"tags": ["lame", "thin"]})
    await cl.tx(b, fn)
    return corr


async def test_label_corrections_survive_a_bucket_move():
    assert [t for t, _ in cp.TABLES].index("label_corrections") > \
        [t for t, _ in cp.TABLES].index("reviews")                # FK order
    async with temp_cluster(n_shards=2) as c:
        cl = await Cluster(c.identity_dsn, c.shard_dsns).start()
        pools = await Pools(c.identity_dsn, cfg=c.settings()).start()
        try:
            src, dst = cl.pools["shard-0"], cl.pools["shard-1"]
            assert await cl.owner(0) == "shard-0"
            ids = [await _reviewed_with_correction(cl, 0, i) for i in range(5)]
            own = await _reviewed_with_correction(cl, 1, 99)          # target's own row, untouched
            before = [dict(r) for r in await src.fetch(_ROW, 0)]
            assert {r["correction_id"] for r in before} == set(ids)

            rb = PgRebalancer(pools, None, None, c.settings(), config=RebalancerConfig())
            out = await rb.move_bucket_outcome(0, "shard-1")
            assert out.status == "cleaned", out

            after = [dict(r) for r in await dst.fetch(_ROW, 0)]
            assert after == before                                   # every column, byte for byte
            assert await src.fetchval("SELECT count(*) FROM label_corrections WHERE bucket=0") == 0
            assert await dst.fetchval("SELECT count(*) FROM label_corrections WHERE correction_id=$1",
                                      own) == 1
            # still append-only on the target, and the one-per-review rule still holds there
            with pytest.raises(asyncpg.RaiseError):
                await dst.execute("UPDATE label_corrections SET score = 1 WHERE correction_id=$1", ids[0])
            r = await dst.fetchrow("SELECT * FROM label_corrections WHERE correction_id=$1", ids[0])
            with pytest.raises(asyncpg.UniqueViolationError):
                await dst.execute(
                    "INSERT INTO label_corrections (correction_id, bucket, task_id, label_id, review_id, "
                    "reviewer_id, payload, score) VALUES ($1,$2,$3,$4,$5,$6,$7,$8)", uuid.uuid4(),
                    r["bucket"], r["task_id"], r["label_id"], r["review_id"], r["reviewer_id"],
                    r["payload"], r["score"])
            await cl.refresh()
            assert not await check_i6(cl)
        finally:
            await cl.close()
            await pools.close()
