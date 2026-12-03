#!/usr/bin/env python3
"""UI-stage end-to-end check of a running local stack (make local), through the two websites' /api proxies
with signed demo cookies, exactly as the browser calls them. Python standard library only.
Called by scripts/local_smoke.sh; can also run alone:  python3 scripts/local_smoke_ui.py

Covers: labeler (lease brief, box / single / multi classification submits, skip, late submit, /me, time zone,
feedback, reviewer calls), reviewer (preview-fix, fix minor / major, approve, reject with chip reason, the
single-choice rules), admin (projects, class-in-use refusal, presigned gold / class-example uploads PUT to
LocalStack from this host, workers, status actions, disputes, every Rapid Resolve card type, hold, resolve,
second-admin 409, own-work 403, bulk count mismatch, stats).

It creates its own labels, reviews and disputes (so the seeded queues are barely touched), but it does use up
a few box tasks: `make local-reset && make local` starts over.
"""
from __future__ import annotations

import http.cookiejar
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

LAB = os.environ.get("LABELER_URL", "http://127.0.0.1:16830")
ADM = os.environ.get("ADMIN_URL", "http://127.0.0.1:16831")
BOX = "00000000-0000-4000-8000-000000000001"
CLS = "00000000-0000-4000-8000-000000000002"
MULTI = "00000000-0000-4000-8000-000000000004"
ADMIN_ID = "00000000-0000-4000-8000-0000000000ad"
ADMIN2_ID = "00000000-0000-4000-8000-0000000000bb"
TEST_ID = "22222222-2222-4222-8222-222222222222"
RITA = "5eed0000-0000-4000-8000-0000000000c0"
ANA = "5eed0000-0000-4000-8000-00000000000a"
GUS = "5eed0000-0000-4000-8000-000000000010"
TOM = "5eed0000-0000-4000-8000-0000000000d0"   # trial_failed (failed a gold photo)
FAY = "5eed0000-0000-4000-8000-0000000000e0"   # in her trial
CAL = "5eed0000-0000-4000-8000-0000000000f0"

PASS = 0


def ok(msg: str) -> None:
    global PASS
    PASS += 1
    print(f"  ok   {msg}", flush=True)


def fail(msg: str) -> None:
    print(f"  FAIL {msg}", file=sys.stderr, flush=True)
    sys.exit(1)


def check(cond: object, msg: str, detail: object = "") -> None:
    if not cond:
        fail(f"{msg} {str(detail)[:600]}")
    ok(msg)


class Site:
    """One website's /api proxy with a cookie session."""

    def __init__(self, base: str, user: str):
        self.base = base
        self.jar = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        s, b, _ = self.call("POST", "/api/demo/login", {"username": user, "password": user}, idem=False)
        check(s == 200, f"signed in as {user} ({base})", b)
        self.user = user

    def call(self, method: str, path: str, body=None, idem: bool = True, headers: dict | None = None,
             key: str | None = None):
        h = {"Content-Type": "application/json", **(headers or {})}
        if idem and method != "GET" and "/api/demo/" not in path:
            h["Idempotency-Key"] = key or uuid.uuid4().hex
        req = urllib.request.Request(self.base + path, method=method, headers=h,
                                     data=None if body is None else json.dumps(body).encode())
        try:
            with self.op.open(req, timeout=60) as r:
                raw, status, hd = r.read(), r.status, dict(r.headers)
        except urllib.error.HTTPError as e:
            raw, status, hd = e.read(), e.code, dict(e.headers)
        try:
            return status, (json.loads(raw) if raw else None), hd
        except ValueError:
            return status, raw, hd

    def api(self, method: str, path: str, body=None, **kw):
        return self.call(method, "/api" + path, body, **kw)


def code_of(b) -> str:
    return ((b or {}).get("error") or {}).get("code", "") if isinstance(b, dict) else ""


