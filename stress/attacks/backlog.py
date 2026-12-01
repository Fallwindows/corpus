"""Task supply for the load experiments (breaker tool; product code untouched).

    python -m stress.attacks.backlog --tasks 1000000 [--lease-seconds 6] [--project <uuid>]

1. Creates the stress project (default id = stress.common.DEFAULT_PROJECT_ID, schema bbox@1,
   comparer bbox_iou, double_label_rate 0.10, spot_check_rate 0.10) with a SHORT lease so the
   harness's late-submit / expiry paths run (handoff/load-harness.md "Coordination needs").
   If the project exists, lease_seconds is left as is (projects are immutable here) and printed.
2. Inserts N assets + N queued `label` tasks spread uniformly over all 4096 buckets, each written
   to the shard that owns its bucket (identity bucket_shard_map; refuses if any bucket is not
   active on its mapped shard). Like stress/seed, it emits NO outbox rows (synthetic seed, not an
   effect) so the run starts with an empty outbox and the relay is not busy publishing the seed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import sys
import time
import uuid

import asyncpg

from stress import common as C

IDENTITY = os.environ.get("CORPUS_IDENTITY_DSN", "postgresql://corpus:corpus@127.0.0.1:16530/corpus_identity")


async def ensure_project(idc, project: uuid.UUID, lease_s: int, name: str, dl: float = 0.10,
                         spot: float = 0.10) -> int:
    await idc.execute(
        "INSERT INTO projects (project_id,name,schema_id,schema_version,double_label_rate,spot_check_rate,"
        "trial_size,comparer,comparer_params,lease_seconds) VALUES ($1,$2,'bbox',1,$5,$6,100,'bbox_iou',"
        "$3::jsonb,$4) ON CONFLICT (project_id) DO NOTHING",
        project, name, json.dumps({"iou_min": 0.9}), lease_s, dl, spot)
    return await idc.fetchval("SELECT lease_seconds FROM projects WHERE project_id=$1", project)


async def main_async(a) -> None:
    project = uuid.UUID(a.project)
    idc = await asyncpg.connect(IDENTITY)
    # the identity column may hold json text; let asyncpg pass a str
    lease = await ensure_project(idc, project, a.lease_seconds, a.name, a.double_rate, a.spot_rate)
    print(f"project {project} lease_seconds={lease}", flush=True)
    shards = {r["shard_id"]: r["dsn"] for r in await idc.fetch(
        "SELECT shard_id, dsn FROM shards WHERE state IN ('active','draining')")}
    bmap = {r["bucket"]: r["shard_id"] for r in await idc.fetch("SELECT bucket, shard_id FROM bucket_shard_map")}
    await idc.close()
    if len(bmap) != 4096:
        sys.exit(f"bucket_shard_map has {len(bmap)} rows")
    conns = {s: await asyncpg.connect(d) for s, d in shards.items()}
    for s, c in conns.items():
        owned = {r["bucket"] for r in await c.fetch("SELECT bucket FROM owned_buckets WHERE state='active'")}
        want = {b for b, sid in bmap.items() if sid == s}
        if owned != want:
            sys.exit(f"{s}: owned_buckets != map ({len(owned)} vs {len(want)}); migration in flight?")

    t0 = time.time()
    done = 0
    while done < a.tasks:
        n = min(a.batch, a.tasks - done)
        per: dict[str, list] = {s: [] for s in conns}
        for _ in range(n):
            sha = secrets.token_hex(32)
            b = int(sha[:3], 16)
            per[bmap[b]].append((uuid.uuid4(), sha, b, uuid.uuid4()))
        for s, rows in per.items():
            if not rows:
                continue
            aid = [r[0] for r in rows]
            sha = [r[1] for r in rows]
            bk = [r[2] for r in rows]
            tid = [r[3] for r in rows]
            c = conns[s]
            async with c.transaction():
                await c.execute("SET LOCAL synchronous_commit = off")
                await c.execute(
                    "INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes, width, height)"
                    " SELECT a, h, b, $4, 'orig/' || h, 'image', 2048, 96, 64"
                    " FROM unnest($1::uuid[], $2::text[], $3::int[]) AS x(a, h, b)", aid, sha, bk, project)
                await c.execute(
                    "INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state)"
                    " SELECT t, b, a, $4, 'label', 'queued'"
                    " FROM unnest($1::uuid[], $2::uuid[], $3::int[]) AS x(t, a, b)", tid, aid, bk, project)
        done += n
        if done % (a.batch * 10) == 0 or done == a.tasks:
            print(f"{done}/{a.tasks} tasks, {done / (time.time() - t0):.0f}/s", flush=True)
    for c in conns.values():
        await c.execute("ANALYZE assets; ANALYZE tasks")
        await c.close()
    print(json.dumps({"project": str(project), "lease_seconds": lease, "tasks": a.tasks,
                      "seconds": round(time.time() - t0, 1)}))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", type=int, required=True)
    ap.add_argument("--project", default=C.DEFAULT_PROJECT_ID)
    ap.add_argument("--name", default="stress-default")
    ap.add_argument("--lease-seconds", type=int, default=6)
    ap.add_argument("--batch", type=int, default=20000)
    ap.add_argument("--double-rate", type=float, default=0.10)
    ap.add_argument("--spot-rate", type=float, default=0.10)
    asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    main()
