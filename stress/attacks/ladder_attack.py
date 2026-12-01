"""Cut-off during a rebalance (breaker attack; product code untouched).

    python -m stress.attacks.ladder_attack --run-dir DIR [--base-url ...] [--labels 40] [--churn]

Drives one labeler W through standard -> probation -> cut_off purely via the API while (with
--churn) a background loop keeps moving the buckets that hold W's work between shards with the
real rebalancer (`python -m corpus.rebalancer move <bucket> <shard>`; one process per move, and
every 3rd move process is SIGKILLed mid-flight and then re-driven to completion).

Projects (created here): P_plain (spot 0, double 0: W's labels are approved directly) and
P_check (spot 1.0: every label reviewed). Flow:
 1. W submits --labels labels in P_plain (approved, paid).
 2. W submits 1 label in P_check -> review task; reviewer R1 rejects -> dispute; admin rejects
    -> check failure -> W on probation -> probation saga queues rechecks of W's approved labels.
 3. Reviewers claim recheck tasks (P_plain, role reviewer): reject ONE, approve the rest; admin
    rejects the recheck dispute -> additional bad -> cut_off -> cut-off saga rechecks everything again.
 4. Reviewers drain all recheck tasks (approve), admin resolves remaining disputes (approve).
Then waits for the sagas to finish and writes DIR/ladder_attack.json. The checker (I8 ladder
replay, I4, I5, I6, I10, I11) is the judge.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import asyncpg
import httpx

from stress import common as C
from stress.attacks.api_attacks import Ctx, good_body, wid
from stress.attacks.backlog import ensure_project

IDENTITY = "postgresql://corpus:corpus@127.0.0.1:16530/corpus_identity"
REPO = Path(__file__).resolve().parents[2]


async def bulk_tasks(project: uuid.UUID, n: int) -> None:
    subprocess.run([sys.executable, "-m", "stress.attacks.backlog", "--tasks", str(n), "--project", str(project),
                    "--name", f"ladder-{project.hex[:6]}"], check=True, cwd=REPO,
                   env=dict(os.environ, PYTHONPATH=str(REPO)), capture_output=True)


async def status_of(w: str) -> tuple[str, int]:
    c = await asyncpg.connect(IDENTITY)
    try:
        r = await c.fetchrow("SELECT status, status_version FROM workers WHERE worker_id=$1", uuid.UUID(w))
        return r["status"], r["status_version"]
    finally:
        await c.close()


async def churn(stop: asyncio.Event, buckets: list[int], log: list) -> None:
    """Move W's buckets around between shards; SIGKILL every 3rd mover mid-flight, then re-drive."""
    env = dict(os.environ, PYTHONPATH=str(REPO))
    i = 0
    while not stop.is_set():
        c = await asyncpg.connect(IDENTITY)
        shards = [r["shard_id"] for r in await c.fetch("SELECT shard_id FROM shards WHERE state='active' ORDER BY 1")]
        b = random.choice(buckets)
        cur = await c.fetchval("SELECT shard_id FROM bucket_shard_map WHERE bucket=$1", b)
        await c.close()
        tgt = random.choice([s for s in shards if s != cur] or shards)
        if tgt == cur:
            await asyncio.sleep(1)
            continue
        i += 1
        t0 = time.time()
        p = await asyncio.create_subprocess_exec(sys.executable, "-m", "corpus.rebalancer", "move", str(b), tgt,
                                                 cwd=REPO, env=env, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.STDOUT)
        killed = False
        if i % 3 == 0:
            await asyncio.sleep(random.uniform(0.05, 0.6))
            if p.returncode is None:
                p.send_signal(signal.SIGKILL)
                killed = True
        out, _ = await p.communicate()
        rec = {"n": i, "bucket": b, "from": cur, "to": tgt, "killed": killed, "rc": p.returncode,
               "s": round(time.time() - t0, 2), "out": out.decode(errors="replace")[-300:]}
        if killed:   # re-drive to completion (resume from the persisted phase)
            p2 = await asyncio.create_subprocess_exec(sys.executable, "-m", "corpus.rebalancer", "move", str(b), tgt,
                                                      cwd=REPO, env=env, stdout=asyncio.subprocess.PIPE,
                                                      stderr=asyncio.subprocess.STDOUT)
            out2, _ = await p2.communicate()
            rec["redrive_rc"] = p2.returncode
            rec["redrive_out"] = out2.decode(errors="replace")[-300:]
        log.append(rec)
        await asyncio.sleep(0.2)


