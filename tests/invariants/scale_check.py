"""Checker scale probe (not collected by pytest): one shard with N label tasks that went through
claim → submit → approved (assets, tasks, leases, label_versions, work_ledger, outbox rows),
generated set-based in SQL, then time the full checker.

    PYTHONPATH=$PWD python -m tests.invariants.scale_check [N=1000000]
"""
from __future__ import annotations

import asyncio
import sys
import time
import uuid

import asyncpg

from corpus.common.testing import temp_cluster
from tests.invariants.check import check

GEN = """
SET LOCAL corpus.maintenance = 'on';
INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes)
SELECT md5(i::text || 'a')::uuid, lpad(to_hex(i % 4096), 3, '0') || substr(md5(i::text) || md5(i::text || 'x'), 1, 61),
       i % 4096, $1, 'k', 'image', 1 FROM generate_series(1, $2) i;
INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, lease_version)
SELECT md5(i::text || 't')::uuid, i % 4096, md5(i::text || 'a')::uuid, $1, 'label', 'approved', 1
  FROM generate_series(1, $2) i;
INSERT INTO leases (task_id, lease_version, bucket, worker_id, expires_at)
SELECT md5(i::text || 't')::uuid, 1, i % 4096, $3, now() + interval '1 hour' FROM generate_series(1, $2) i;
INSERT INTO label_versions (label_id, task_id, bucket, asset_id, project_id, worker_id, lease_version,
                            schema_id, schema_version, payload, idempotency_key)
SELECT md5(i::text || 'l')::uuid, md5(i::text || 't')::uuid, i % 4096, md5(i::text || 'a')::uuid, $1, $3, 1,
       'freeform', 1, '{"text":"x"}', i::text FROM generate_series(1, $2) i;
INSERT INTO work_ledger (entry_id, bucket, task_id, worker_id, entry_type)
SELECT md5(i::text || 'w')::uuid, i % 4096, md5(i::text || 't')::uuid, $3, 'approved' FROM generate_series(1, $2) i;
INSERT INTO outbox (event_id, bucket, event_type, aggregate_id, payload, published_at)
SELECT md5(i::text || 'e')::uuid, i % 4096, 'LabelSubmitted', md5(i::text || 't')::uuid, '{}', now()
  FROM generate_series(1, $2) i;
"""


async def main(n: int) -> None:
    async with temp_cluster(n_shards=1) as c:
        pid, wid = uuid.uuid4(), uuid.uuid4()
        conn = await asyncpg.connect(c.shard_dsns["shard-0"])
        try:
            t0 = time.monotonic()
            async with conn.transaction():
                sql = GEN.replace("$1", f"'{pid}'::uuid").replace("$2", str(int(n))) \
                         .replace("$3", f"'{wid}'::uuid")
                await conn.execute(sql)
            await conn.execute("ANALYZE")
            print(f"generated {n} approved label tasks (6 tables) in {time.monotonic() - t0:.1f}s")
        finally:
            await conn.close()
        idc = await asyncpg.connect(c.identity_dsn)
        await idc.execute("INSERT INTO projects (project_id,name,schema_id,schema_version,"
                          "double_label_rate,comparer) VALUES ($1,'s','freeform',1,0,'freeform_exact')", pid)
        await idc.close()
        t0 = time.monotonic()
        rep = await check(c.identity_dsn)
        print(rep.summary(10))
        print(f"checker: {time.monotonic() - t0:.1f}s for {n} tasks (+ the same number of leases, "
              f"labels, ledger rows, outbox rows)")


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 1_000_000))
