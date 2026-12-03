"""python -m corpus.localseed {bootstrap|seed|sim-prep}  (see corpus/localseed/__init__.py)."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any
from uuid import UUID

import asyncpg
import httpx

from corpus.localseed import (ADMIN2_ID, ADMIN_ID, BOX_PROJECT_ID, CLASSIFY_PROJECT_ID, MULTI_PROJECT_ID,
                              REVIEWER_ID, SEED_CUTOFF, SEED_LABELER_C, SEED_TRIAL, SEED_LABELER_A, SEED_LABELER_B, SEED_REVIEWER,
                              SEED_TRIAL_FAILED, SIM_PROJECT_ID, TEST_ID)

FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
PHOTOS = Path(os.environ.get("LOCALSEED_PHOTOS", "/app/localseed/photos"))
API = os.environ.get("CORPUS_API", "http://api:8000")
IDENTITY_DSN = os.environ.get("CORPUS_IDENTITY_DSN",
                              "postgresql://corpus:corpus@identity:5432/corpus_identity")
SHARD_DSN = os.environ.get("LOCAL_SHARD_DSN", "postgresql://corpus:corpus@shard{i}:5432/corpus")


def say(msg: str) -> None:
    print(f"[seed] {msg}", flush=True)


# ============================================================================ bootstrap


async def cmd_bootstrap(a) -> None:
    from corpus.cli import bootstrap   # the same function `corpus bootstrap` runs, with in-network DSNs
    shards = {f"shard-{i}": SHARD_DSN.format(i=i) for i in range(a.shards)}
    c = await asyncpg.connect(IDENTITY_DSN)
    try:
        have = await c.fetchval("SELECT to_regclass('shards') IS NOT NULL")
        known = await c.fetch("SELECT shard_id FROM shards ORDER BY shard_id") if have else []
    finally:
        await c.close()
    if known and len(known) != a.shards:
        say(f"note: routing already set up for {len(known)} shard(s); SHARDS={a.shards} is ignored "
            "until `make local-reset`.")
        shards = {r["shard_id"]: SHARD_DSN.format(i=int(r["shard_id"].rsplit("-", 1)[1])) for r in known}
    out = await bootstrap(IDENTITY_DSN, shards)
    say(f"bootstrap ok: shards={out['shards']} routing_initialised={out['routing_initialised']}")


# ============================================================================ projects

# Box project classes = the labeler's bbox class list (web/labeler/tasks/bbox/BboxEditor.tsx), so a label
# drawn in the UI passes the project's class check.
BOX_CLASSES = [("cow", "Cow", "Vaca", "#ffb000"), ("calf", "Calf", "Becerro", "#00c2ff"),
               ("horse", "Horse", "Caballo", "#ff5d8f"), ("sheep", "Sheep", "Oveja", "#7cff6b"),
               ("goat", "Goat", "Cabra", "#c58cff"), ("dog", "Dog", "Perro", "#ff7a2f"),
               ("person", "Person", "Persona", "#2fffd0"), ("vehicle", "Vehicle", "Vehículo", "#fff35c"),
               ("other", "Other", "Otro", "#ffffff")]
CLASSIFY_CLASSES = [("livestock", "Livestock", "Ganado", "#ffb000"), ("horse", "Horse", "Caballo", "#ff5d8f"),
                    ("crops", "Crops", "Cultivos", "#7cff6b"), ("fence", "Fence", "Cerca", "#c58cff"),
                    ("people", "People", "Personas", "#2fffd0")]

# photo base name -> (bbox class, classify class). Gold photos are unambiguous ones.
PHOTO_CLASSES = {
    "campus": ("person", "people"), "cattle-overhead": ("cow", "livestock"),
    "field-tablet": ("person", "crops"), "greenhouse-research": ("person", "crops"),
    "greenhouse-team": ("person", "people"), "grower": ("person", "crops"),
    "op-cattle-group": ("cow", "livestock"), "op-fence-broken": ("other", "fence"),
    "op-leaf-spot": ("other", "crops"), "op-pasture-walk": ("person", "people"),
    "op-prairie-herd": ("cow", "livestock"), "op-rancher-horseback": ("horse", "horse"),
    "op-vet-stethoscope": ("cow", "livestock"), "pasture": ("cow", "livestock"),
    "ranch-work": ("person", "people"), "rancher": ("person", "people"),
    "remote-study": ("person", "people"), "student": ("person", "people"),
}


def photo_class(base: str) -> tuple[str, str]:
    """(bbox class, classify class) of a photo; a mirrored copy `<base>~flip` has its original's."""
    return PHOTO_CLASSES.get(base.split("~")[0], ("other", "people"))