async def amain(a) -> None:
    cx = Ctx(a)
    cl = cx.cl
    p_plain = uuid.uuid5(uuid.NAMESPACE_DNS, f"breaker-ladder-plain-{a.tag}")
    p_check = uuid.uuid5(uuid.NAMESPACE_DNS, f"breaker-ladder-check-{a.tag}")
    idc = await asyncpg.connect(IDENTITY)
    for p, spot in ((p_plain, 0.0), (p_check, 1.0)):
        await ensure_project(idc, p, 120, f"ladder-{a.tag}-{spot}", 0.0, spot)
    await idc.close()
    await bulk_tasks(p_plain, a.labels + 20)
    await bulk_tasks(p_check, 20)
    W = wid(f"ladder-W-{a.tag}")
    revs = [wid(f"ladder-R-{a.tag}", i) for i in range(4)]
    adm = wid(f"ladder-admin-{a.tag}")
    await cx.mkworker(W, "standard")
    for r in revs:
        await cx.mkworker(r, "reviewer")
    await cx.mkworker(adm, "standard")
    timeline = []

    def tl(msg):
        timeline.append((round(time.time(), 2), msg))
        print(msg, flush=True)

    # 1. W's approved work
    buckets = []
    for _ in range(a.labels):
        r = await cx.claim(W, str(p_plain))
        if r.status_code != 200:
            break
        l = r.json()
        buckets.append(int(l["task_ref"][1:4], 16))
        r2 = await cx.post(f"/v1/tasks/{l['task_ref']}/submit", W, key=uuid.uuid4().hex, body=good_body(l), lease=l)
        assert r2.status_code == 200, r2.text
    tl(f"W submitted {len(buckets)} labels; status={await status_of(W)}")

    stop = asyncio.Event()
    churn_log: list = []
    ct = asyncio.create_task(churn(stop, buckets, churn_log)) if a.churn else None

    async def review_once(project, decision_fn, kinds=("review", "recheck")):
        for rv in revs:
            r = await cx.claim(rv, str(project), "reviewer")
            if r.status_code == 200:
                l = r.json()
                if l["kind"] not in kinds:
                    b = good_body(l)
                    await cx.post(f"/v1/tasks/{l['task_ref']}/submit", rv, key=uuid.uuid4().hex, body=b, lease=l)
                    return "label"
                d = decision_fn(l)
                r2 = await cx.post(f"/v1/reviews/{l['task_ref']}/decide", rv, key=uuid.uuid4().hex,
                                   body={"lease_token": l["lease_token"], "decision": d, "reason": "ladder"},
                                   lease=l, kind="review")
                return f"{l['kind']}:{d}:{r2.status_code}"
        return None

    async def open_disputes_of_W():
        """Open disputes on W's tasks, read from the shards (the API list is capped at 1000, oldest first)."""
        c = await asyncpg.connect(IDENTITY)
        dsns = [r["dsn"] for r in await c.fetch("SELECT dsn FROM shards WHERE state='active'")]
        await c.close()
        out = []
        for dsn in dsns:
            s_ = await asyncpg.connect(dsn)
            for r in await s_.fetch(
                    "SELECT d.dispute_id, d.bucket, d.kind, d.task_id, t.bucket tb FROM disputes d JOIN tasks t ON t.task_id=d.task_id "
                    "JOIN owned_buckets ob ON ob.bucket=d.bucket AND ob.state='active' "
                    "WHERE d.state='open' AND (EXISTS (SELECT 1 FROM label_versions lv WHERE lv.task_id=d.task_id AND lv.worker_id=$1) "
                    "  OR EXISTS (SELECT 1 FROM tasks p JOIN label_versions lv ON lv.task_id=p.task_id WHERE p.task_id=t.parent_task_id AND lv.worker_id=$1))",
                    uuid.UUID(W)):
                out.append({"dispute_ref": f"d{r['bucket']:03x}{r['dispute_id'].hex}", "kind": r["kind"],
                            "task_ref": f"t{r['tb']:03x}{r['task_id'].hex}", "state": "open"})
            await s_.close()
        return out

    async def admin_resolve(decide):
        n = 0
        for d in await open_disputes_of_W():
            if d.get("state", "open") != "open":
                continue
            res = decide(d)
            if res is None:
                continue
            r2 = await cx.post(f"/v1/admin/disputes/{d['dispute_ref']}/resolve", adm, key=uuid.uuid4().hex,
                               body={"resolution": res, "note": "ladder"}, headers={"X-Admin": "1"},
                               lease={"task_ref": d.get("task_ref")}, kind="resolve")
            n += r2.status_code == 200
        return n

    # 2. the first confirmed failure
    r = await cx.claim(W, str(p_check))
    l = r.json()
    r2 = await cx.post(f"/v1/tasks/{l['task_ref']}/submit", W, key=uuid.uuid4().hex, body=good_body(l), lease=l)
    first_ref = l["task_ref"]
    tl(f"W check label -> {r2.json().get('next_state')}")
    for _ in range(100):
        if await review_once(p_check, lambda l: "reject"):
            break
        await asyncio.sleep(0.3)
    for _ in range(100):
        if await admin_resolve(lambda d: "reject" if d.get("task_ref") == first_ref else None):
            break
        await asyncio.sleep(0.5)
    for _ in range(120):
        st = await status_of(W)
        if st[0] == "probation":
            break
        await asyncio.sleep(0.5)
    tl(f"after first failure: {await status_of(W)}")

    # 3. probation rechecks: reject one, approve the rest; admin rejects that recheck dispute
    rejected = {"done": False}

    def dec(l):
        if l["kind"] == "recheck" and not rejected["done"]:
            rejected["done"] = True
            return "reject"
        return "approve"
    t_end = time.time() + a.timeout
    cut = False
    while time.time() < t_end:
        got = await review_once(p_plain, dec)
        await admin_resolve(lambda d: "reject" if d.get("kind") == "recheck_failed" else "approve")
        st = await status_of(W)
        if st[0] == "cut_off" and not cut:
            cut = True
            tl(f"W cut off: {st}")
        if got is None:
            await asyncio.sleep(0.5)
            c = await asyncpg.connect(IDENTITY)
            running = await c.fetchval("SELECT count(*) FROM sagas WHERE worker_id=$1 AND state <> 'done'", uuid.UUID(W))
            await c.close()
            if cut and running == 0:
                break
    stop.set()
    if ct:
        await ct
    c = await asyncpg.connect(IDENTITY)
    sagas = [dict(r) for r in await c.fetch("SELECT kind, state, queued, passed, failed FROM sagas WHERE worker_id=$1",
                                            uuid.UUID(W))]
    await c.close()
    tl(f"final status {await status_of(W)} sagas={sagas}")
    cx.dump("ladder_attack", {"worker": W, "timeline": timeline, "sagas": sagas, "moves": len(churn_log),
                              "moves_killed": sum(1 for x in churn_log if x["killed"]),
                              "move_failures": [x for x in churn_log if (x["rc"] not in (0,) and not x["killed"])
                                                or x.get("redrive_rc") not in (None, 0)][:20],
                              "churn": churn_log[:200]})
    await cl.aclose()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-dir", required=True)
    ap.add_argument("--base-url", default="http://127.0.0.1:16880")
    ap.add_argument("--labels", type=int, default=40)
    ap.add_argument("--churn", action="store_true")
    ap.add_argument("--timeout", type=float, default=600)
    ap.add_argument("--tag", default="1")
    a = ap.parse_args()
    # Ctx expects these attrs
    a.project = C.DEFAULT_PROJECT_ID
    asyncio.run(amain(a))


if __name__ == "__main__":
    main()
