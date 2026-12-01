"""Experiment F measured from the shard DBs (not the client acks).

    python -m stress.attacks.f_db <run_dir> [--project <uuid>]

Window = [run_meta.started, run_meta.ended]. Over all active shards, for `label` tasks of the project
whose label (label_versions) was created in the window:
  n          = labels submitted
  k          = of those, tasks with a `double_label` child  -> rate k/n with Wilson 95% CI and 3-sigma
  pairs      = consensus_pairs created in the window; agreed / disagreed
  disputed   = disagreed pairs where BOTH tasks have a consensus_disagreement dispute (ref_id = pair_id)
  -> % of disagreements reaching the admin dashboard (must be 100%)
Writes <run_dir>/f_db.json.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
from datetime import datetime, timezone
from pathlib import Path

import asyncpg

from stress import common as C

IDENTITY = "postgresql://corpus:corpus@127.0.0.1:16530/corpus_identity"


def wilson(k, n, z=1.96):
    if n == 0:
        return None
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [round(c - h, 5), round(c + h, 5)]


async def amain(a):
    rd = Path(a.run_dir)
    meta = json.loads((rd / "run_meta.json").read_text())
    t0 = datetime.fromtimestamp(meta["started"], timezone.utc)
    t1 = datetime.fromtimestamp(meta["ended"], timezone.utc)
    import uuid
    project = uuid.UUID(a.project)
    idc = await asyncpg.connect(IDENTITY)
    dsns = [r["dsn"] for r in await idc.fetch("SELECT dsn FROM shards WHERE state='active'")]
    rate = await idc.fetchval("SELECT double_label_rate FROM projects WHERE project_id=$1", project)
    await idc.close()
    tot = dict(n=0, k=0, pairs=0, agreed=0, disagreed=0, disputed_both=0, disputed_any=0)
    for d in dsns:
        c = await asyncpg.connect(d)
        r = await c.fetchrow(
            "SELECT count(*) n, count(*) FILTER (WHERE EXISTS (SELECT 1 FROM tasks d WHERE d.parent_task_id=t.task_id "
            " AND d.kind='double_label')) k FROM tasks t JOIN label_versions lv ON lv.task_id=t.task_id "
            "WHERE t.kind='label' AND t.project_id=$1 AND lv.created_at BETWEEN $2 AND $3", project, t0, t1)
        p = await c.fetchrow(
            "SELECT count(*) pairs, count(*) FILTER (WHERE agreed) agreed, count(*) FILTER (WHERE NOT agreed) disagreed,"
            " count(*) FILTER (WHERE NOT agreed AND (SELECT count(DISTINCT task_id) FROM disputes x WHERE x.ref_id=cp.pair_id"
            "   AND x.kind='consensus_disagreement') = 2) disputed_both,"
            " count(*) FILTER (WHERE NOT agreed AND EXISTS (SELECT 1 FROM disputes x WHERE x.ref_id=cp.pair_id)) disputed_any "
            "FROM consensus_pairs cp JOIN tasks t ON t.task_id=cp.first_task_id "
            "WHERE t.project_id=$1 AND cp.created_at BETWEEN $2 AND $3", project, t0, t1)
        for k2 in ("n", "k"):
            tot[k2] += r[k2]
        for k2 in ("pairs", "agreed", "disagreed", "disputed_both", "disputed_any"):
            tot[k2] += p[k2]
        await c.close()
    n, k = tot["n"], tot["k"]
    out = {"window": [t0.isoformat(), t1.isoformat()], "project": str(project), "configured_rate": rate, **tot,
           "double_label_rate": round(k / n, 5) if n else None, "wilson95": wilson(k, n),
           "three_sigma": round(3 * math.sqrt(rate * (1 - rate) / n), 5) if n else None,
           "agreement_rate": round(tot["agreed"] / tot["pairs"], 4) if tot["pairs"] else None,
           "pct_disagreements_to_admin": round(100 * tot["disputed_both"] / tot["disagreed"], 2) if tot["disagreed"] else None}
    (rd / "f_db.json").write_text(json.dumps(out, indent=2))
    print(json.dumps(out, indent=1))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir")
    ap.add_argument("--project", default=C.DEFAULT_PROJECT_ID)
    asyncio.run(amain(ap.parse_args()))


if __name__ == "__main__":
    main()