GOLD_PHOTOS = ("cattle-overhead", "op-prairie-herd", "op-cattle-group")
TRIAL_SIZE = len(GOLD_PHOTOS)

PROJECTS: list[dict[str, Any]] = [
    dict(project_id=BOX_PROJECT_ID, name="Farm photos: draw boxes", schema_id="bbox", schema_version=1,
         comparer="bbox_iou", comparer_params={"iou_min": 0.5}, classes=BOX_CLASSES, vendor="Vendor North",
         instructions_md="Draw a box around every animal, person and vehicle. Keep boxes tight."),
    dict(project_id=CLASSIFY_PROJECT_ID, name="Farm photos: what is in it", schema_id="classify",
         schema_version=1, comparer="classify_exact", comparer_params={}, classes=CLASSIFY_CLASSES, vendor="Vendor South",
         instructions_md="Pick the one class that best describes the photo."),
    dict(project_id=MULTI_PROJECT_ID, name="Farm photos: tag everything in it", schema_id="classify",
         schema_version=2, multi_label=True, comparer="tags_jaccard", comparer_params={"jaccard_min": 0.8},
         classes=CLASSIFY_CLASSES, vendor="Vendor South", instructions_md="Tick every class you can see. At least one."),
]
# Real example images per class (a positive photo for some classes), uploaded through the real
# POST .../class-examples route so leases carry presigned example URLs: class -> sample photo.
CLASS_EXAMPLES = {"livestock": "pasture", "horse": "op-rancher-horseback", "crops": "op-leaf-spot",
                  "fence": "op-fence-broken", "people": "student", "cow": "cattle-overhead", "person": "rancher"}
# Local demo rates: high enough that the review and dispute queues fill from a handful of labels.
LOCAL_RATES = dict(double_label_rate=0.25, spot_check_rate=0.5, trial_size=TRIAL_SIZE, lease_seconds=600)


def project_config(spec: dict[str, Any], **over: Any):
    """Build a ProjectConfig from `spec`, passing only the fields this backend version knows.
    HOOK for later UI steps (multi-tag classify@2, class examples, vendor...): add the keys to PROJECTS;
    they are applied automatically as soon as ProjectConfig grows the matching field."""
    from corpus.contracts.interfaces import ProjectConfig
    fields = ProjectConfig.model_fields
    data = {**LOCAL_RATES, **spec, **over}
    if "classes" in data:
        data["classes"] = [dict(id=i, label_en=en, label_es=es, color=col) for i, en, es, col in data["classes"]]
    return ProjectConfig(**{k: v for k, v in data.items() if k in fields})


async def ensure_projects(specs: list[dict[str, Any]]) -> None:
    from corpus.common.db import create_pool
    from corpus.common.projects import create_project
    pool = await create_pool(IDENTITY_DSN, min_size=1, max_size=2)
    try:
        for spec in specs:
            await create_project(pool, project_config(spec))   # ON CONFLICT DO NOTHING
            say(f"project {spec['name']!r} = {spec['project_id']}")
    finally:
        await pool.close()


# ============================================================================ API helpers


