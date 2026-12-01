"""Tiny in-memory FastAPI stand-in for the Corpus API (openapi.yaml) used to verify the harness.

Not a model of the real system: just enough of behavior.md (leases, idempotency, lease expiry,
double labels with blind comparison, reviews, disputes) that every locust code path is exercised.

    python -m stress.tests.fake_api --port 16810            (ports 16810-16819 ONLY)

Env: FAKE_LEASE_S (default 2), FAKE_LATENCY_MS (0), FAKE_TASKS (5000 seeded label tasks),
     FAKE_DOUBLE_RATE (0.10), FAKE_SPOT_RATE (0.10)
Test helpers: POST /_fake/inject {"fail_next": N, "status": 503}; GET /_fake/state; GET /_fake/ids
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import random
import socket
import sys
import time
import uuid
from datetime import datetime, timezone

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from corpus.common import ids as cids

SCHEMAS = ["bbox", "classify", "segment", "freeform"]
LEASE_S = float(os.environ.get("FAKE_LEASE_S", "2"))
LATENCY = float(os.environ.get("FAKE_LATENCY_MS", "0")) / 1000
DOUBLE_RATE = float(os.environ.get("FAKE_DOUBLE_RATE", "0.10"))
SPOT_RATE = float(os.environ.get("FAKE_SPOT_RATE", "0.10"))
N_SEED = int(os.environ.get("FAKE_TASKS", "5000"))


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def err(status: int, code: str, msg: str = "") -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": msg or code}}, status_code=status)


def validate(schema_id: str, p) -> bool:
    try:
        if schema_id == "bbox":
            return all(set(b) == {"x", "y", "w", "h", "cls"} for b in p["boxes"]) and len(p["boxes"]) > 0
        if schema_id == "classify":
            return isinstance(p["cls"], str)
        if schema_id == "segment":
            return all(set(s) == {"start_ms", "end_ms", "label"} and s["end_ms"] > s["start_ms"]
                       for s in p["segments"])
        if schema_id == "freeform":
            return isinstance(p["text"], str)
    except Exception:
        return False
    return False


class State:
    def __init__(self):
        self.workers: dict[str, dict] = {}
        self.tasks: dict[str, dict] = {}
        self.queue: dict[str, list[str]] = {"label": [], "double_label": [], "review": []}
        self.labels: dict[str, dict] = {}       # label_id -> row
        self.reviews: dict[str, dict] = {}
        self.disputes: dict[str, dict] = {}
        self.idem: dict[tuple, tuple] = {}      # (worker, key) -> (req_hash, status, body)
        self.leased: dict[str, dict] = {}
        self.fail_next = 0
        self.fail_status = 503
        self.counter = 0
        for _ in range(N_SEED):
            self.new_task("label")

    def new_task(self, kind, parent=None, excluded=(), asset=None):
        self.counter += 1
        sha = hashlib.sha256(f"asset{self.counter}".encode()).hexdigest()
        bucket = cids.bucket_of(sha)
        tid = uuid.uuid4()
        ref = cids.task_ref(bucket, tid)
        asset = asset or {"asset_id": str(uuid.UUID(sha[:32])), "media_type": "image",
                          "schema": SCHEMAS[self.counter % 4], "bucket": bucket}
        t = {"task_ref": ref, "kind": kind, "state": "queued", "asset": asset, "parent": parent,
             "excluded": set(excluded), "lease_version": 0, "leased_by": None, "expires": None,
             "label_id": None}
        self.tasks[ref] = t
        self.queue["double_label" if kind == "double_label" else "review" if kind == "review" else "label"].append(ref)
        return t

    def sweep(self):
        now = time.time()
        for ref, t in list(self.leased.items()):
            if t["state"] != "leased":
                self.leased.pop(ref)
            elif t["expires"] < now:
                self.leased.pop(ref)
                t.update(state="queued", leased_by=None, expires=None)
                self.queue["double_label" if t["kind"] == "double_label" else
                           "review" if t["kind"] == "review" else "label"].append(t["task_ref"])


S = State()
app = FastAPI()


@app.middleware("http")
async def mw(request: Request, call_next):
    if request.url.path.startswith("/v1/"):
        if LATENCY:
            await asyncio.sleep(LATENCY)
        if S.fail_next > 0:
            S.fail_next -= 1
            return err(S.fail_status, "UNAVAILABLE", "injected")
    return await call_next(request)


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/readyz")
async def readyz():
    return {"ok": True}


@app.get("/metrics")
async def metrics():
    return JSONResponse({"tasks": len(S.tasks)})


@app.post("/_fake/inject")
async def inject(request: Request):
    d = await request.json()
    S.fail_next, S.fail_status = int(d.get("fail_next", 0)), int(d.get("status", 503))
    return {"ok": True}


@app.post("/_fake/cutoff")
async def cutoff(request: Request):
    """Cut off n standard workers (simulates the ladder): their claims/submits now return 403."""
    n = int((await request.json()).get("n", 1))
    hit = [w for w, r in S.workers.items() if r["status"] == "standard"][:n]
    for w in hit:
        S.workers[w]["status"] = "cut_off"
    return {"cut_off": hit}


@app.get("/_fake/state")
async def state():
    by_state: dict[str, int] = {}
    for t in S.tasks.values():
        by_state[t["state"]] = by_state.get(t["state"], 0) + 1
    return {"labels": len(S.labels), "reviews": len(S.reviews), "disputes": len(S.disputes),
            "tasks_by_state": by_state, "workers": len(S.workers)}


@app.get("/_fake/ids")
async def ids():
    return {"label_ids": list(S.labels), "review_ids": list(S.reviews), "dispute_refs": list(S.disputes)}


@app.get("/v1/admin/routing")
async def routing():
    # Shape is an assumption (openapi leaves it open): see handoff/load-harness.md
    return {"routing_version": 1, "shards": [{"shard_id": "shard-0", "state": "active", "buckets": 4096}],
            "migrations_in_flight": 0}


@app.post("/v1/admin/workers")
async def create_worker(request: Request):
    d = await request.json()
    S.workers.setdefault(d["worker_id"], {"status": d.get("status", "trial")})
    return {"ok": True}


def _worker(request: Request):
    w = request.headers.get("x-worker-id")
    return w, S.workers.get(w or "")


@app.get("/v1/workers/me")
async def me(request: Request):
    w, row = _worker(request)
    if not row:
        return err(403, "WORKER_NOT_ALLOWED")
    return {"worker_id": w, "status": row["status"], "status_version": 1, "flagged": False,
            "trial_passes": 0, "checks_passed": 0, "checks_failed": 0}


@app.post("/v1/tasks/claim")
async def claim(request: Request):
    w, row = _worker(request)
    if not row or row["status"] in ("cut_off", "trial_failed"):
        return err(403, "WORKER_NOT_ALLOWED")
    d = await request.json()
    S.sweep()
    pools = ["review"] if d.get("role") == "reviewer" else ["double_label", "label"]
    held = sum(1 for t in S.leased.values() if t["state"] == "leased" and t["leased_by"] == w)
    if held >= 3:
        return err(429, "TOO_MANY_LEASES")
    for pool in pools:
        q = S.queue[pool]
        for i, ref in enumerate(q):
            t = S.tasks[ref]
            if t["state"] == "queued" and w not in t["excluded"]:
                q.pop(i)
                t["state"], t["leased_by"], t["lease_version"] = "leased", w, t["lease_version"] + 1
                t["expires"] = time.time() + LEASE_S
                S.leased[ref] = t
                under = None
                if t["kind"] == "review":
                    under = S.labels[S.tasks[t["parent"]]["label_id"]]["payload"]
                if len(S.queue["label"]) < 200:  # keep the label queue topped up forever
                    for _ in range(200):
                        S.new_task("label")
                return {"task_ref": ref, "kind": t["kind"], "project_id": d["project_id"],
                        "lease_token": t["lease_version"], "expires_at": iso(t["expires"]),
                        "asset": {k: t["asset"][k] for k in ("asset_id", "media_type")},
                        "schema_id": t["asset"]["schema"], "schema_version": 1,
                        "label_under_review": under}
    return JSONResponse(None, status_code=204)


def _idem_check(w, key, body):
    h = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    hit = S.idem.get((w, key))
    if hit:
        if hit[0] != h:
            return h, err(409, "IDEMPOTENCY_CONFLICT")
        return h, JSONResponse(hit[2], status_code=hit[1], headers={"Idempotent-Replay": "true"})
    return h, None


def _lease_checks(t, w, tok):
    if t is None:
        return err(404, "NOT_FOUND")
    if t["state"] != "leased":
        return err(409, "INVALID_STATE")
    if t["leased_by"] != w or t["lease_version"] != tok:
        return err(409, "LEASE_MISMATCH")
    if t["expires"] < time.time():
        return err(409, "LEASE_EXPIRED")
    return None


def _finish(w, key, h, body, status=200):
    S.idem[(w, key)] = (h, status, body)
    return JSONResponse(body, status_code=status)


@app.post("/v1/tasks/{task_ref}/submit")
async def submit(task_ref: str, request: Request):
    w, row = _worker(request)
    key = request.headers.get("idempotency-key")
    if not row or row["status"] in ("cut_off", "trial_failed"):
        return err(403, "WORKER_NOT_ALLOWED")
    if not key:
        return err(422, "INVALID_PAYLOAD", "missing Idempotency-Key")
    body = await request.json()
    h, early = _idem_check(w, key, {"ref": task_ref, **body})
    if early:
        return early
    t = S.tasks.get(task_ref)
    bad = _lease_checks(t, w, body.get("lease_token"))
    if bad:
        return bad
    if w in t["excluded"]:
        return err(403, "WORKER_NOT_ALLOWED")
    if not validate(t["asset"]["schema"], body.get("payload")):
        return err(422, "INVALID_PAYLOAD")
    label_id = str(uuid.uuid4())
    S.labels[label_id] = {"task_ref": task_ref, "worker": w, "payload": body["payload"]}
    t["label_id"], t["state"] = label_id, "submitted"
    u = int(hashlib.sha256(uuid.UUID(label_id).bytes).hexdigest()[:8], 16) / 2**32
    if t["kind"] == "label":
        if u < DOUBLE_RATE:
            S.new_task("double_label", parent=task_ref, excluded={w}, asset=t["asset"])
            t["state"] = "in_consensus"
        elif u > 1 - SPOT_RATE:
            S.new_task("review", parent=task_ref, excluded={w}, asset=t["asset"])
            t["state"] = "in_review"
        else:
            t["state"] = "approved"
    elif t["kind"] == "double_label":
        parent = S.tasks[t["parent"]]
        agreed = S.labels[parent["label_id"]]["payload"] == body["payload"]
        if agreed:
            parent["state"] = t["state"] = "approved"
        else:
            parent["state"] = t["state"] = "disputed"
            for tk in (parent, t):
                dref = cids.dispute_ref(tk["asset"]["bucket"], uuid.uuid4())
                S.disputes[dref] = {"dispute_ref": dref, "task_ref": tk["task_ref"], "state": "open",
                                    "kind": "consensus_disagreement", "asset_id": tk["asset"]["asset_id"],
                                    "created_at": iso(time.time())}
    t["leased_by"], t["expires"] = None, None
    return _finish(w, key, h, {"label_id": label_id, "task_ref": task_ref, "next_state": t["state"]})


@app.post("/v1/reviews/{task_ref}/decide")
async def decide(task_ref: str, request: Request):
    w, row = _worker(request)
    key = request.headers.get("idempotency-key")
    if not row or row["status"] != "reviewer":
        return err(403, "WORKER_NOT_ALLOWED")
    body = await request.json()
    h, early = _idem_check(w, key, {"ref": task_ref, **body})
    if early:
        return early
    t = S.tasks.get(task_ref)
    bad = _lease_checks(t, w, body.get("lease_token"))
    if bad:
        return bad
    parent = S.tasks[t["parent"]]
    rid = str(uuid.uuid4())
    S.reviews[rid] = {"task_ref": task_ref, "reviewer": w, "decision": body["decision"]}
    t["state"], t["leased_by"], t["expires"] = "approved", None, None
    dref = None
    if body["decision"] == "approve":
        parent["state"] = "approved"
    else:
        parent["state"] = "disputed"
        dref = cids.dispute_ref(parent["asset"]["bucket"], uuid.uuid4())
        S.disputes[dref] = {"dispute_ref": dref, "task_ref": parent["task_ref"], "state": "open",
                            "kind": "review_rejected", "asset_id": parent["asset"]["asset_id"],
                            "created_at": iso(time.time())}
    return _finish(w, key, h, {"review_id": rid, "task_ref": task_ref, "reviewed_task_ref": parent["task_ref"],
                               "reviewed_task_state": parent["state"], "dispute_ref": dref})


@app.post("/v1/tasks/{task_ref}/release")
async def release(task_ref: str, request: Request):
    w, row = _worker(request)
    key = request.headers.get("idempotency-key")
    body = await request.json()
    h, early = _idem_check(w, key, {"ref": task_ref, **body})
    if early:
        return early
    t = S.tasks.get(task_ref)
    bad = _lease_checks(t, w, body.get("lease_token"))
    if bad:
        return bad
    t.update(state="queued", leased_by=None, expires=None)
    S.queue["double_label" if t["kind"] == "double_label" else "review" if t["kind"] == "review"
            else "label"].append(task_ref)
    return _finish(w, key, h, {"task_ref": task_ref, "state": "queued"})


@app.get("/v1/admin/disputes")
async def disputes(limit: int = 50, kind: str | None = None):
    return [d for d in S.disputes.values() if d["state"] == "open" and (not kind or d["kind"] == kind)][:limit]


@app.post("/v1/admin/disputes/{dispute_ref}/resolve")
async def resolve(dispute_ref: str, request: Request):
    w = request.headers.get("x-worker-id")
    key = request.headers.get("idempotency-key")
    body = await request.json()
    h, early = _idem_check(w, key, {"ref": dispute_ref, **body})
    if early:
        return early
    d = S.disputes.get(dispute_ref)
    if not d:
        return err(404, "NOT_FOUND")
    if d["state"] != "open":
        return err(409, "INVALID_STATE")
    d["state"] = "resolved"
    t = S.tasks[d["task_ref"]]
    t["state"] = "approved" if body["resolution"] == "approve" else "rejected"
    return _finish(w, key, h, {"dispute_ref": dispute_ref, "task_ref": d["task_ref"], "task_state": t["state"]})


def free_port(lo=16810, hi=16819) -> int:
    for p in range(lo, hi + 1):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    raise RuntimeError("no free port in 16810-16819")


if __name__ == "__main__":
    import uvicorn
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=0)
    a = ap.parse_args()
    port = a.port or free_port()
    assert 16810 <= port <= 16819, "fake API must stay in 16810-16819"
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