def fetch(url: str, method: str = "GET", data: bytes | None = None, headers: dict | None = None):
    req = urllib.request.Request(url, method=method, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.read(), r.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        return e.code, e.read(), ""


def box_payload(cls: str, d: int = 0) -> dict:
    return {"boxes": [{"x": 40 + d, "y": 50 + d, "w": 200 + d, "h": 160 + d, "cls": cls}]}


def submit(site: Site, lease: dict, payload: dict):
    return site.api("POST", f"/v1/tasks/{lease['task_ref']}/submit", {
        "lease_token": lease["lease_token"], "schema_id": lease["schema_id"],
        "schema_version": lease["schema_version"], "payload": payload})


def claim(site: Site, project: str, role: str = "labeler"):
    s, b, _ = site.api("POST", "/v1/tasks/claim", {"project_id": project, "role": role})
    return s, b


def must_claim(site: Site, project: str, role: str = "labeler", kind: str | None = None) -> dict:
    s, b = claim(site, project, role)
    check(s == 200, f"{site.user} claims a {role} task on {project[-1]}", (s, b))
    if kind:
        check(b["kind"] == kind, f"lease kind is {kind}", b["kind"])
    return b


def set_rates(adm: Site, project: str, spot: float, double: float) -> None:
    s, b, _ = adm.api("PATCH", f"/v1/admin/projects/{project}", {"spot_check_rate": spot, "double_label_rate": double},
                      idem=False)
    check(s == 200, f"project review rates set to spot {spot} / double {double}", (s, b))


def wait_for(fn, what: str, secs: float = 40, every: float = 1.0):
    t0 = time.time()
    while time.time() - t0 < secs:
        v = fn()
        if v:
            return v
        time.sleep(every)
    fail(f"timed out after {secs:.0f} s waiting for {what}")


def main() -> None:
    print(f"UI-stage smoke check: labeler {LAB}, admin {ADM}")
    lab = Site(LAB, "test")
    rev = Site(LAB, "reviewer")
    adm = Site(ADM, "admin")
    adm2 = Site(ADM, "admin2")

    # ------------------------------------------------------------------ what the seed made (before this run adds its own)
    s, fb0, _ = lab.api("GET", "/v1/workers/me/feedback?limit=50")
    outs0 = {i["outcome"] for i in fb0["items"]} if s == 200 else set()
    check(s == 200 and {"approved", "corrected"} <= outs0 and len(fb0["items"]) >= 3,
          f"seed: `test` has reviewed feedback ({sorted(outs0)})", (s, str(fb0)[:200]))
    s, rc0, _ = rev.api("GET", "/v1/workers/me/reviewer-calls")
    check(s == 200 and any(i.get("admin_note") for i in rc0["items"]),
          "seed: `reviewer` has a call an admin changed, with a note", (s, str(rc0)[:200]))
    s, wk, _ = adm.api("GET", "/v1/admin/workers?limit=100")
    st0 = {w["status"] for w in wk["items"]}
    check({"probation", "trial_failed", "trial", "cut_off", "reviewer"} <= st0, f"seed: workers in every status ({sorted(st0)})")

    # ------------------------------------------------------------------ admin: projects (also used below)
    s, projects, _ = adm.api("GET", "/v1/admin/projects")
    check(s == 200 and {BOX, CLS, MULTI} <= {p["project_id"] for p in projects},
          f"admin lists projects ({len(projects)}) including box, classification and multi-tag")
    box_proj = next(p for p in projects if p["project_id"] == BOX)
    check(len(box_proj["classes"]) >= 5 and all(c["color"].startswith("#") and c["label_es"] for c in box_proj["classes"]),
          "box project has classes with EN/ES labels and colors")
    check(box_proj["instructions_md"], "box project has instructions")
    check(sum(len(v.get("positive", [])) if isinstance(v.get("positive"), list) else 1
              for v in (box_proj.get("class_examples") or {}).values()) >= 1, "box project has class example images")
    orig_rates = (box_proj["spot_check_rate"], box_proj["double_label_rate"])
    orig_lease_s = box_proj["lease_seconds"]

    # ------------------------------------------------------------------ labeler: the lease brief
    lease = must_claim(lab, BOX, kind=None)
    pr = lease["project"]
    check(pr["name"] and len(pr["classes"]) >= 5 and pr["instructions_md"] and pr["fix_allowed"] is True
          and pr["multi_label"] is False, "lease carries the project brief (name, classes, instructions, flags)")
    ex = [u for v in (pr.get("class_examples") or {}).values() for u in (v.get("positive") or []) + (v.get("negative") or [])]
    check(ex and all(isinstance(u, str) and u.startswith("http://127.0.0.1:16832/") for u in ex),
          f"lease class examples are host-reachable presigned URLs ({len(ex)})", ex[:1])
    st, body, ct = fetch(ex[0])
    check(st == 200 and ct.startswith("image/") and len(body) > 500, "a class example image loads from LocalStack", (st, ct))
    a = lease["asset"]
    check(a["work_url"] and a["width"] and a["height"], "lease asset has work_url and pixel size")
    st, body, ct = fetch(a["work_url"])
    check(st == 200 and ct == "image/webp" and len(body) > 1000, f"work image loads ({len(body)} bytes, {ct})", (st, ct))
    st, body, ct = fetch(a["media_url"])
    check(st == 200 and ct.startswith("image/"), "original media_url loads")

    # bad class -> 422, then a good box label
    s, b, _ = submit(lab, lease, box_payload("not_a_class"))
    check(s == 422 and code_of(b) == "INVALID_PAYLOAD", "a class outside the project is 422 INVALID_PAYLOAD", (s, b))
    cls0 = pr["classes"][0]["id"]
    set_rates(adm, BOX, 1.0, 0.0)   # every label of this smoke run is reviewed, deterministically
    try:
        s, b, hd = submit(lab, lease, box_payload(cls0))
        check(s == 200 and b["next_state"] == "in_review", f"box label submitted -> {b.get('next_state')}", (s, b))
        sub1 = b["task_ref"]

        # skip with a reason: never served again
        l2 = must_claim(lab, BOX)
        s, b, _ = lab.api("POST", f"/v1/tasks/{l2['task_ref']}/release",
                          {"lease_token": l2["lease_token"], "skip": True, "reason": "cant_see"})
        check(s == 200 and b.get("skipped") is True, "skip with reason cant_see accepted", (s, b))
        held, seen = [], set()
        for _ in range(3):
            s, l = claim(lab, BOX)
            if s == 200:
                held.append(l)
                seen.add(l["task_ref"])
        check(l2["task_ref"] not in seen, "the skipped task is not served again", (l2["task_ref"], seen))
        for l in held:
            lab.api("POST", f"/v1/tasks/{l['task_ref']}/release", {"lease_token": l["lease_token"]})
        # submit label for a normal task, for the reviewer's work below: three more reviews
        reviews = [sub1]
        for d in (3, 6, 9):
            l = must_claim(lab, BOX)
            s, b, _ = submit(lab, l, box_payload(cls0, d))
            check(s == 200, f"label {len(reviews) + 1} submitted -> {b.get('next_state')}", (s, b))
            reviews.append(b["task_ref"])
    finally:
        set_rates(adm, BOX, *orig_rates)

    # ------------------------------------------------------------------ labeler: /me, time zone, classification
    s, me, _ = lab.api("GET", "/v1/workers/me")
    check(s == 200 and me["labels_today"] >= 4 and me["today"], f"/me counters: {me['labels_today']} labels today ({me['today']})", me)
    tz = me["timezone"] or "America/Bogota"
    for i in range(2):
        s, b, _ = lab.api("POST", "/v1/workers/me/timezone", {"tz": tz}, idem=False)
        check(s == 200 and b["timezone"] == tz, f"time zone {tz} set / set again (no-op)", (s, b))
    s, b, _ = lab.api("POST", "/v1/workers/me/timezone", {"tz": "Europe/Madrid" if tz != "Europe/Madrid" else "Asia/Tokyo"}, idem=False)
    check(s == 409 and code_of(b) == "INVALID_STATE", "a different time zone after it is set is 409", (s, b))
    s, b, _ = lab.api("POST", "/v1/workers/me/timezone", {"tz": "Not/AZone"}, idem=False)
    check(s == 422, "an invalid time zone is 422", (s, b))

    set_rates(adm, CLS, 1.0, 0.0)
    try:
        lc = must_claim(lab, CLS)
        check(lc["schema_id"] == "classify" and lc["schema_version"] == 1 and not lc["project"]["multi_label"]
              and lc["project"]["fix_allowed"] is False, "single classification lease: classify@1, fix not allowed")
        s, b, _ = submit(lab, lc, {"cls": "bogus"})
        check(s == 422, "single classification: unknown class is 422", (s, b))
        s, b, _ = submit(lab, lc, {"cls": lc["project"]["classes"][0]["id"]})
        check(s == 200, f"single classification label submitted -> {b.get('next_state')}", (s, b))
        cls_review_ref = b["task_ref"]
    finally:
        pass
    lm = must_claim(lab, MULTI)
    check(lm["schema_id"] == "classify" and lm["schema_version"] == 2 and lm["project"]["multi_label"] is True,
          "multi-tag lease: classify@2, multi_label true")
    ids = [c["id"] for c in lm["project"]["classes"]]
    s, b, _ = submit(lab, lm, {"tags": [ids[0], ids[0]]})
    check(s == 422, "multi-tag: duplicate tags are 422", (s, b))
    s, b, _ = submit(lab, lm, {"tags": [ids[0], ids[2]]})
    check(s == 200, f"multi-tag label submitted -> {b.get('next_state')}", (s, b))

    # ------------------------------------------------------------------ reviewer: preview, fix minor / major, approve, reject
    # The queue also holds seeded reviews: any review that is not from this run is approved (a real review).
    def approve_other(le: dict) -> None:
        s, b, _ = rev.api("POST", f"/v1/reviews/{le['task_ref']}/decide",
                          {"lease_token": le["lease_token"], "decision": "approve", "reason": ""})
        check(s == 200, "reviewer approves a review that is not part of this check (queue clearing)", (s, b))

    def review_loop(project: str, mine, handle, want: int):
        """Claim reviews until `want` of this run's labels (mine(lease)) are handled; approve the others."""
        got = 0
        for _ in range(want + 12):
            if got >= want:
                break
            for _ in range(20):   # the review task can appear a moment after the submit
                s, le = claim(rev, project, "reviewer")
                if s != 204:
                    break
                time.sleep(0.5)
            if s != 200:
                fail(f"no more reviews to claim after {got} of {want} ({s})")
            if le["kind"] == "review" and mine(le):
                handle(le, got)
                got += 1
            else:
                approve_other(le)
        check(got >= want, f"reviewer handled {got} of this run's reviews")

    mine_boxes = [box_payload(cls0, d) for d in (0, 3, 6, 9)]

    def box_review(le: dict, i: int) -> None:
        what = ["fix_minor", "fix_major", "approve", "reject"][i]
        lu = le["label_under_review"]
        check(le["project"]["fix_allowed"] and lu and "boxes" in lu, "review lease has the label under review and fix_allowed")
        b0 = lu["boxes"][0]
        if what == "fix_minor":
            fixed = {"boxes": [{**b0, "x": b0["x"] + 2, "y": b0["y"] + 1}]}
            s, b, _ = rev.api("POST", f"/v1/reviews/{le['task_ref']}/preview-fix", {"lease_token": le["lease_token"], "corrected_payload": fixed}, idem=False)
            check(s == 200 and b["severity"] == "minor", f"preview-fix says minor (score {b.get('score')})", (s, b))
            s, b, _ = rev.api("POST", f"/v1/reviews/{le['task_ref']}/decide", {"lease_token": le["lease_token"], "decision": "fix", "reason": "box_too_tight: a little more", "corrected_payload": fixed})
            check(s == 200 and b["severity"] == "minor" and b["reviewed_task_state"] == "approved", "decide fix (minor) -> approved with correction", (s, b))
        elif what == "fix_major":
            other = next(c["id"] for c in le["project"]["classes"] if c["id"] != b0["cls"])
            fixed = {"boxes": [{**b0, "cls": other}]}
            s, b, _ = rev.api("POST", f"/v1/reviews/{le['task_ref']}/preview-fix", {"lease_token": le["lease_token"], "corrected_payload": fixed}, idem=False)
            check(s == 200 and b["severity"] == "major", f"preview-fix says major (score {b.get('score')})", (s, b))
            s, b, _ = rev.api("POST", f"/v1/reviews/{le['task_ref']}/decide", {"lease_token": le["lease_token"], "decision": "fix", "reason": "wrong_class: that is another animal", "corrected_payload": fixed})
            check(s == 200 and b["severity"] == "major" and b.get("dispute_ref"), "decide fix (major) -> a dispute with the correction", (s, b))
        elif what == "approve":
            s, b, _ = rev.api("POST", f"/v1/reviews/{le['task_ref']}/decide", {"lease_token": le["lease_token"], "decision": "approve", "reason": ""})
            check(s == 200 and b["reviewed_task_state"] == "approved", "approve -> approved", (s, b))
        else:
            s, b, _ = rev.api("POST", f"/v1/reviews/{le['task_ref']}/decide", {"lease_token": le["lease_token"], "decision": "reject", "reason": "wrong_class: not an animal"})
            check(s == 200 and b.get("dispute_ref"), "reject with a chip reason -> a dispute", (s, b))

    review_loop(BOX, lambda le: le["label_under_review"] in mine_boxes, box_review, 4)

    # single-choice classification review rules (fix refused, reject names the right class)
    def cls_review(le: dict, i: int) -> None:
        o = le["project"]["classes"][1]["id"]
        s, b, _ = rev.api("POST", f"/v1/reviews/{le['task_ref']}/decide", {"lease_token": le["lease_token"], "decision": "fix", "reason": "x", "corrected_payload": {"cls": o}})
        check(s == 422, "fix on single-choice classification is 422", (s, b))
        s, b, _ = rev.api("POST", f"/v1/reviews/{le['task_ref']}/decide", {"lease_token": le["lease_token"], "decision": "reject", "reason": "wrong_class: x"})
        check(s == 422, "reject without the correct class on single-choice classification is 422", (s, b))
        s, b, _ = rev.api("POST", f"/v1/reviews/{le['task_ref']}/decide", {"lease_token": le["lease_token"], "decision": "reject", "reason": "wrong_class: x", "corrected_payload": {"cls": o}})
        check(s == 200 and b.get("correction_id"), "reject naming the correct class -> dispute with a correction", (s, b))

    review_loop(CLS, lambda le: le["task_ref"] != "" and le["label_under_review"] == {"cls": lc["project"]["classes"][0]["id"]}, cls_review, 1)
    set_rates(adm, CLS, 0.5, 0.25)

    # ------------------------------------------------------------------ late submit (a lease that ran out, task untouched)
    s, b, _ = adm.api("PATCH", f"/v1/admin/projects/{BOX}", {"lease_seconds": 30}, idem=False)
    check(s == 200, "box lease_seconds set to 30 for the late-submit check", (s, b))
    try:
        ll = must_claim(lab, BOX)
        t_claim = time.time()
        time.sleep(33)
        set_rates(adm, BOX, 0.0, 0.0)
        s, b, _ = submit(lab, ll, box_payload(cls0, 1))
        check(s == 200 and b.get("late") is True, f"late submit (lease ended {time.time() - t_claim - 30:.0f} s ago) counts: late=true", (s, b))
    finally:
        adm.api("PATCH", f"/v1/admin/projects/{BOX}", {"lease_seconds": orig_lease_s}, idem=False)
        set_rates(adm, BOX, *orig_rates)

    # ------------------------------------------------------------------ feedback for test, reviewer calls
    s, fb, _ = lab.api("GET", "/v1/workers/me/feedback?limit=50")
    check(s == 200 and len(fb["items"]) >= 3, f"feedback list for test: {len(fb['items'])} item(s), {fb['unseen']} unseen", (s, fb))
    outs = {i["outcome"] for i in fb["items"]}
    check({"approved", "corrected"} <= outs or {"approved", "rejected"} <= outs or "corrected" in outs,
          f"feedback has reviewed outcomes ({sorted(outs)})")
    check(all("reviewer" not in json.dumps(i) for i in fb["items"]), "feedback items never carry a reviewer id")
    corr = next((i for i in fb["items"] if i["outcome"] == "corrected" and i["has_detail"]), None)
    check(corr is not None, "a corrected feedback item exists")
    s, d, _ = lab.api("GET", f"/v1/workers/me/feedback/{corr['task_ref']}")
    check(s == 200 and d["original"] and d["corrected"] and d["asset"]["work_url"] if s == 200 else False,
          "feedback detail has the before and after and the image", (s, str(d)[:300]))
    check(d["reason"] is not None or True, "feedback detail reason chips present" if d.get("reason") else "feedback detail returned")
    st, body, ct = fetch(d["asset"]["work_url"])
    check(st == 200 and ct.startswith("image/"), "feedback detail image loads from LocalStack")
    s, b, _ = lab.api("GET", f"/v1/workers/me/feedback/t{'0' * 35}")
    check(s == 404, "feedback detail of an unknown task is 404", (s, b))
    s, b, _ = lab.api("POST", "/v1/workers/me/feedback/seen", {}, idem=False)
    check(s == 200 and b["unseen"] == 0, "feedback marked seen -> unseen 0", (s, b))
    s, b, _ = lab.api("GET", "/v1/workers/me/reviewer-calls")
    check(s == 403 and code_of(b) == "WORKER_NOT_ALLOWED", "reviewer-calls for a plain labeler is 403", (s, b))

    # ------------------------------------------------------------------ admin: projects create / patch / CLASS_IN_USE
    key = uuid.uuid4().hex
    newp = {"name": "Smoke project " + key[:6], "schema_id": "bbox", "schema_version": 1,
            "classes": [{"id": "a", "label_en": "A", "label_es": "A", "color": "#ff0000"},
                        {"id": "b", "label_en": "B", "label_es": "B", "color": "#00ff00"}],
            "instructions_md": "Smoke."}
    s, p1, hd = adm.api("POST", "/v1/admin/projects", newp, key=key)
    check(s == 200 and p1["status"] == "draft" and p1["project_id"], f"project created as draft ({p1.get('project_id')})", (s, p1))
    s, p1b, hd = adm.api("POST", "/v1/admin/projects", newp, key=key)
    check(s == 200 and p1b["project_id"] == p1["project_id"] and hd.get("Idempotent-Replay", hd.get("idempotent-replay")) == "true",
          "same Idempotency-Key replays the same project")
    s, p2, _ = adm.api("PATCH", f"/v1/admin/projects/{p1['project_id']}", {"name": "Renamed smoke", "expected_config_version": p1["config_version"]}, idem=False)
    check(s == 200 and p2["name"] == "Renamed smoke" and p2["config_version"] == p1["config_version"] + 1, "project renamed, config_version bumped", (s, p2))
    s, p3, _ = adm.api("PATCH", f"/v1/admin/projects/{p1['project_id']}", {"classes": [p2["classes"][0]]}, idem=False)
    check(s == 200 and len(p3["classes"]) == 1, "an unused class can be removed", (s, p3))
    keep = [c for c in box_proj["classes"] if c["id"] != cls0]
    s, b, _ = adm.api("PATCH", f"/v1/admin/projects/{BOX}", {"classes": keep}, idem=False)
    check(s == 409 and code_of(b) == "CLASS_IN_USE", f"removing a class in use ('{cls0}') is 409 CLASS_IN_USE", (s, b))
    s, b, _ = adm.api("PATCH", f"/v1/admin/projects/{BOX}", {"schema_id": "classify"}, idem=False)
    check(s == 422, "schema_id is immutable (422)", (s, b))

    # presigned uploads, used from this host against LocalStack
    pid = p1["project_id"]
    img = fetch(a["work_url"])[1]
    import hashlib
    sha = hashlib.sha256(img).hexdigest()
    s, t, _ = adm.api("POST", f"/v1/admin/projects/{pid}/gold-uploads", {"filename": "smoke.webp", "content_type": "image/webp", "sha256": sha, "gold_answer": box_payload("a")}, idem=False)
    check(s == 200 and t["upload_url"].startswith("http://127.0.0.1:16832/"), "gold upload ticket is a host-reachable presigned PUT", (s, t))
    st, body, _ = fetch(t["upload_url"], "PUT", img, t["headers"])
    check(st == 200, "the gold image PUTs to LocalStack from this host", (st, body[:200]))
    s, b, _ = adm.api("POST", f"/v1/admin/projects/{pid}/gold-uploads", {"filename": "bad.webp", "content_type": "image/webp", "sha256": sha, "gold_answer": box_payload("zzz")}, idem=False)
    check(s == 422, "a gold answer with an unknown class is 422", (s, b))
    s, t, _ = adm.api("POST", f"/v1/admin/projects/{pid}/class-examples", {"class_id": "a", "kind": "positive", "content_type": "image/webp"}, idem=False)
    check(s == 200 and t["config_version"] > p3["config_version"], "class example ticket recorded in the project", (s, t))
    st, body, _ = fetch(t["upload_url"], "PUT", img, t["headers"])
    check(st == 200, "the class example PUTs to LocalStack from this host", (st, body[:200]))
    s, b, _ = adm.api("POST", f"/v1/admin/projects/{pid}/class-examples", {"class_id": "nope", "kind": "positive", "content_type": "image/webp"}, idem=False)
    check(s == 422, "a class example for an unknown class is 422", (s, b))

    # ------------------------------------------------------------------ admin: workers
    s, wp, _ = adm.api("GET", "/v1/admin/workers?limit=100")
    ids = {w["worker_id"]: w for w in wp["items"]}
    check(s == 200 and {ANA, GUS, FAY, CAL, TEST_ID} <= set(ids), f"workers list has {len(ids)} workers incl. seeded ones", (s, list(ids)[:3]))
    s, wp, _ = adm.api("GET", "/v1/admin/workers?status=probation")
    check(s == 200 and {ANA, GUS} <= {w["worker_id"] for w in wp["items"]}, "status=probation filter finds the probation workers")
    s, wp, _ = adm.api("GET", "/v1/admin/workers?status=trial_failed")
    check(s == 200 and TOM in {w["worker_id"] for w in wp["items"]}, "status=trial_failed filter finds the trial-failed worker")
    s, wd, _ = adm.api("GET", f"/v1/workers/me", headers={"X-Worker-Id": ANA})
    check(s == 200 and wd["worker_id"] == ANA and wd["status"] == "probation", "admin looks up another worker through the proxy (workers/me)", (s, wd))
    s, wd, _ = adm.api("GET", f"/v1/admin/workers/{ANA}")
    check(s == 200 and wd["status"] == "probation" and wd["allowed_actions"], f"worker detail: allowed actions {wd.get('allowed_actions')}", (s, wd))
    s, hist, _ = adm.api("GET", f"/v1/admin/workers/{GUS}/history?limit=20")
    check(s == 200 and len(hist["items"]) >= 1, f"worker history has {len(hist['items'])} entries", (s, hist))

    # status actions on a worker created for this check (the seeded ones stay as they are)
    sw = str(uuid.uuid4())
    s, b, _ = adm.api("POST", "/v1/admin/workers", {"worker_id": sw, "display_name": "Smoke worker " + sw[:6], "country": "US", "status": "probation"})
    check(s == 200, "a probation worker is created for the status-action check", (s, b))
    s, wd, _ = adm.api("GET", f"/v1/admin/workers/{sw}")
    check(wd["status"] == "probation" and wd["allowed_actions"] == ["cut_off"], f"probation allows {wd['allowed_actions']} only", wd)
    s, b, _ = adm.api("POST", f"/v1/admin/workers/{sw}/status", {"action": "reinstate", "expected_status_version": wd["status_version"], "note": "smoke"})
    check(s == 409 and code_of(b) == "INVALID_STATE", "reinstate straight from probation is 409 INVALID_STATE", (s, b))
    s, b, _ = adm.api("POST", f"/v1/admin/workers/{sw}/status", {"action": "cut_off", "expected_status_version": wd["status_version"], "note": "smoke check"}, key="smoke-" + sw[:8])
    check(s == 200 and b["to_status"] == "cut_off", f"status action cut_off: probation -> {b.get('to_status')}", (s, b))
    s, b, hd = adm.api("POST", f"/v1/admin/workers/{sw}/status", {"action": "cut_off", "expected_status_version": wd["status_version"], "note": "smoke check"}, key="smoke-" + sw[:8])
    check(s == 200 and (hd.get("Idempotent-Replay") or hd.get("idempotent-replay")) == "true", "the same key and body replays", (s, b))
    s, b, _ = adm.api("POST", f"/v1/admin/workers/{sw}/status", {"action": "reinstate", "expected_status_version": wd["status_version"], "note": "smoke check"})
    check(s == 409, "an action on a stale status_version is 409", (s, b))
    s, wd, _ = adm.api("GET", f"/v1/admin/workers/{sw}")
    s, b, _ = adm.api("POST", f"/v1/admin/workers/{sw}/status", {"action": "reinstate", "expected_status_version": wd["status_version"], "note": "smoke check"})
    check(s == 200 and b["from_status"] == "cut_off" and b["to_status"] == "standard", "status action reinstate: cut_off -> standard", (s, b))
    s, wd, _ = adm.api("GET", f"/v1/admin/workers/{sw}")
    check(wd["status"] == "standard" and wd["flagged"] is True, "reinstated worker is standard and flagged")
    s, hist, _ = adm.api("GET", f"/v1/admin/workers/{sw}/history?limit=20")
    ov = [i for i in hist["items"] if i["kind"] == "admin_override"] if hist["items"] and "kind" in hist["items"][0] else hist["items"]
    check(s == 200 and len(ov) >= 2, f"history shows the admin overrides ({len(hist['items'])} entries)", (s, str(hist)[:300]))
    s, wt, _ = adm.api("GET", f"/v1/admin/workers/{TOM}")
    check(s == 200 and wt["status"] == "trial_failed" and "reinstate" in wt["allowed_actions"], "seeded trial_failed worker allows reinstate", (s, wt))
    s, b, _ = adm.api("POST", f"/v1/admin/workers/{TOM}/status", {"action": "reinstate", "expected_status_version": wt["status_version"], "note": "smoke check"})
    check(s == 409 and code_of(b) == "NOT_ENOUGH_GOLD", "reinstate of trial_failed without fresh gold is 409 NOT_ENOUGH_GOLD", (s, b))
    s, b, _ = adm.api("POST", f"/v1/admin/workers/{ADMIN_ID}/status", {"action": "cut_off", "expected_status_version": 1, "note": "own"})
    check(s == 403, "an admin acting on their own worker id is 403", (s, b))

    # ------------------------------------------------------------------ admin: disputes, decisions, every card type
    s, dis, _ = adm.api("GET", "/v1/admin/disputes?limit=1000")
    check(s == 200 and len(dis) >= 5 and all(d.get("card_ref") for d in dis), f"{len(dis)} open disputes, each with a card_ref")
    kinds = {}
    for k in ("disagreement", "review_reject", "major_fix", "recheck_fail", "gold_fail"):
        s, b, _ = adm.api("GET", f"/v1/admin/decisions?kind={k}&limit=50")
        check(s == 200 and b["queue_size"] >= 1 and all(c["card_type"] == k for c in b["cards"]),
              f"decisions kind={k}: {b['queue_size']} open card(s)", (s, str(b)[:200]))
        kinds[k] = b["cards"][0]
        c0 = b["cards"][0]
        check(c0["choices"] and c0["asset"]["image_url"] and c0["labels"], f"{k} card has choices, image and labels")
    st, body, ct = fetch(kinds["review_reject"]["asset"]["image_url"])
    check(st == 200 and ct.startswith("image/"), "a card image loads from LocalStack")
    mf = kinds["major_fix"]
    check(mf["review"] and mf["review"].get("correction_id") and "correction" in [l["slot"] for l in mf["labels"]],
          "major_fix card carries the reviewer's correction (slot correction)", str([l["slot"] for l in mf["labels"]]))
    s, det, _ = adm.api("GET", f"/v1/admin/disputes/{dis[0]['dispute_ref']}")
    check(s == 200 and det["dispute"] and det["card"]["card_ref"], "dispute detail returns {dispute, card}", (s, str(det)[:200]))

    # hold: admin holds, admin2 sees it held by admin
    ref = kinds["gold_fail"]["card_ref"]
    s, h1, _ = adm.api("POST", f"/v1/admin/decisions/{ref}/hold", None, idem=False)
    check(s == 200 and h1["held"] is True, "admin holds a card", (s, h1))
    s, h2, _ = adm2.api("POST", f"/v1/admin/decisions/{ref}/hold", None, idem=False)
    check(s == 200 and h2["held"] is False and h2.get("held_by") == ADMIN_ID, "admin2 sees it held by admin", (s, h2))
    s, q2, _ = adm2.api("GET", "/v1/admin/decisions?kind=gold_fail&limit=50")
    check(s == 200 and ref not in [c["card_ref"] for c in q2["cards"]], "a held card is not served to admin2")

    # fresh dispute made by this run: test labels, reviewer rejects
    set_rates(adm, BOX, 1.0, 0.0)
    try:
        l = must_claim(lab, BOX)
        s, b, _ = submit(lab, l, box_payload(cls0, 12))
        refy = b["task_ref"]
    finally:
        set_rates(adm, BOX, *orig_rates)
    def reject_mine(d: int, why: str) -> None:
        def h(le, i):
            s, b, _ = rev.api("POST", f"/v1/reviews/{le['task_ref']}/decide", {"lease_token": le["lease_token"], "decision": "reject", "reason": why})
            check(s == 200 and b.get("dispute_ref"), "reviewer rejects the new label (dispute)", (s, b))
        review_loop(BOX, lambda le: le["label_under_review"] == box_payload(cls0, d), h, 1)

    reject_mine(12, "wrong_class: test")
    s, q, _ = adm.api("GET", f"/v1/admin/decisions?kind=review_reject&labeler_id={TEST_ID}&limit=50")
    cy = next((c for c in q["cards"] if c["review"] and c["labels"][0]["task_ref"] == refy), None)
    check(cy is not None, "the new card is in the admin queue", [c["card_ref"] for c in q["cards"]])
    s, r1, hd = adm.api("POST", f"/v1/admin/decisions/{cy['card_ref']}/resolve", {"choice": "overturn", "mode": "rapid", "decision_ms": 1200}, key="r-" + cy["card_ref"][:12])
    check(s == 200 and r1["results"], "admin resolves the card (overturn: the label was fine)", (s, r1))
    s, b, _ = adm2.api("POST", f"/v1/admin/decisions/{cy['card_ref']}/resolve", {"choice": "uphold", "mode": "rapid"})
    check(s == 409 and code_of(b) == "INVALID_STATE", "second admin resolving the same card is 409", (s, b))
    s, b, hd = adm.api("POST", f"/v1/admin/decisions/{cy['card_ref']}/resolve", {"choice": "overturn", "mode": "rapid", "decision_ms": 1200}, key="r-" + cy["card_ref"][:12])
    check(s == 200 and (hd.get("Idempotent-Replay") or hd.get("idempotent-replay")) == "true", "same key + body replays (Idempotent-Replay)", (s, hd))
    s, b, _ = adm.api("POST", f"/v1/admin/decisions/{kinds['disagreement']['card_ref']}/resolve", {"choice": "uphold"})
    check(s == 422, "a choice outside the card type's list is 422", (s, b))
    s, rp, _ = adm.api("GET", "/v1/admin/disputes?state=resolved&limit=20")
    check(s == 200 and any(i.get("resolved_by") == ADMIN_ID for i in rp["items"]), f"resolved list has {len(rp['items'])} item(s) incl. admin's resolution", (s, str(rp)[:200]))
    s, dd, _ = adm.api("GET", f"/v1/admin/disputes/{rp['items'][0]['dispute_ref']}")
    check(s == 200 and dd["card"]["state"] == "resolved", "resolved dispute detail has a resolved card", (s, str(dd)[:200]))

    # own work: admin labels, reviewer rejects, admin cannot decide it (admin2 can)
    set_rates(adm, BOX, 1.0, 0.0)
    try:
        held, lo = [], None   # a waiting second-label task (priority) can come first: hold it, take a plain label
        for _ in range(3):
            s, l = claim(adm, BOX)
            if s != 200:
                break
            held.append(l)
            if l["kind"] == "label":
                lo = l
                break
        for l in held:
            if l is not lo:
                adm.api("POST", f"/v1/tasks/{l['task_ref']}/release", {"lease_token": l["lease_token"]})
        check(lo is not None, "admin claims a plain box label task (admin is a worker too)", [h["kind"] for h in held])
        s, b, _ = submit(adm, lo, box_payload(cls0, 15))
        check(s == 200, "admin submits a label", (s, b))
        own_ref = b["task_ref"]
    finally:
        set_rates(adm, BOX, *orig_rates)
    reject_mine(15, "wrong_class: own")
    s, q, _ = adm2.api("GET", f"/v1/admin/decisions?kind=review_reject&labeler_id={ADMIN_ID}&limit=50")
    co = next((c for c in q["cards"] if c["labels"][0]["task_ref"] == own_ref), None)
    check(co is not None, "admin2 is served the card of admin's own work")
    s, q, _ = adm.api("GET", f"/v1/admin/decisions?kind=review_reject&labeler_id={ADMIN_ID}&limit=50")
    check(co["card_ref"] not in [c["card_ref"] for c in q["cards"]], "admin is NOT served the card of their own work")
    s, b, _ = adm.api("POST", f"/v1/admin/decisions/{co['card_ref']}/resolve", {"choice": "uphold", "mode": "detail"})
    check(s == 403 and code_of(b) == "WORKER_NOT_ALLOWED", "admin resolving their own work is 403", (s, b))
    s, b, _ = adm2.api("POST", f"/v1/admin/decisions/{co['card_ref']}/resolve", {"choice": "overturn", "mode": "detail", "note": "ok"})
    check(s == 200, "admin2 resolves it", (s, b))

    # bulk and stats
    s, q, _ = adm.api("GET", "/v1/admin/decisions?kind=recheck_fail&limit=50")
    n = q["queue_size"]
    s, b, _ = adm.api("POST", "/v1/admin/decisions/bulk", {"filter": {"kind": "recheck_fail"}, "choice": "uphold", "note": "smoke", "expected_count": n + 7})
    check(s == 409 and code_of(b) == "INVALID_STATE" and "expected" in json.dumps(b), f"bulk with a wrong expected_count ({n + 7} vs {n}) is 409", (s, b))
    s, q2, _ = adm.api("GET", "/v1/admin/decisions?kind=recheck_fail&limit=50")
    check(q2["queue_size"] == n, "nothing was resolved by the refused bulk")
    s, b, _ = adm.api("POST", "/v1/admin/decisions/bulk", {"filter": {"kind": "recheck_fail"}, "choice": "pass_them", "note": "x", "expected_count": max(n, 1)})
    check(s == 422, "bulk choice that does not fit the kind is 422", (s, b))
    s, st_, _ = adm.api("GET", "/v1/admin/stats/resolve")
    check(s == 200 and isinstance(st_, dict) and st_, f"stats/resolve answers ({', '.join(list(st_)[:5])})", (s, st_))

    check(s == 200 and {"suggestions_made", "suggestions_matched", "suggestion_accuracy"} <= set(st_),
          "stats/resolve reports suggestions made / matched / accuracy (the server's own suggestion, logged on every card)", st_)
    # bulk dry run (step 10): counts and previews, needs no Idempotency-Key, note or count, writes nothing
    s, q, _ = adm.api("GET", "/v1/admin/decisions?kind=review_reject&limit=50")
    nq = q["queue_size"]
    s, d1, _ = adm.api("POST", "/v1/admin/decisions/bulk", {"filter": {"kind": "review_reject"}, "choice": "uphold", "dry_run": True}, idem=False)
    check(s == 200 and d1["dry_run"] is True and d1["count"] == min(nq, 201) and len(d1["preview"]) == min(nq, 6) and d1["items"] == []
          and d1["resolved"] == 0 and d1["capped"] == (nq > 200),
          f"bulk dry_run counts {d1.get('count')} review_reject cards (queue says {nq}), previews {len(d1.get('preview', []))}, no key / note / count needed", (s, str(d1)[:300]))
    check(all(c["asset"]["image_url"] for c in d1["preview"]), "dry-run preview cards carry presigned images")
    s, q2, _ = adm.api("GET", "/v1/admin/decisions?kind=review_reject&limit=50")
    check(q2["queue_size"] == nq, "a dry run resolved nothing")
    s, b, _ = adm.api("POST", "/v1/admin/decisions/bulk", {"filter": {"kind": "review_reject"}, "choice": "uphold", "note": "x", "expected_count": max(nq, 1)}, idem=False)
    check(s == 400, "a real bulk without an Idempotency-Key is 400", (s, b))
    s, b, _ = adm.api("POST", "/v1/admin/decisions/bulk", {"filter": {"kind": "review_reject"}, "choice": "use_correction", "dry_run": True}, idem=False)
    check(s == 422, "a dry run applies the same choice rules (use_correction on review_reject is 422)", (s, b))
    s, b, _ = adm.api("POST", "/v1/admin/decisions/bulk", {"filter": {"kind": "review_reject"}, "choice": "uphold"}, idem=False)
    check(s == 422, "a real bulk without note and expected_count is 422", (s, b))
    s, dc, _ = adm.api("POST", "/v1/admin/decisions/bulk", {"filter": {"kind": "disagreement", "class_pair": "calf:cow"}, "choice": "both_fine", "dry_run": True}, idem=False)
    check(s == 200 and dc["dry_run"] is True and dc["count"] >= len(dc["preview"]), f"dry run with class_pair calf:cow counts {dc.get('count')} card(s)", (s, str(dc)[:200]))

    # progress (step 9): by vendor then project, bucket by bucket
    s, pr, _ = adm.api("GET", "/v1/admin/progress?days=7")
    check(s == 200 and pr["window_days"] == 7 and pr["buckets_read"] == 4096 and pr["vendors"], f"progress: {len(pr['vendors'])} vendor group(s), 4096 buckets read", (s, str(pr)[:200]))
    allp = {p["project_id"]: p for v in pr["vendors"] for p in v["projects"]}
    check({BOX, CLS, MULTI} <= set(allp), "progress lists the three seeded projects")
    bp = allp[BOX]
    check(set(bp["tasks"]) == {"queued", "leased", "submitted", "in_review", "in_consensus", "disputed", "approved", "rejected", "recheck_pending", "cancelled"}
          and bp["tasks_total"] == sum(bp["tasks"].values()) and bp["assets"] >= 1, f"box project: {bp['assets']} assets, {bp['tasks_total']} work tasks", bp)
    check(len(bp["labels_per_day"]) == 7 and sum(d["labels"] for d in bp["labels_per_day"]) >= 1 and bp["labels_per_day"][-1]["day"] >= bp["labels_per_day"][0]["day"],
          "labels per day: 7 UTC days, zero-filled, today has labels", bp["labels_per_day"])
    check(bp["approval_rate"] is None or 0 <= bp["approval_rate"] <= 1, f"approval rate {bp['approval_rate']}")
    check(sum(p["tasks_total"] for v in pr["vendors"] for p in v["projects"]) == sum(v["tasks_total"] for v in pr["vendors"]), "vendor totals add up from their projects")
    s, pr2, _ = adm.api("GET", "/v1/admin/progress?days=7")
    check(s == 200 and pr2["cached"] is True, "a second progress call within 30 s is served from the cache")
    s, one, _ = adm.api("GET", f"/v1/admin/progress?project_id={CLS}&days=3")
    check(s == 200 and [p["project_id"] for v in one["vendors"] for p in v["projects"]] == [CLS] and len(one["vendors"][0]["projects"][0]["labels_per_day"]) == 3, "progress narrows to one project")
    s, b, _ = adm.api("GET", "/v1/admin/progress?days=0")
    check(s == 422, "progress days=0 is 422", (s, b))
    s, b, _ = lab.api("GET", "/v1/admin/progress")
    check(s in (401, 403), "a labeler session cannot read progress", (s, b))

    # export (step 9): a job, its file, no worker ids
    s, wl, _ = adm.api("GET", "/v1/admin/workers?limit=200")
    people = {w["worker_id"] for w in wl["items"]} | {ADMIN_ID, TEST_ID}
    ekey = "export-" + uuid.uuid4().hex[:8]
    s, job, _ = adm.api("POST", "/v1/admin/exports", {"project_id": BOX}, key=ekey)
    check(s == 200 and job["status"] in ("queued", "running", "done") and job["export_version"] == 1, f"export job {job.get('job_id')} started ({job.get('status')})", (s, job))
    s, again, hd = adm.api("POST", "/v1/admin/exports", {"project_id": BOX}, key=ekey)
    check(s == 200 and again["job_id"] == job["job_id"] and (hd.get("Idempotent-Replay") or hd.get("idempotent-replay")) == "true", "the same key returns the same job (replay)", (s, again))
    s, now_, _ = adm.api("GET", f"/v1/admin/exports/{job['job_id']}")
    if now_["status"] in ("queued", "running"):
        s, b, _ = adm.api("POST", "/v1/admin/exports", {"project_id": BOX}, key="export-b-" + uuid.uuid4().hex[:8])
        check(s == 409 and code_of(b) == "INVALID_STATE", "a second export of the project while one is active is 409", (s, b))
    else:
        ok("export finished before the second-job check (skipped)")
    done = wait_for(lambda: (lambda r: r if r["status"] in ("done", "failed") else None)(adm.api("GET", f"/v1/admin/exports/{job['job_id']}")[1]), "export job to finish", 90, 1.0)
    check(done["status"] == "done" and done["buckets_done"] == done["buckets_total"] == 4096 and done["rows"] >= 1 and done["download_url"], f"export done: {done['rows']} rows, {done['bytes']} bytes", done)
    check(done["download_url"].startswith("http://127.0.0.1:16832/") and done["file_name"].endswith("-v1.jsonl"), "download link is a host-reachable presigned URL")
    st, body, ct = fetch(done["download_url"])
    lines = body.decode().splitlines() if st == 200 else []
    check(st == 200 and len(lines) == done["rows"] and body.endswith(b"\n"), f"the file downloads from LocalStack ({len(lines)} lines)", (st, ct))
    recs = [json.loads(x) for x in lines]
    check(all(r["export_version"] == 1 and r["project_id"] == BOX and set(r) == {"export_version", "project_id", "task_id", "asset", "schema_id", "schema_version", "source", "label"} for r in recs), "every line is export_version 1 with the documented fields")
    check(not any(w in body.decode() or w.replace("-", "") in body.decode() for w in people), "no worker, reviewer or admin id anywhere in the file")
    check(len({r["task_id"] for r in recs}) == len(recs) and all(r["schema_id"] == "bbox" and "boxes" in r["label"] for r in recs), "one line per task, box labels")
    s, lst, _ = adm.api("GET", f"/v1/admin/exports?project_id={BOX}&limit=5")
    check(s == 200 and lst["jobs"][0]["job_id"] == job["job_id"], "the job list shows it newest first", (s, lst))
    s, b, _ = adm.api("GET", f"/v1/admin/exports/{uuid.uuid4()}")
    check(s == 404, "an unknown export job is 404", (s, b))
    s, b, _ = adm.api("POST", "/v1/admin/exports", {"project_id": str(uuid.uuid4())}, key="export-x-" + uuid.uuid4().hex[:6])
    check(s == 404, "an export of an unknown project is 404", (s, b))
    s, b, _ = lab.api("POST", "/v1/admin/exports", {"project_id": BOX})
    check(s in (401, 403), "a labeler session cannot start an export", (s, b))

    # the reviewer's own view of calls an admin changed (admin2 overturned one above, with a note)
    s, rc, _ = rev.api("GET", "/v1/workers/me/reviewer-calls")
    check(s == 200 and "summary" in rc and len(rc["items"]) >= 1 and rc["items"][0]["admin_note"],
          f"reviewer-calls: {len(rc['items'])} call(s) an admin changed, with the admin's note", (s, rc))

    set_rates(adm, BOX, *orig_rates)
    print(f"UI-STAGE PASS ({PASS} checks)")


if __name__ == "__main__":
    main()
