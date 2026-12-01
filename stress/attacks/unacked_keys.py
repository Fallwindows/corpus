"""Applied-but-never-acknowledged writes (breaker check).

    python -m stress.attacks.unacked_keys --since <epoch> --acks <glob> [--acks <glob> ...] --out FILE

Lists idempotency_keys rows (every applied mutation stores one) created after --since whose
(worker_id, key) appears in NO acks file. Those are writes the server applied but the client never
saw a 2xx for (connection died, 500, 502, pod killed …). A same-key retry must then have been
answered with a replay (and acked) — so after a run with client retries this list should only hold
keys whose retries were never sent (retry budget exhausted, deliberate double-submit losers are not
applied). Prints them with created_at so they can be matched against error seconds.
"""
from __future__ import annotations

import argparse
import asyncio
import glob
import json
from datetime import datetime, timezone

import asyncpg

IDENTITY = "postgresql://corpus:corpus@127.0.0.1:16530/corpus_identity"


async def amain(a):
    acked = set()
    for g in a.acks:
        for f in glob.glob(g, recursive=True):
            for ln in open(f):
                try:
                    d = json.loads(ln)
                except Exception:
                    continue
                if d.get("idem_key"):
                    acked.add((str(d.get("worker_id")), d["idem_key"]))
    since = datetime.fromtimestamp(a.since, timezone.utc)
    c = await asyncpg.connect(IDENTITY)
    dsns = {r["shard_id"]: r["dsn"] for r in await c.fetch("SELECT shard_id, dsn FROM shards WHERE state='active'")}
    await c.close()
    rows = []
    total = 0
    for sid, d in dsns.items():
        s = await asyncpg.connect(d)
        cols = {r["column_name"] for r in await s.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_name='idempotency_keys'")}
        ts = "created_at" if "created_at" in cols else None
        q = f"SELECT worker_id, key, bucket{', ' + ts if ts else ''} FROM idempotency_keys" + (f" WHERE {ts} > $1" if ts else "")
        recs = await (s.fetch(q, since) if ts else s.fetch(q))
        total += len(recs)
        for r in recs:
            if (str(r["worker_id"]), r["key"]) not in acked:
                rows.append({"shard": sid, "worker_id": str(r["worker_id"]), "key": r["key"], "bucket": r["bucket"],
                             "created_at": r[ts].isoformat() if ts else None})
        await s.close()
    rows.sort(key=lambda x: x["created_at"] or "")
    out = {"keys_in_window": total, "acked_pairs": len(acked), "unacked_applied": len(rows), "rows": rows}
    open(a.out, "w").write(json.dumps(out, indent=1))
    print(json.dumps({k: v for k, v in out.items() if k != "rows"}))
    for r in rows[:60]:
        print(r)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", type=float, required=True)
    ap.add_argument("--acks", action="append", required=True)
    ap.add_argument("--out", required=True)
    asyncio.run(amain(ap.parse_args()))


if __name__ == "__main__":
    main()