class Api:
    def __init__(self, base: str = API):
        self.c = httpx.AsyncClient(base_url=base, timeout=30)

    async def close(self) -> None:
        await self.c.aclose()

    async def req(self, method: str, path: str, worker: UUID, *, admin: bool = False, body: Any = None,
                  idem: bool = False, ok: tuple[int, ...] = (200,)) -> httpx.Response:
        h = {"X-Worker-Id": str(worker)}
        if admin:
            h["X-Admin"] = "1"
        if idem:
            h["Idempotency-Key"] = uuid.uuid4().hex   # same key on every retry below
        for attempt in range(20):
            try:
                r = await self.c.request(method, path, headers=h, json=body)
            except httpx.TransportError:
                r = None
            if r is not None and r.status_code != 503:
                if r.status_code not in ok:
                    raise RuntimeError(f"{method} {path} -> {r.status_code} {r.text[:300]}")
                return r
            await asyncio.sleep(min(0.5 * (attempt + 1), 3))
        raise RuntimeError(f"{method} {path}: API unavailable")

    async def create_worker(self, wid: UUID, name: str, status: str) -> dict:
        r = await self.req("POST", "/v1/admin/workers", ADMIN_ID, admin=True,
                           body={"worker_id": str(wid), "display_name": name, "country": "US", "status": status})
        return r.json()

    async def claim(self, wid: UUID, project: UUID, role: str = "labeler") -> dict | None:
        r = await self.req("POST", "/v1/tasks/claim", wid, body={"project_id": str(project), "role": role},
                           ok=(200, 204))
        return None if r.status_code == 204 else r.json()

    async def submit(self, wid: UUID, lease: dict, payload: dict) -> dict:
        body = {"lease_token": lease["lease_token"], "schema_id": lease["schema_id"],
                "schema_version": lease["schema_version"], "payload": payload}
        return (await self.req("POST", f"/v1/tasks/{lease['task_ref']}/submit", wid, body=body, idem=True)).json()

    async def decide(self, wid: UUID, lease: dict, decision: str, reason: str,
                     corrected: dict | None = None) -> dict:
        body = {"lease_token": lease["lease_token"], "decision": decision, "reason": reason}
        if corrected is not None:
            body["corrected_payload"] = corrected
        return (await self.req("POST", f"/v1/reviews/{lease['task_ref']}/decide", wid, body=body, idem=True)).json()

    async def release(self, wid: UUID, lease: dict) -> None:
        await self.req("POST", f"/v1/tasks/{lease['task_ref']}/release", wid,
                       body={"lease_token": lease["lease_token"]}, idem=True)


async def wait_api(api: Api, timeout_s: float = 120) -> None:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_s:
        try:
            if (await api.c.get("/readyz")).status_code == 200:
                return
        except httpx.TransportError:
            pass
        await asyncio.sleep(1)
    raise SystemExit("API not ready")


# ============================================================================ photos -> real ingest


def photo_files() -> list[tuple[str, Path]]:
    """(base name, path) of the sample photos: the full-size ones (the *-sm variants are skipped) plus a
    mirrored and a cropped copy of each non-gold photo (`<base>~flip`, `<base>~crop`, made with ffmpeg: a different file hash, so ingest
    makes a task for it) so the box project has enough tasks for a whole demo and the smoke check."""
    out = []
    for p in sorted(PHOTOS.glob("*.webp")):
        base = p.name.split(".")[0]
        if base.endswith("-sm") or base not in PHOTO_CLASSES:
            continue
        out.append((base, p))
    flips = Path(os.environ.get("LOCALSEED_TMP", "/tmp/localseed-flips"))
    flips.mkdir(parents=True, exist_ok=True)
    for base, p in list(out):
        if base in GOLD_PHOTOS:
            continue
        for tag, vf in (("flip", "hflip"), ("crop", "crop=iw*0.8:ih*0.8")):
            dst = flips / f"{base}~{tag}.webp"
            if not dst.exists():
                r = subprocess.run([FFMPEG, "-v", "error", "-y", "-i", str(p), "-vf", vf, str(dst)],
                                   capture_output=True, text=True)
                if r.returncode != 0:
                    say(f"note: no {tag} copy of {base}: {r.stderr.strip()[:120]}")
                    continue
            out.append((f"{base}~{tag}", dst))
    return out


