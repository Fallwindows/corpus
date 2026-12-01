"""Breaker API attacks (stress/attacks; product code untouched).

    python -m stress.attacks.api_attacks <attack> --run-dir DIR [--base-url http://127.0.0.1:16880] [opts]

Attacks (each writes DIR/acks.jsonl in the load-harness format so the invariant checker's I1/I2/I3
see every 2xx, plus DIR/<attack>.json with the outcome table):
  poison        malformed / huge / deeply nested / NUL / lone-surrogate / bad-header requests against a
                live lease. Expect 4xx (never 5xx, never 2xx for invalid input); the lease still works.
  dupflood      N concurrent submits on ONE lease: same key+body, same key different body, distinct keys.
                Exactly one effect; all same-key 2xx bodies identical.
  idemcross     one worker reuses ONE Idempotency-Key across many tasks/buckets (decisions #16: keys are
                per (worker,bucket)). Records outcome per pair (same bucket => 409 expected).
  lease-edge    submit at expires_at + d, d in [-span, +span], while a thief worker claims continuously
                (and the sweeper runs). Records accept/reject vs d; checker extra X-late-label + I3 judge.
  empty-storm   C concurrent claimers on a project with NO tasks for T s + a canary on --canary-project.
  resolve-storm build K disputes (project with double_label_rate=1 + disagreeing blind label), then
                M concurrent resolves per dispute by several admins (distinct keys, random decision).
  slowloris     hold S half-open HTTP connections to the ingress, trickling header bytes, while a
                canary measures claim/submit latency/errors.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import random
import socket
import statistics
import time
import uuid
from datetime import datetime
from pathlib import Path

import httpx

from stress import common as C

NS = uuid.UUID("b4ea6e40-0000-4000-8000-00000000b4ea")


def wid(name: str, i: int = 0) -> str:
    return str(uuid.uuid5(NS, f"{name}/{i}"))


class Ctx:
    def __init__(self, a):
        self.a = a
        self.rd = Path(a.run_dir)
        self.rd.mkdir(parents=True, exist_ok=True)
        self.acks = C.AckLog(self.rd / "acks.jsonl")
        self.cl = httpx.AsyncClient(base_url=a.base_url, timeout=60,
                                    limits=httpx.Limits(max_connections=2000, max_keepalive_connections=500))
        self.codes: dict[str, int] = {}

    def count(self, k: str):
        self.codes[k] = self.codes.get(k, 0) + 1

    async def mkworker(self, w: str, status: str = "standard") -> None:
        r = await self.cl.post("/v1/admin/workers", headers={"X-Admin": "1", "X-Worker-Id": C.admin_uuid()},
                               json={"worker_id": w, "display_name": f"breaker-{w[:8]}", "country": "US",
                                     "status": status})
        r.raise_for_status()

    async def claim(self, w: str, project: str, role: str = "labeler"):
        r = await self.cl.post("/v1/tasks/claim", headers={"X-Worker-Id": w},
                               json={"project_id": project, "role": role})
        return r

    def ack(self, kind, r: httpx.Response, lease, w, key, **extra):
        try:
            b = r.json()
        except Exception:
            b = {}
        b = b if isinstance(b, dict) else {}
        self.acks.write(kind=kind, task_ref=b.get("task_ref") or (lease or {}).get("task_ref"),
                        task_kind=(lease or {}).get("kind"), worker_id=w, idem_key=key,
                        lease_token=(lease or {}).get("lease_token"), http_status=r.status_code,
                        label_id=b.get("label_id"), review_id=b.get("review_id"), dispute_ref=b.get("dispute_ref"),
                        next_state=b.get("next_state") or b.get("reviewed_task_state") or b.get("task_state"),
                        response_hash=C.canonical_hash(b) if b else None,
                        replay_header=r.headers.get("Idempotent-Replay", "").lower() == "true",
                        is_retry=extra.pop("is_retry", False), attempt=1, pid=os.getpid(), **extra)

    async def post(self, path, w, key=None, body=None, raw=None, headers=None, lease=None, kind="submit", **extra):
        h = {"X-Worker-Id": w}
        if key is not None:
            h["Idempotency-Key"] = key
        if headers:
            h.update(headers)
        if raw is not None:
            h["Content-Type"] = "application/json"
            r = await self.cl.post(path, headers=h, content=raw)
        else:
            r = await self.cl.post(path, headers=h, json=body)
        if 200 <= r.status_code < 300 and kind:
            self.ack(kind, r, lease, w, key, **extra)
        return r

    def dump(self, name, obj):
        (self.rd / f"{name}.json").write_text(json.dumps(obj, indent=2, default=str))
        print(json.dumps(obj, default=str)[:4000])


def good_body(lease):
    return {"lease_token": lease["lease_token"], "schema_id": lease["schema_id"],
            "schema_version": lease["schema_version"],
            "payload": C.make_payload(lease["schema_id"], lease["asset"]["asset_id"])}


def err_code(r):
    try:
        return (r.json().get("error") or {}).get("code")
    except Exception:
        return None


# ---------------------------------------------------------------- poison
async def poison(cx: Ctx):
    a = cx.a
    w = wid("poison")
    await cx.mkworker(w)
    out = []
    r = await cx.claim(w, a.project)
    assert r.status_code == 200, r.text
    lease = r.json()
    ref = lease["task_ref"]
    tok = lease["lease_token"]
    sub = f"/v1/tasks/{ref}/submit"
    base = good_body(lease)

    def nest(n):
        s = "1"
        for _ in range(n):
            s = "[" + s + "]"
        return s

    cases = [
        ("huge_payload_8MB", None, json.dumps(dict(base, payload={"boxes": [{"x": 1, "y": 1, "w": 1, "h": 1, "cls": "x" * 100}] * 60000})).encode()),
        ("deep_nest_20000", None, ('{"lease_token":%d,"schema_id":"bbox","schema_version":1,"payload":{"boxes":[],"z":%s}}' % (tok, nest(20000))).encode()),
        ("deep_nest_100k_top", None, nest(100000).encode()),
        ("nul_in_string", dict(base, payload={"boxes": [{"x": 1, "y": 1, "w": 5, "h": 5, "cls": "a\u0000b"}]}), None),
        ("nul_in_key", dict(base, payload={"boxes": [], "k\u0000": 1}), None),
        ("lone_surrogate", None, ('{"lease_token":%d,"schema_id":"bbox","schema_version":1,"payload":{"boxes":[{"x":1,"y":1,"w":5,"h":5,"cls":"\\ud800"}]}}' % tok).encode()),
        ("invalid_utf8", None, b'{"lease_token":%d,"schema_id":"bbox","schema_version":1,"payload":{"boxes":[{"x":1,"y":1,"w":5,"h":5,"cls":"\xff\xfe"}]}}' % tok),
        ("nan", None, ('{"lease_token":%d,"schema_id":"bbox","schema_version":1,"payload":{"boxes":[{"x":NaN,"y":1,"w":5,"h":5,"cls":"a"}]}}' % tok).encode()),
        ("bigint", dict(base, payload={"boxes": [{"x": 10**40, "y": 1, "w": 5, "h": 5, "cls": "a"}]}), None),
        ("token_bigint", dict(base, lease_token=10**30), None),
        ("token_negative", dict(base, lease_token=-1), None),
        ("token_float", dict(base, lease_token=tok + 0.5), None),
        ("schema_unknown", dict(base, schema_id="nope"), None),
        ("schema_version_999", dict(base, schema_version=999), None),
        ("schema_version_huge", dict(base, schema_version=2**63), None),
        ("payload_not_object", dict(base, payload=[1, 2]), None),
        ("payload_null", dict(base, payload=None), None),
        ("boxes_negative", dict(base, payload={"boxes": [{"x": -5, "y": -5, "w": -1, "h": 0, "cls": "a"}]}), None),
        ("empty_body", None, b""),
        ("not_json", None, b"lease_token=1"),
        ("dup_keys", None, ('{"lease_token":%d,"lease_token":%d,"schema_id":"bbox","schema_version":1,"payload":{"boxes":[]}}' % (tok + 7, tok)).encode()),
        ("token_string", dict(base, lease_token=str(tok)), None),
    ]
    for name, body, raw in cases:
        try:
            r = await cx.post(sub, w, key=uuid.uuid4().hex, body=body, raw=raw, lease=lease)
            out.append({"case": name, "status": r.status_code, "code": err_code(r), "replay": r.headers.get("Idempotent-Replay")})
        except Exception as e:
            out.append({"case": name, "status": "EXC", "code": repr(e)[:200]})
    # header attacks
    hcases = [
        ("idem_key_10KB", {"Idempotency-Key": "k" * 10240}),
        ("idem_key_nul", {"Idempotency-Key": "a\x00b"}),
        ("idem_key_unicode", {"Idempotency-Key": "ключ-🔑"}),
        ("idem_key_empty", {"Idempotency-Key": ""}),
        ("worker_bad_uuid", {"X-Worker-Id": "not-a-uuid"}),
        ("worker_nil_uuid", {"X-Worker-Id": "00000000-0000-0000-0000-000000000000"}),
        ("worker_other", {"X-Worker-Id": wid("stranger")}),
    ]
    for name, h in hcases:
        hh = {"X-Worker-Id": w, "Idempotency-Key": uuid.uuid4().hex}
        hh.update(h)
        try:
            r = await cx.cl.post(sub, headers={k: v for k, v in hh.items()}, json=base)
            if 200 <= r.status_code < 300:
                cx.ack("submit", r, lease, hh.get("X-Worker-Id"), hh.get("Idempotency-Key"))
            out.append({"case": name, "status": r.status_code, "code": err_code(r)})
        except Exception as e:
            out.append({"case": name, "status": "EXC", "code": repr(e)[:200]})
    for name, path in [("ref_upper", sub.replace(ref, ref.upper())), ("ref_long", sub.replace(ref, ref + "0" * 5000)),
                       ("ref_traversal", f"/v1/tasks/..%2F..%2Fadmin/submit"), ("ref_bad_bucket", sub.replace(ref, "tfff" + ref[4:])),
                       ("dispute_ref_garbage", "/v1/admin/disputes/d" + "z" * 35 + "/resolve")]:
        try:
            r = await cx.cl.post(path, headers={"X-Worker-Id": w, "Idempotency-Key": uuid.uuid4().hex, "X-Admin": "1"},
                                 json=base if "submit" in path else {"resolution": "approve", "note": "x"})
            out.append({"case": name, "status": r.status_code, "code": err_code(r)})
        except Exception as e:
            out.append({"case": name, "status": "EXC", "code": repr(e)[:200]})
    # claim with poison
    for name, body in [("claim_role_bad", {"project_id": a.project, "role": "god"}),
                       ("claim_project_missing", {"project_id": str(uuid.uuid4()), "role": "labeler"}),
                       ("claim_project_garbage", {"project_id": "x", "role": "labeler"})]:
        r = await cx.cl.post("/v1/tasks/claim", headers={"X-Worker-Id": w}, json=body)
        out.append({"case": name, "status": r.status_code, "code": err_code(r)})
    # finally the lease must still be usable (if not expired)
    r = await cx.post(sub, w, key=uuid.uuid4().hex, body=base, lease=lease)
    out.append({"case": "valid_after_poison", "status": r.status_code, "code": err_code(r)})
    bad = [o for o in out if o["status"] == "EXC" or (isinstance(o["status"], int) and o["status"] >= 500)
           or (o["case"] not in ("valid_after_poison",) and isinstance(o["status"], int) and 200 <= o["status"] < 300)]
    cx.dump("poison", {"cases": out, "suspicious": bad})


# ---------------------------------------------------------------- dupflood
async def dupflood(cx: Ctx):
    a = cx.a
    res = {"rounds": 0, "violations": []}
    ws = [wid("dup", i) for i in range(a.rounds)]
    await asyncio.gather(*(cx.mkworker(w) for w in ws))
    for i, w in enumerate(ws):
        r = await cx.claim(w, a.project)
        if r.status_code != 200:
            continue
        lease = r.json()
        sub = f"/v1/tasks/{lease['task_ref']}/submit"
        body = good_body(lease)
        mode = i % 3
        k = uuid.uuid4().hex
        if mode == 0:     # same key same body
            jobs = [cx.post(sub, w, key=k, body=body, lease=lease, deliberate="double", group=k[:12]) for _ in range(a.n)]
        elif mode == 1:   # same key, different bodies (half disagree)
            b2 = dict(body, payload=C.make_payload("bbox", lease["asset"]["asset_id"], True))
            jobs = [cx.post(sub, w, key=k, body=(body if j % 2 else b2), lease=lease, deliberate="double", group=k[:12]) for j in range(a.n)]
        else:             # distinct keys
            jobs = [cx.post(sub, w, key=uuid.uuid4().hex, body=body, lease=lease, deliberate="double", group=k[:12]) for _ in range(a.n)]
        rs = await asyncio.gather(*jobs, return_exceptions=True)
        st = [x.status_code if isinstance(x, httpx.Response) else "EXC" for x in rs]
        ok = [x for x in rs if isinstance(x, httpx.Response) and x.status_code == 200]
        hashes = {C.canonical_hash(x.json()) for x in ok}
        codes = {}
        for x in rs:
            c = (x.status_code, err_code(x)) if isinstance(x, httpx.Response) else ("EXC", repr(x)[:80])
            codes[str(c)] = codes.get(str(c), 0) + 1
        res["rounds"] += 1
        if mode in (0, 1) and len(hashes) > 1:
            res["violations"].append({"round": i, "mode": mode, "msg": "same key returned different bodies", "codes": codes})
        if mode == 2 and len(ok) != 1:
            res["violations"].append({"round": i, "mode": mode, "msg": f"{len(ok)} winners", "codes": codes})
        if any(s == "EXC" or (isinstance(s, int) and s >= 500) for s in st):
            res["violations"].append({"round": i, "mode": mode, "msg": "5xx/exception", "codes": codes})
        res.setdefault("codes_by_mode", {}).setdefault(str(mode), {})
        for kk, v in codes.items():
            res["codes_by_mode"][str(mode)][kk] = res["codes_by_mode"][str(mode)].get(kk, 0) + v
    cx.dump("dupflood", res)


# ---------------------------------------------------------------- idemcross
async def idemcross(cx: Ctx):
    a = cx.a
    w = wid("idemcross")
    await cx.mkworker(w)
    key = "breaker-shared-key"
    rows = []
    seen_buckets: dict[int, int] = {}
    for i in range(a.rounds):
        r = await cx.claim(w, a.project)
        if r.status_code != 200:
            await asyncio.sleep(0.2)
            continue
        lease = r.json()
        b = int(lease["task_ref"][1:4], 16)
        r2 = await cx.post(f"/v1/tasks/{lease['task_ref']}/submit", w, key=key, body=good_body(lease), lease=lease)
        rows.append({"bucket": b, "status": r2.status_code, "code": err_code(r2),
                     "replay": r2.headers.get("Idempotent-Replay"), "bucket_seen_before": b in seen_buckets})
        seen_buckets[b] = seen_buckets.get(b, 0) + 1
        if r2.status_code != 200:   # release so the task returns to the queue
            await cx.post(f"/v1/tasks/{lease['task_ref']}/release", w, key=uuid.uuid4().hex,
                          body={"lease_token": lease["lease_token"]}, lease=lease, kind="release")
    summ = {}
    for x in rows:
        k = f"{x['status']}/{x['code']}/seen={x['bucket_seen_before']}"
        summ[k] = summ.get(k, 0) + 1
    cx.dump("idemcross", {"rows": rows[:200], "summary": summ})


# ---------------------------------------------------------------- lease-edge
async def lease_edge(cx: Ctx):
    a = cx.a
    owner = wid("edge-owner")
    thieves = [wid("edge-thief", i) for i in range(4)]
    for w in [owner] + thieves:
        await cx.mkworker(w)
    stop = asyncio.Event()
    stolen: list = []

    async def thief(w):
        while not stop.is_set():
            r = await cx.claim(w, a.project)
            if r.status_code == 200:
                l = r.json()
                stolen.append((time.time(), l["task_ref"], l["lease_token"]))
                # hold it: submit near the end so the owner never sees a free slot
                await asyncio.sleep(random.random() * 0.3)
                await cx.post(f"/v1/tasks/{l['task_ref']}/submit", w, key=uuid.uuid4().hex, body=good_body(l), lease=l)
            else:
                await asyncio.sleep(0.01)

    ths = [asyncio.create_task(thief(w)) for w in thieves] if a.thieves else []
    rows = []
    for i in range(a.rounds):
        r = await cx.claim(owner, a.project)
        if r.status_code != 200:
            await asyncio.sleep(0.05)
            continue
        lease = r.json()
        exp = datetime.fromisoformat(lease["expires_at"].replace("Z", "+00:00")).timestamp()
        d = random.uniform(-a.span, a.span)
        await asyncio.sleep(max(0.0, exp + d - time.time()))
        t_send = time.time()
        r2 = await cx.post(f"/v1/tasks/{lease['task_ref']}/submit", owner, key=uuid.uuid4().hex,
                           body=good_body(lease), lease=lease, deliberate=("late" if d > 0 else None))
        rows.append({"d": round(d, 4), "sent_minus_exp": round(t_send - exp, 4), "status": r2.status_code,
                     "code": err_code(r2), "rtt": round(time.time() - t_send, 4)})
    stop.set()
    for t in ths:
        t.cancel()
    acc_late = [x for x in rows if x["status"] == 200 and x["sent_minus_exp"] > 0.05]
    rej_early = [x for x in rows if x["status"] != 200 and x["sent_minus_exp"] + x["rtt"] < -0.05]
    bins = {}
    for x in rows:
        k = round(x["sent_minus_exp"] / 0.02) * 0.02
        bins.setdefault(f"{k:+.2f}", {}).setdefault(f"{x['status']}/{x['code']}", 0)
        bins[f"{k:+.2f}"][f"{x['status']}/{x['code']}"] += 1
    cx.dump("lease_edge", {"rounds": len(rows), "accepted_clearly_late(client clock >50ms after expiry)": acc_late[:50],
                           "n_acc_late": len(acc_late), "rejected_clearly_early": rej_early[:50], "n_rej_early": len(rej_early),
                           "by_offset": dict(sorted(bins.items())), "thief_claims": len(stolen)})


# ---------------------------------------------------------------- empty claim storm
async def canary(cx: Ctx, project: str, stop: asyncio.Event, lat: list, errs: dict):
    w = wid("canary")
    await cx.mkworker(w)
    while not stop.is_set():
        t = time.perf_counter()
        try:
            r = await cx.claim(w, project)
            if r.status_code == 200:
                l = r.json()
                r = await cx.post(f"/v1/tasks/{l['task_ref']}/submit", w, key=uuid.uuid4().hex, body=good_body(l), lease=l)
            code = str(r.status_code)
        except Exception as e:
            code = type(e).__name__
        lat.append((time.perf_counter() - t) * 1000)
        if code not in ("200", "204"):
            errs[code] = errs.get(code, 0) + 1
        await asyncio.sleep(0.05)


def pct(xs, q):
    if not xs:
        return None
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(q * len(xs)))], 1)


async def empty_storm(cx: Ctx):
    a = cx.a
    ws = [wid("empty", i) for i in range(a.n)]
    await asyncio.gather(*(cx.mkworker(w) for w in ws))
    clat0, cerr0 = [], {}
    stop = asyncio.Event()
    ct = asyncio.create_task(canary(cx, a.canary_project, stop, clat0, cerr0))
    await asyncio.sleep(10)
    stop.set()
    await ct
    stop = asyncio.Event()
    lat, codes = [], {}

    async def one(w):
        while not stop.is_set():
            t = time.perf_counter()
            try:
                r = await cx.claim(w, a.project)
                c = str(r.status_code)
            except Exception as e:
                c = type(e).__name__
            lat.append((time.perf_counter() - t) * 1000)
            codes[c] = codes.get(c, 0) + 1

    clat, cerr = [], {}
    ts = [asyncio.create_task(one(w)) for w in ws] + [asyncio.create_task(canary(cx, a.canary_project, stop, clat, cerr))]
    await asyncio.sleep(a.seconds)
    stop.set()
    await asyncio.gather(*ts, return_exceptions=True)
    cx.dump("empty_storm", {"claimers": a.n, "seconds": a.seconds, "claims": len(lat), "claims_per_s": round(len(lat) / a.seconds, 1),
                            "codes": codes, "p50": pct(lat, .5), "p99": pct(lat, .99),
                            "canary_before": {"n": len(clat0), "p50": pct(clat0, .5), "p99": pct(clat0, .99), "errs": cerr0},
                            "canary_during": {"n": len(clat), "p50": pct(clat, .5), "p99": pct(clat, .99), "errs": cerr}})


# ---------------------------------------------------------------- resolve storm
async def resolve_storm(cx: Ctx):
    a = cx.a
    l1 = [wid("rs-lab", i) for i in range(a.disputes)]
    l2 = [wid("rs-dbl", i) for i in range(a.disputes)]
    admins = [wid("rs-admin", i) for i in range(5)]
    await asyncio.gather(*(cx.mkworker(w) for w in l1 + l2 + admins))
    disputes = []
    for i in range(a.disputes):
        r = await cx.claim(l1[i], a.project)
        if r.status_code != 200:
            continue
        lz = r.json()
        r = await cx.post(f"/v1/tasks/{lz['task_ref']}/submit", l1[i], key=uuid.uuid4().hex, body=good_body(lz), lease=lz)
        if r.status_code != 200 or r.json().get("next_state") != "in_consensus":
            continue
        for _ in range(50):
            r = await cx.claim(l2[i], a.project)
            if r.status_code == 200:
                break
        if r.status_code != 200:
            continue
        ld = r.json()
        if ld["kind"] != "double_label":
            # a fresh label task: submit and drop it
            await cx.post(f"/v1/tasks/{ld['task_ref']}/submit", l2[i], key=uuid.uuid4().hex, body=good_body(ld), lease=ld)
            continue
        b = good_body(ld)
        b["payload"] = C.make_payload("bbox", ld["asset"]["asset_id"], True)
        r = await cx.post(f"/v1/tasks/{ld['task_ref']}/submit", l2[i], key=uuid.uuid4().hex, body=b, lease=ld)
        if r.status_code == 200:
            disputes.append((lz["task_ref"], ld["task_ref"]))
    await asyncio.sleep(1)
    r = await cx.cl.get("/v1/admin/disputes", headers={"X-Admin": "1", "X-Worker-Id": admins[0]}, params={"limit": 1000})
    open_d = [d for d in r.json() if d.get("task_ref") in {x for p in disputes for x in p}]
    stats = {"pairs": len(disputes), "open_disputes": len(open_d), "winners_hist": {}, "codes": {}, "violations": []}

    async def resolve(d, adm, key, decision):
        return await cx.post(f"/v1/admin/disputes/{d['dispute_ref']}/resolve", adm, key=key,
                             body={"resolution": decision, "note": "storm"}, headers={"X-Admin": "1"},
                             lease={"task_ref": d["task_ref"]}, kind="resolve")

    for d in open_d:
        jobs = []
        shared_key = uuid.uuid4().hex
        for j in range(a.n):
            adm = admins[j % len(admins)]
            if j < 3:     # the same admin retrying the same key
                jobs.append(resolve(d, admins[0], shared_key, "approve"))
            else:
                jobs.append(resolve(d, adm, uuid.uuid4().hex, random.choice(["approve", "reject"])))
        rs = await asyncio.gather(*jobs, return_exceptions=True)
        ok = [x for x in rs if isinstance(x, httpx.Response) and x.status_code == 200]
        okk = {(x.request.headers.get("Idempotency-Key"), x.request.headers.get("X-Worker-Id")) for x in ok}
        stats["winners_hist"][str(len(okk))] = stats["winners_hist"].get(str(len(okk)), 0) + 1
        for x in rs:
            c = f"{x.status_code}/{err_code(x)}" if isinstance(x, httpx.Response) else f"EXC/{type(x).__name__}"
            stats["codes"][c] = stats["codes"].get(c, 0) + 1
        if len(okk) > 1:
            stats["violations"].append({"dispute": d["dispute_ref"], "distinct_winning_keys": len(okk)})
    cx.dump("resolve_storm", stats)


# ---------------------------------------------------------------- slowloris
async def slowloris(cx: Ctx):
    a = cx.a
    host, port = a.base_url.split("//")[1].split(":")
    port = int(port.rstrip("/"))
    socks = []
    opened = 0
    clat0, cerr0 = [], {}
    stop = asyncio.Event()
    ct = asyncio.create_task(canary(cx, a.canary_project, stop, clat0, cerr0))
    await asyncio.sleep(10)
    stop.set()
    await ct
    loop = asyncio.get_running_loop()
    for i in range(a.n):
        try:
            s = socket.socket()
            s.setblocking(False)
            await asyncio.wait_for(loop.sock_connect(s, (host, port)), 2)
            await loop.sock_sendall(s, b"POST /v1/tasks/claim HTTP/1.1\r\nHost: x\r\nContent-Length: 100000\r\n")
            socks.append(s)
            opened += 1
        except Exception:
            break
    stop = asyncio.Event()
    clat, cerr = [], {}
    ct = asyncio.create_task(canary(cx, a.canary_project, stop, clat, cerr))
    t_end = time.time() + a.seconds
    alive = len(socks)
    while time.time() < t_end:
        alive = 0
        for s in socks:
            try:
                await loop.sock_sendall(s, b"X-a: b\r\n")
                alive += 1
            except Exception:
                pass
        await asyncio.sleep(5)
    stop.set()
    await ct
    for s in socks:
        s.close()
    cx.dump("slowloris", {"opened": opened, "alive_at_end": alive, "seconds": a.seconds,
                          "canary_before": {"n": len(clat0), "p50": pct(clat0, .5), "p99": pct(clat0, .99), "errs": cerr0},
                          "canary_during": {"n": len(clat), "p50": pct(clat, .5), "p99": pct(clat, .99), "errs": cerr}})


ATTACKS = {"poison": poison, "dupflood": dupflood, "idemcross": idemcross, "lease-edge": lease_edge,
           "empty-storm": empty_storm, "resolve-storm": resolve_storm, "slowloris": slowloris}


async def amain(a):
    cx = Ctx(a)
    try:
        await ATTACKS[a.attack](cx)
    finally:
        await cx.cl.aclose()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("attack", choices=list(ATTACKS))
    ap.add_argument("--run-dir", required=True)
    ap.add_argument("--base-url", default="http://127.0.0.1:16880")
    ap.add_argument("--project", default=C.DEFAULT_PROJECT_ID)
    ap.add_argument("--canary-project", default=C.DEFAULT_PROJECT_ID)
    ap.add_argument("--rounds", type=int, default=60)
    ap.add_argument("--n", type=int, default=50)
    ap.add_argument("--span", type=float, default=0.25)
    ap.add_argument("--thieves", type=int, default=1)
    ap.add_argument("--seconds", type=float, default=60)
    ap.add_argument("--disputes", type=int, default=30)
    asyncio.run(amain(ap.parse_args()))


if __name__ == "__main__":
    main()