def image_size(path: Path) -> tuple[int, int]:
    from corpus.ingest.media import FFPROBE
    r = subprocess.run([FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height", "-of", "json", str(path)], capture_output=True, text=True)
    try:
        s = json.loads(r.stdout)["streams"][0]
        return int(s["width"]), int(s["height"])
    except (ValueError, KeyError, IndexError):
        return 640, 480


def bbox_payload(cls: str, w: int, h: int, side: str = "left") -> dict:
    """One box. side=left/center/right; left and right never overlap (IoU 0) -> a consensus dispute."""
    x0 = {"left": 0.05, "center": 0.2, "right": 0.55}[side]
    bw = 0.6 if side == "center" else 0.4
    return {"boxes": [{"x": round(w * x0), "y": round(h * 0.2), "w": round(w * bw), "h": round(h * 0.6),
                       "cls": cls}]}


def upload_photos(cfg) -> dict[UUID, dict[str, tuple[str, int, int]]]:
    """Upload every sample photo once per project to the vendor-drop bucket (S3 -> SQS -> ingest worker).
    Re-running re-uploads: ingest then finds a duplicate asset but restores the media files, which matters
    because LocalStack keeps no data across restarts. Returns {project: {sha: (base, width, height)}}."""
    from corpus.ingest.aws import Names, client, setup_resources
    setup_resources(cfg)
    s3, names = client("s3", cfg), Names(cfg)
    out: dict[UUID, dict[str, tuple[str, int, int]]] = {}
    files = photo_files()
    if not files:
        raise SystemExit(f"no sample photos found in {PHOTOS}")
    for spec in PROJECTS:
        pid = spec["project_id"]
        out[pid] = {}
        multi = bool(spec.get("multi_label"))   # the tag project: originals only, no trial gold
        for base, path in files:
            if multi and "~" in base:
                continue
            data = path.read_bytes()
            sha = hashlib.sha256(data).hexdigest()
            w, h = image_size(path)
            meta = {"sha256": sha, "project_id": str(pid)}
            if base in GOLD_PHOTOS and not multi:
                box_cls, cls = photo_class(base)
                gold = bbox_payload(box_cls, w, h, "center") if spec["schema_id"] == "bbox" else {"cls": cls}
                meta["gold_answer"] = json.dumps(gold)
            s3.put_object(Bucket=names.vendor_bucket, Key=f"localseed/{pid}/{path.name}", Body=data,
                          ContentType="image/webp", Metadata=meta)
            out[pid][sha] = (base, w, h)
        say(f"uploaded {len(out[pid])} photos for project {pid}" + ("" if multi else f" (gold: {', '.join(GOLD_PHOTOS)})"))
    return out


async def shard_dsns() -> list[str]:
    c = await asyncpg.connect(IDENTITY_DSN)
    try:
        return [r["dsn"] for r in await c.fetch("SELECT dsn FROM shards WHERE state <> 'retired' ORDER BY shard_id")]
    finally:
        await c.close()


async def shard_count(sql: str, *args) -> int:
    n = 0
    for dsn in await shard_dsns():
        c = await asyncpg.connect(dsn)
        try:
            n += await c.fetchval(sql, *args)
        finally:
            await c.close()
    return n


async def wait_ingested(cfg, uploaded: dict[UUID, dict[str, tuple[str, int, int]]], timeout_s: float = 300) -> None:
    """Read-only check that the ingest worker has written every asset row and thumbnail."""
    from botocore.exceptions import ClientError

    from corpus.ingest.aws import Names, client
    s3, media = client("s3", cfg), Names(cfg).media_bucket
    want = {(pid, sha) for pid, m in uploaded.items() for sha in m}
    t0 = time.monotonic()
    while want and time.monotonic() - t0 < timeout_s:
        for pid, sha in list(want):
            rows = await shard_count("SELECT count(*) FROM assets WHERE project_id=$1 AND sha256=$2", pid, sha)
            if not rows:
                continue
            try:
                s3.head_object(Bucket=media, Key=f"thumbs/{sha}.jpg")
            except ClientError:
                continue
            want.discard((pid, sha))
        if want:
            await asyncio.sleep(2)
    if want:
        raise SystemExit(f"ingest did not finish: {len(want)} photo(s) missing after {timeout_s:.0f} s "
                         "(see `make local-logs SERVICE=ingest`)")
    say(f"ingest done: {sum(len(m) for m in uploaded.values())} photo assets ready")


# ============================================================================ seed


WORKERS = [(TEST_ID, "Test labeler", "standard"), (REVIEWER_ID, "Test reviewer", "reviewer"),
           (ADMIN_ID, "Admin", "standard"), (ADMIN2_ID, "Admin two", "standard"),
           # Ana is on probation: every label of hers that is not double-labelled gets a review (behavior.md §4).
           (SEED_LABELER_A, "Seed labeler Ana", "probation"),
           (SEED_LABELER_B, "Seed labeler Ben", "standard"), (SEED_REVIEWER, "Seed reviewer Rita", "reviewer"),
           # Gus labels 3 tasks that are approved at once, then an admin puts him on probation: the recheck of
           # that work reaches Rita, who fails one (a recheck_fail card).
           (SEED_LABELER_C, "Seed labeler Gus", "standard"),
           # Tom starts in his trial and answers one gold photo wrongly: the ladder makes him trial_failed (a real
           # gold history, so the admin's Reinstate names the project itself) and a gold_failed card opens.
           (SEED_TRIAL_FAILED, "Seed trial-failed Tom", "trial"),
           # decisions.md #80: the Workers page has every status to act on (Reinstate on trial_failed and cut_off).
           (SEED_TRIAL, "Seed trainee Fay", "trial"), (SEED_CUTOFF, "Seed cut-off Cal", "cut_off")]


async def premade_labels(api: Api, uploaded: dict[UUID, dict[str, tuple[str, int, int]]]) -> bool:
    """Pre-made labels through the real API, so the review queue (for `reviewer`) and the dispute queue
    (for `admin`) are not empty. Runs once: skipped if Seed labeler Ana already has labels.
    Whether a label is double-labelled or reviewed is decided by the backend from the random label id, so
    Ana labels until enough of each exist (capped, so `test` keeps fresh box tasks)."""
    if await shard_count("SELECT count(*) FROM label_versions WHERE worker_id=$1", SEED_LABELER_A):
        say("pre-made labels already exist: skipped")
        return False
    from corpus.ingest.worker import asset_id_for
    by_asset = {asset_id_for(pid, sha): v for pid, m in uploaded.items() for sha, v in m.items()}

    def payload(project: UUID, lease: dict, second: bool) -> dict:
        base, w, h = by_asset.get(UUID(lease["asset"]["asset_id"]), ("pasture", 640, 480))
        box_cls, cls = photo_class(base)
        if project == BOX_PROJECT_ID:   # second label: a box that does not overlap the first (IoU 0)
            return bbox_payload(box_cls, lease["asset"].get("width") or w, lease["asset"].get("height") or h,
                                "right" if second else "left")
        if second:                      # a different class than the first label
            ids = [c[0] for c in CLASSIFY_CLASSES]
            cls = ids[(ids.index(cls) + 1) % len(ids)]
        return {"cls": cls}

    # 1. Ana labels: box project until >= 3 wait for review and >= 1 for a second label (max 8 labels);
    #    classification project until >= 2 wait for a second label (max 10).
    #    (>= 5 reviews on the box project: Rita rejects one and makes one major fix below.)
    for project, want, cap in ((BOX_PROJECT_ID, {"in_review": 5, "in_consensus": 1}, 12),
                               (CLASSIFY_PROJECT_ID, {"in_consensus": 2}, 10)):
        states: dict[str, int] = {}
        for _ in range(cap):
            if all(states.get(k, 0) >= n for k, n in want.items()):
                break
            lease = await api.claim(SEED_LABELER_A, project)
            if lease is None:
                break
            res = await api.submit(SEED_LABELER_A, lease, payload(project, lease, False))
            states[res["next_state"]] = states.get(res["next_state"], 0) + 1
        say(f"Ana submitted {sum(states.values())} labels on {project}: {states}")

        # 2. Ben gives every pending second label a different answer -> consensus disputes.
        doubles = 0
        while True:
            lease = await api.claim(SEED_LABELER_B, project)
            if lease is None:
                break
            if lease["kind"] != "double_label":
                await api.release(SEED_LABELER_B, lease)
                break
            await api.submit(SEED_LABELER_B, lease, payload(project, lease, True))
            doubles += 1
        say(f"Ben submitted {doubles} disagreeing second labels on {project} (consensus disputes)")

    # 3. Rita rejects one box review (a review_rejected dispute) if that still leaves >= 2 for `reviewer`.
    if await queued_reviews() >= 3:
        lease = await api.claim(SEED_REVIEWER, BOX_PROJECT_ID, role="reviewer")
        if lease is not None:
            await api.decide(SEED_REVIEWER, lease, "reject", "The box misses most of the subject.")
            say("Rita rejected one review")

    # 3b. Rita makes a MAJOR fix (another class on the box) -> a major-fix card with a correction
    #     (Rapid Resolve: use correction / keep original / both wrong), if that still leaves >= 2.
    if await queued_reviews() >= 3:
        lease = await api.claim(SEED_REVIEWER, BOX_PROJECT_ID, role="reviewer")
        if lease is not None:
            under = lease.get("label_under_review") or {}
            ids = [c["id"] for c in (lease.get("project") or {}).get("classes", [])]
            boxes = under.get("boxes") or []
            if boxes and len(ids) > 1:
                other = next(i for i in ids if i != boxes[0]["cls"])
                fixed = {"boxes": [{**boxes[0], "cls": other}, *boxes[1:]]}
                await api.decide(SEED_REVIEWER, lease, "fix", "Wrong class.", corrected=fixed)
                say("Rita made one major fix (a major-fix card)")
            else:
                await api.release(SEED_REVIEWER, lease)

    # 4. Tom (trial) answers one gold photo wrongly -> a gold_failed dispute (deterministic).
    lease = await api.claim(SEED_TRIAL_FAILED, BOX_PROJECT_ID)
    if lease is not None and lease["kind"] == "gold":
        await api.submit(SEED_TRIAL_FAILED, lease, {"boxes": []})
        say("Tom failed one gold photo (gold_failed dispute)")
    return True


async def premade_feedback(api: Api) -> bool:
    """Feedback for the `test` labeler and calls for the `reviewer` account, through the real routes
    (decisions.md #80): while the box project reviews EVERY label (its spot-check rate is set to 1 for
    the three labels and put back), `test` labels three tasks; the `reviewer` account approves one, makes a MINOR fix on one
    (a corrected label with before / after) and rejects one, and `admin` overturns that rejection with a
    note (its \"calls changed by an admin\", and `test` sees the label approved after all). Runs once:
    skipped when `test` already has labels."""
    if await shard_count("SELECT count(*) FROM label_versions WHERE worker_id=$1", TEST_ID):
        say("feedback for `test` already exists: skipped")
        return False
    proj = (await api.req("GET", f"/v1/admin/projects/{BOX_PROJECT_ID}", ADMIN_ID, admin=True)).json()
    rate = proj["spot_check_rate"]
    await api.req("PATCH", f"/v1/admin/projects/{BOX_PROJECT_ID}", ADMIN_ID, admin=True,
                  body={"spot_check_rate": 1.0, "double_label_rate": 0.0})
    labeled = []
    try:
        for i in range(3):
            lease = await api.claim(TEST_ID, BOX_PROJECT_ID)
            if lease is None:
                break
            under = {"boxes": [{"x": 40 + 10 * i, "y": 60, "w": 200, "h": 160, "cls": lease["project"]["classes"][0]["id"]}]}
            res = await api.submit(TEST_ID, lease, under)
            labeled.append((res["task_ref"], under))
    finally:
        await api.req("PATCH", f"/v1/admin/projects/{BOX_PROJECT_ID}", ADMIN_ID, admin=True,
                      body={"spot_check_rate": rate, "double_label_rate": proj["double_label_rate"]})
    todo = ["approve", "fix", "reject"]
    for _ in range(len(labeled) * 4):
        if not todo:
            break
        lease = await api.claim(REVIEWER_ID, BOX_PROJECT_ID, role="reviewer")
        if lease is None:
            break
        mine = next((p for ref, p in labeled if lease.get("label_under_review") == p), None)
        if mine is None:
            await api.release(REVIEWER_ID, lease)       # not one of ours: back to the queue
            continue
        what = todo.pop(0)
        if what == "approve":
            await api.decide(REVIEWER_ID, lease, "approve", "")
        elif what == "fix":
            b = dict(mine["boxes"][0])
            b.update(x=b["x"] + 3, y=b["y"] + 2, w=b["w"] + 4, h=b["h"] + 4)       # still IoU > 0.9: minor
            await api.decide(REVIEWER_ID, lease, "fix", "box_too_tight: a little more of the legs",
                             corrected={"boxes": [b]})
        else:
            await api.decide(REVIEWER_ID, lease, "reject", "wrong_class: that is a calf")
    cards = (await api.req("GET", f"/v1/admin/decisions?kind=review_reject&labeler_id={TEST_ID}", ADMIN_ID,
                           admin=True)).json()["cards"]
    # Runs BEFORE any other review exists (the queue holds only these three), so a failure here is a bug.
    if todo or len(labeled) < 3 or not cards:
        raise RuntimeError(f"feedback seed incomplete: labels={len(labeled)} undone={todo} reject cards={len(cards)}")
    await api.req("POST", f"/v1/admin/decisions/{cards[0]['card_ref']}/resolve", ADMIN_ID, admin=True, idem=True,
                  body={"choice": "overturn", "note": "The animal is a cow: the label was right.", "mode": "detail"})
    say("admin overturned the `reviewer` account's reject of a `test` label (a changed call)")
    say(f"`test` has {len(labeled)} reviewed labels: approved, minor-fixed and one overturned reject")
    return True


async def premade_examples(api: Api, cfg) -> None:
    """A positive example photo for some classes of every project, through the real
    POST /v1/admin/projects/{id}/class-examples route (the key is recorded in the project, leases carry
    presigned URLs). The bytes are put straight to LocalStack (the presigned URL points at the host)."""
    from corpus.common import s3
    client, bucket = s3.s3_client(cfg), s3.media_bucket(cfg)
    files = {b: p for b, p in photo_files()}
    for spec in PROJECTS:
        pid = spec["project_id"]
        proj = (await api.req("GET", f"/v1/admin/projects/{pid}", ADMIN_ID, admin=True)).json()
        have = proj.get("class_examples") or {}
        n = 0
        for cls, base in CLASS_EXAMPLES.items():
            if cls not in {c[0] for c in spec["classes"]} or (have.get(cls) or {}).get("positive") or base not in files:
                continue
            t = (await api.req("POST", f"/v1/admin/projects/{pid}/class-examples", ADMIN_ID, admin=True,
                               body={"class_id": cls, "kind": "positive", "content_type": "image/webp"})).json()
            client.put_object(Bucket=bucket, Key=t["key"], Body=files[base].read_bytes(), ContentType="image/webp")
            n += 1
        say(f"{n} class example photo(s) for {spec['name']!r}")


async def premade_recheck(api: Api) -> bool:
    """A recheck_fail card: Gus labels three box tasks that are approved at once (review rates 0 for those
    three, then put back), an admin puts him on probation, the recheck saga queues his approved work, and
    Rita fails one recheck. Runs once: skipped when Gus already has labels."""
    if await shard_count("SELECT count(*) FROM label_versions WHERE worker_id=$1", SEED_LABELER_C):
        say("recheck demo already exists: skipped")
        return False
    proj = (await api.req("GET", f"/v1/admin/projects/{BOX_PROJECT_ID}", ADMIN_ID, admin=True)).json()
    await api.req("PATCH", f"/v1/admin/projects/{BOX_PROJECT_ID}", ADMIN_ID, admin=True,
                  body={"spot_check_rate": 0.0, "double_label_rate": 0.0})
    try:
        for _ in range(3):
            lease = await api.claim(SEED_LABELER_C, BOX_PROJECT_ID)
            if lease is None:
                break
            cls = lease["project"]["classes"][0]["id"]
            await api.submit(SEED_LABELER_C, lease, {"boxes": [{"x": 30, "y": 30, "w": 160, "h": 120, "cls": cls}]})
    finally:
        await api.req("PATCH", f"/v1/admin/projects/{BOX_PROJECT_ID}", ADMIN_ID, admin=True,
                      body={"spot_check_rate": proj["spot_check_rate"],
                            "double_label_rate": proj["double_label_rate"]})
    w = (await api.req("GET", f"/v1/admin/workers/{SEED_LABELER_C}", ADMIN_ID, admin=True)).json()
    await api.req("POST", f"/v1/admin/workers/{SEED_LABELER_C}/status", ADMIN_ID, admin=True, idem=True,
                  body={"action": "probation", "expected_status_version": w["status_version"],
                        "note": "Seed: a probation puts all past work up for recheck."})
    for _ in range(60):   # the saga starts after the status cache TTL (ladder.py saga_delay_s)
        w = (await api.req("GET", f"/v1/admin/workers/{SEED_LABELER_C}", ADMIN_ID, admin=True)).json()
        if (w.get("saga") or {}).get("queued", 0) >= 1:
            break
        await asyncio.sleep(2)
    else:
        say("note: the recheck saga queued nothing in time: no recheck card")
        return False
    for _ in range(4):
        held = []
        for _ in range(3):
            lease = await api.claim(SEED_REVIEWER, BOX_PROJECT_ID, role="reviewer")
            if lease is None:
                break
            held.append(lease)
        hit = next((le for le in held if le["kind"] == "recheck"), None)
        for le in held:
            if le is not hit:
                await api.release(SEED_REVIEWER, le)
        if hit is not None:
            await api.decide(SEED_REVIEWER, hit, "reject", "wrong_class: that is not what the photo shows.")
            say("Rita failed one recheck of Gus's work (a recheck_fail card)")
            return True
        if not held:
            break
    say("note: no recheck task reached Rita: no recheck card")
    return False


async def queued_reviews() -> int:
    return await shard_count(
        "SELECT count(*) FROM tasks WHERE project_id=$1 AND kind='review' AND state='queued'", BOX_PROJECT_ID)


async def cmd_seed(a) -> None:
    from corpus.common.config import settings
    cfg = settings()
    await ensure_projects(PROJECTS)
    api = Api()
    try:
        await wait_api(api)
        for wid, name, status in WORKERS:
            v = await api.create_worker(wid, name, status)
            say(f"worker {name:<20} {wid} status={v['status']}")
        uploaded = upload_photos(cfg)
        await wait_ingested(cfg, uploaded)
        await premade_feedback(api)       # first: the review queue holds only `test`'s three labels
        fresh = await premade_labels(api, uploaded)
        await premade_recheck(api)
        await premade_examples(api, cfg)
        disputes = (await api.req("GET", "/v1/admin/disputes?limit=1000", ADMIN_ID, admin=True)).json()
        review_waiting = await queued_reviews()
        label_waiting = await shard_count(
            "SELECT count(*) FROM tasks WHERE project_id=$1 AND pool='label' AND state='queued'", BOX_PROJECT_ID)
        say(f"ready: {label_waiting} box tasks to label, {review_waiting} reviews waiting, "
            f"{len(disputes)} open disputes")
        # Post-conditions the sign-in accounts rely on (a fresh stack always meets them).
        problems = [m for ok, m in ((label_waiting >= 3, "fewer than 3 box tasks left for `test`"),
                                    (review_waiting >= 1, "no review waiting for `reviewer`"),
                                    (len(disputes) >= 1, "no open dispute for `admin`")) if not ok]
        if problems and not fresh:   # queues used up since the first seed: tell, do not fail
            say("note: " + "; ".join(problems) + " (`make local-reset && make local` starts over)")
        elif problems:
            raise RuntimeError("; ".join(problems) + " (used up? `make local-reset && make local` starts over)")
    finally:
        await api.close()


# ============================================================================ sim prep


SIM_PROJECT = dict(project_id=SIM_PROJECT_ID, name="Simulated labelers (make local-sim)", schema_id="bbox",
                   schema_version=1, comparer="bbox_iou", comparer_params={},
                   double_label_rate=0.2, spot_check_rate=0.3)


async def cmd_sim_prep(a) -> None:
    from corpus.common.config import settings
    from corpus.ingest.aws import setup_resources
    from corpus.ingest.synth import upload
    from stress import common as C   # the stress test's worker-id scheme, so locust finds its pool

    cfg = settings()
    await ensure_projects([SIM_PROJECT])
    api = Api()
    try:
        await wait_api(api)
        jobs = [("labeler", i, "standard") for i in range(a.labelers)] + \
               [("reviewer", i, "reviewer") for i in range(a.reviewers)]
        await asyncio.gather(*(api.create_worker(UUID(C.worker_uuid(k, i)), f"sim-{k}-{i}", s) for k, i, s in jobs))
        say(f"sim workers: {a.labelers} labelers, {a.reviewers} reviewers")
    finally:
        await api.close()
    queued = await shard_count("SELECT count(*) FROM tasks WHERE project_id=$1 AND pool='label' AND state='queued'",
                               SIM_PROJECT_ID)
    if queued < a.tasks // 2:
        setup_resources(cfg)
        res = await asyncio.to_thread(upload, cfg, SIM_PROJECT_ID, a.tasks, seed=int(time.time()), workers=4)
        say(f"uploaded {len(res['keys'])} synthetic images to the ingest bucket ({queued} tasks were queued)")
    else:
        say(f"{queued} simulated tasks already queued: no upload")


# ============================================================================ main


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m corpus.localseed")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("bootstrap")
    b.add_argument("--shards", type=int, default=int(os.environ.get("SHARDS", "1")))
    sub.add_parser("seed")
    s = sub.add_parser("sim-prep")
    s.add_argument("--labelers", type=int, default=4)
    s.add_argument("--reviewers", type=int, default=2)
    s.add_argument("--tasks", type=int, default=300)
    a = ap.parse_args(argv)
    fn = {"bootstrap": cmd_bootstrap, "seed": cmd_seed, "sim-prep": cmd_sim_prep}[a.cmd]
    try:
        asyncio.run(fn(a))
    except RuntimeError as e:
        print(f"[seed] FAILED: {e}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
