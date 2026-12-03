"""UI stage step 4 against Postgres: admin project create / patch rules (decisions.md #51), claims
skip draft and archived projects, class example uploads, work_url on the lease (#55), and flagged
gold assets are no longer handed out (#54)."""
from __future__ import annotations

import uuid

import pytest
import pytest_asyncio

from corpus.common.errors import (ClassInUse, IdempotencyConflict, InvalidPayload, InvalidState,
                                  NotFound, WorkerNotAllowed)
from corpus.contracts.interfaces import (ClaimRequest, ClassExamples, ClassExampleUploadRequest,
                                         GoldUploadRequest, ProjectClass, ProjectCreate,
                                         ProjectPatch, SubmitRequest, WorkerStatus)
from corpus.core.projects import PgProjectService
from corpus.core.tasks.tests.helpers import make_env, seed

pytestmark = pytest.mark.asyncio(loop_scope="session")

ADMIN = uuid.uuid4()
COW = ProjectClass(id="cow", label_en="Cow", label_es="Vaca", color="#1f6feb")
CALF = ProjectClass(id="calf", label_en="Calf", label_es="Becerro", color="#e4572e")
BULL = ProjectClass(id="bull", label_en="Bull", label_es="Toro", color="#333333")


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def env():
    async with make_env(2) as e:
        e.projects = PgProjectService(e.pools, e.cfg)
        yield e


def bbox(**kw) -> ProjectCreate:
    base = dict(name="Pasture", schema_id="bbox", schema_version=1, classes=[COW, CALF, BULL],
                trial_size=2)
    base.update(kw)
    return ProjectCreate(**base)


async def create(env, **kw):
    p, replayed = await env.projects.create(ADMIN, uuid.uuid4().hex, bbox(**kw))
    assert not replayed
    return p


# --------------------------------------------------------------------------- create


async def test_create_defaults_and_idempotency(env):
    key = uuid.uuid4().hex
    p, rep = await env.projects.create(ADMIN, key, bbox())
    assert not rep and p.status == "draft" and p.comparer == "bbox_iou" and p.config_version == 1
    assert p.multi_label is False
    again, rep2 = await env.projects.create(ADMIN, key, bbox())
    assert rep2 and again.project_id == p.project_id
    with pytest.raises(IdempotencyConflict):
        await env.projects.create(ADMIN, key, bbox(name="Other"))
    other_admin, _ = await env.projects.create(uuid.uuid4(), key, bbox())
    assert other_admin.project_id != p.project_id          # the id is per (admin, key)
    assert (await env.projects.get(p.project_id)).name == "Pasture"
    assert p.project_id in {x.project_id for x in await env.projects.list("draft")}
    assert p.project_id not in {x.project_id for x in await env.projects.list("active")}


async def test_create_rejects_bad_config(env):
    with pytest.raises(InvalidPayload):
        await env.projects.create(ADMIN, "k1", bbox(schema_id="nope"))
    with pytest.raises(InvalidPayload):
        await env.projects.create(ADMIN, "k2", bbox(comparer="classify_exact"))
    with pytest.raises(InvalidPayload):
        await env.projects.create(ADMIN, "k3", bbox(comparer_params={"iou_min": 2}))
    t, _ = await env.projects.create(ADMIN, uuid.uuid4().hex, bbox(
        schema_id="classify", schema_version=2, classes=[COW, CALF]))
    assert t.comparer == "tags_jaccard" and t.multi_label is True   # inferred from the schema
    with pytest.raises(InvalidPayload):
        await env.projects.create(ADMIN, "k4", bbox(schema_id="classify", schema_version=1,
                                                     multi_label=True))


# --------------------------------------------------------------------------- patch rules


async def test_immutable_fields(env):
    p = await create(env)
    for f, v in (("schema_id", "segment"), ("schema_version", 2), ("comparer", "classify_exact"),
                 ("multi_label", True)):
        with pytest.raises(InvalidPayload, match="cannot change"):
            await env.projects.patch(ADMIN, p.project_id, ProjectPatch(**{f: v}))
    # the current value is accepted (a client may send the whole object back): a no-op
    same = await env.projects.patch(ADMIN, p.project_id, ProjectPatch(
        schema_id="bbox", schema_version=1, comparer="bbox_iou", multi_label=False))
    assert same.config_version == 1


async def test_patch_bumps_config_version_only_on_change(env):
    p = await create(env)
    a = await env.projects.patch(ADMIN, p.project_id, ProjectPatch(instructions_md="Box cows."))
    assert a.config_version == 2 and a.instructions_md == "Box cows."
    b = await env.projects.patch(ADMIN, p.project_id, ProjectPatch(instructions_md="Box cows."))
    assert b.config_version == 2                          # retried PATCH: no-op
    # stale expected version: refused only when the patch changes something
    assert (await env.projects.patch(ADMIN, p.project_id, ProjectPatch(
        instructions_md="Box cows.", expected_config_version=1))).config_version == 2
    with pytest.raises(InvalidState, match="config_version"):
        await env.projects.patch(ADMIN, p.project_id, ProjectPatch(
            name="New", expected_config_version=1))
    c = await env.projects.patch(ADMIN, p.project_id, ProjectPatch(
        name="New", vendor="Ranch co", expected_config_version=2, spot_check_rate=0.5))
    assert (c.config_version, c.name, c.vendor, c.spot_check_rate) == (3, "New", "Ranch co", 0.5)
    d = await env.projects.patch(ADMIN, p.project_id, ProjectPatch(vendor=None))
    assert d.vendor is None and d.config_version == 4
    with pytest.raises(InvalidPayload, match="null"):
        await env.projects.patch(ADMIN, p.project_id, ProjectPatch(name=None))
    with pytest.raises(NotFound):
        await env.projects.patch(ADMIN, uuid.uuid4(), ProjectPatch(name="x"))


async def test_status_and_trial_size_rules(env):
    p = await create(env)
    p = await env.projects.patch(ADMIN, p.project_id, ProjectPatch(trial_size=5))
    assert p.trial_size == 5                               # draft: allowed
    p = await env.projects.patch(ADMIN, p.project_id, ProjectPatch(status="active"))
    with pytest.raises(InvalidState, match="trial_size"):
        await env.projects.patch(ADMIN, p.project_id, ProjectPatch(trial_size=6))
    with pytest.raises(InvalidState, match="draft"):
        await env.projects.patch(ADMIN, p.project_id, ProjectPatch(status="draft"))
    p = await env.projects.patch(ADMIN, p.project_id, ProjectPatch(status="archived"))
    p = await env.projects.patch(ADMIN, p.project_id, ProjectPatch(status="active"))
    assert p.status == "active"


async def test_classes_add_rename_reorder_but_not_remove_when_used(env):
    p = await create(env)
    renamed = COW.model_copy(update={"label_es": "Vaca lechera", "color": "#000000"})
    q = await env.projects.patch(ADMIN, p.project_id, ProjectPatch(classes=[CALF, renamed, BULL]))
    assert [c.id for c in q.classes] == ["calf", "cow", "bull"] and q.classes[1].label_es == "Vaca lechera"
    # an unused class can be removed (its examples go with it)
    await env.pools.identity.execute(
        "UPDATE projects SET class_examples=$2 WHERE project_id=$1", p.project_id,
        {"bull": {"positive": ["k/b.jpg"], "negative": []}, "cow": {"positive": [], "negative": []}})
    q = await env.projects.patch(ADMIN, p.project_id, ProjectPatch(classes=[CALF, renamed]))
    assert [c.id for c in q.classes] == ["calf", "cow"] and "bull" not in q.class_examples
    # a class named by a label: 409 CLASS_IN_USE
    (aid, b, tid), = await seed(env, q, 1)
    pool = await env.pools.shard(await env.router.shard_for_bucket(b))
    await pool.execute(
        "INSERT INTO label_versions (label_id, task_id, bucket, asset_id, project_id, worker_id, "
        "lease_version, schema_id, schema_version, payload, idempotency_key) "
        "VALUES ($1,$2,$3,$4,$5,$6,1,'bbox',1,$7,'k')", uuid.uuid4(), tid, b, aid, p.project_id,
        uuid.uuid4(), {"boxes": [{"x": 1, "y": 1, "w": 2, "h": 2, "cls": "calf"}]})
    with pytest.raises(ClassInUse):
        await env.projects.patch(ADMIN, p.project_id, ProjectPatch(classes=[renamed]))
    # a class named only by a gold answer: also in use
    await seed(env, q, 1, gold_answer={"boxes": [{"x": 1, "y": 1, "w": 2, "h": 2, "cls": "cow"}]},
               with_task=False)
    with pytest.raises(ClassInUse):
        await env.projects.patch(ADMIN, p.project_id, ProjectPatch(classes=[CALF]))
    assert [c.id for c in (await env.projects.get(p.project_id)).classes] == ["calf", "cow"]


async def test_class_used_only_by_a_correction_is_in_use(env):
    p = await create(env, classes=[COW, CALF])
    (aid, b, tid), = await seed(env, p, 1)
    pool = await env.pools.shard(await env.router.shard_for_bucket(b))
    lid, rid, rtid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    labeler, reviewer = uuid.uuid4(), uuid.uuid4()
    async with pool.acquire() as c, c.transaction():
        await c.execute(
            "INSERT INTO label_versions (label_id, task_id, bucket, asset_id, project_id, worker_id, "
            "lease_version, schema_id, schema_version, payload, idempotency_key) "
            "VALUES ($1,$2,$3,$4,$5,$6,1,'bbox',1,$7,'k')", lid, tid, b, aid, p.project_id, labeler,
            {"boxes": [{"x": 1, "y": 1, "w": 2, "h": 2, "cls": "cow"}]})
        await c.execute(
            "INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, parent_task_id) "
            "VALUES ($1,$2,$3,$4,'review','approved',$5)", rtid, b, aid, p.project_id, tid)
        await c.execute(
            "INSERT INTO reviews (review_id, review_task_id, reviewed_task_id, label_id, bucket, "
            "reviewer_id, labeler_id, decision, outcome, idempotency_key) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,'fix','approve','k')", rid, rtid, tid, lid, b, reviewer,
            labeler)
        await c.execute(
            "INSERT INTO label_corrections (correction_id, bucket, task_id, label_id, review_id, "
            "reviewer_id, payload, score) VALUES ($1,$2,$3,$4,$5,$6,$7,0.95)", uuid.uuid4(), b, tid,
            lid, rid, reviewer, {"boxes": [{"x": 1, "y": 1, "w": 2, "h": 2, "cls": "calf"}]})
    with pytest.raises(ClassInUse):
        await env.projects.patch(ADMIN, p.project_id, ProjectPatch(classes=[COW]))


# --------------------------------------------------------------------------- class examples


async def test_class_example_uploads(env):
    p = await create(env)
    keys = []
    for i in range(3):
        t = await env.projects.class_example_upload(p.project_id, ClassExampleUploadRequest(
            class_id="calf", kind="positive", content_type="image/webp"))
        assert t.key.startswith(f"class-examples/{p.project_id}/") and t.key.endswith(".webp")
        assert t.config_version == 2 + i and "X-Amz-Signature" in t.upload_url
        assert t.headers == {"Content-Type": "image/webp"}
        keys.append(t.key)
    with pytest.raises(InvalidState, match="3 positive"):
        await env.projects.class_example_upload(p.project_id, ClassExampleUploadRequest(
            class_id="calf", kind="positive", content_type="image/png"))
    neg = await env.projects.class_example_upload(p.project_id, ClassExampleUploadRequest(
        class_id="calf", kind="negative", content_type="image/png"))
    with pytest.raises(InvalidPayload):
        await env.projects.class_example_upload(p.project_id, ClassExampleUploadRequest(
            class_id="horse", kind="negative", content_type="image/png"))
    got = await env.projects.get(p.project_id)
    assert got.class_examples["calf"].positive == keys and got.class_examples["calf"].negative == [neg.key]
    # PATCH may remove a key, never add one
    q = await env.projects.patch(ADMIN, p.project_id, ProjectPatch(class_examples={
        "calf": ClassExamples(positive=keys[1:], negative=[neg.key])}))
    assert q.class_examples["calf"].positive == keys[1:]
    with pytest.raises(InvalidPayload, match="added through"):
        await env.projects.patch(ADMIN, p.project_id, ProjectPatch(class_examples={
            "calf": ClassExamples(positive=[*keys[1:], "other/key.jpg"])}))


async def test_gold_upload_validates_answer(env):
    p = await create(env)
    with pytest.raises(InvalidPayload):
        await env.projects.gold_upload(p.project_id, GoldUploadRequest(
            filename="a.jpg", content_type="image/jpeg", sha256="a" * 64,
            gold_answer={"boxes": [{"x": 1, "y": 1, "w": 2, "h": 2, "cls": "horse"}]}))
    with pytest.raises(InvalidPayload):
        await env.projects.gold_upload(p.project_id, GoldUploadRequest(
            filename="a.jpg", content_type="image/jpeg", sha256="a" * 64, gold_answer={"cls": "cow"}))
    with pytest.raises(NotFound):
        await env.projects.gold_upload(uuid.uuid4(), GoldUploadRequest(
            filename="a.jpg", content_type="image/jpeg", sha256="a" * 64, gold_answer={"boxes": []}))


# --------------------------------------------------------------------------- the lease


async def test_claims_skip_draft_and_archived_projects(env):
    p = await create(env, status="draft")
    await seed(env, p, 2)
    w = uuid.uuid4()
    env.status.set(w, WorkerStatus.STANDARD)
    assert await env.engine.claim(w, ClaimRequest(project_id=p.project_id)) is None
    # the cut-off worker still learns they may not claim (permission before the status check)
    bad = uuid.uuid4()
    env.status.set(bad, WorkerStatus.CUT_OFF)
    with pytest.raises(WorkerNotAllowed):
        await env.engine.claim(bad, ClaimRequest(project_id=p.project_id))
    await env.projects.patch(ADMIN, p.project_id, ProjectPatch(status="active"))  # drops the cache
    lease = await env.engine.claim(w, ClaimRequest(project_id=p.project_id))
    assert lease is not None and lease.project.config_version == 2
    # work_url: the work rendition when the asset has one, else the original (#55)
    sha = await (await env.pools.shard(await env.router.shard_for_bucket(
        int(lease.task_ref[1:4], 16)))).fetchval(
        "SELECT sha256 FROM assets WHERE asset_id=$1", lease.asset.asset_id)
    assert lease.asset.work_url == lease.asset.media_url == f"orig/{sha}"
    await env.projects.patch(ADMIN, p.project_id, ProjectPatch(status="archived"))
    assert await env.engine.claim(w, ClaimRequest(project_id=p.project_id)) is None
    # archived: review / recheck work still goes on (sagas wait on it)
    (aid, b, _), = await seed(env, p, 1, with_task=False)
    pool = await env.pools.shard(await env.router.shard_for_bucket(b))
    parent, rid = uuid.uuid4(), uuid.uuid4()
    await pool.execute("INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state) "
                       "VALUES ($1,$2,$3,$4,'label','in_review')", parent, b, aid, p.project_id)
    await pool.execute("INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, "
                       "parent_task_id, excluded_workers) VALUES ($1,$2,$3,$4,'review','queued',$5,$6)",
                       rid, b, aid, p.project_id, parent, [w])
    rev = uuid.uuid4()
    env.status.set(rev, WorkerStatus.REVIEWER)
    from corpus.contracts.interfaces import Role
    r = await env.engine.claim(rev, ClaimRequest(project_id=p.project_id, role=Role.REVIEWER))
    assert r is not None and r.kind.value == "review"
    assert await env.engine.claim(rev, ClaimRequest(project_id=p.project_id)) is None   # labeling


async def test_lease_work_url_uses_the_work_rendition(env):
    p = await create(env, status="active")
    (aid, b, _), = await seed(env, p, 1)
    pool = await env.pools.shard(await env.router.shard_for_bucket(b))
    await pool.execute("UPDATE assets SET renditions = renditions || '{\"work\": \"work/x.webp\"}' "
                       "WHERE asset_id=$1", aid)
    w = uuid.uuid4()
    env.status.set(w, WorkerStatus.STANDARD)
    lease = await env.engine.claim(w, ClaimRequest(project_id=p.project_id))
    assert lease.asset.work_url == "work/x.webp" and lease.asset.media_url.startswith("orig/")
    from corpus.api.app import presign_lease
    signed = presign_lease(lease, env.cfg, fn=lambda k: f"https://signed/{k}")
    assert signed.asset.work_url == "https://signed/work/x.webp"


async def test_flagged_gold_is_not_handed_out(env):
    """decisions.md #54: allocation skips flagged gold assets and a queued gold task on a flagged
    asset is never claimed; the trial still gets trial_size live gold items."""
    p = await create(env, status="active", trial_size=2, classes=[COW])
    gold = {"boxes": [{"x": 1, "y": 1, "w": 2, "h": 2, "cls": "cow"}]}
    assets = await seed(env, p, 3, gold_answer=gold, with_task=False)
    w = uuid.uuid4()
    env.status.set(w, WorkerStatus.TRIAL)
    first = await env.engine.claim(w, ClaimRequest(project_id=p.project_id))
    assert first is not None and first.kind.value == "gold"
    allocated = await _gold_assets(env, w)
    assert len(allocated) == 2
    # flag the OTHER allocated (still queued) gold asset
    other = next(a for a in allocated if a != first.asset.asset_id)
    b = next(bk for aid, bk, _ in assets if aid == other)
    pool = await env.pools.shard(await env.router.shard_for_bucket(b))
    await pool.execute("UPDATE assets SET gold_flagged=true WHERE asset_id=$1", other)
    await env.engine.submit(w, first.task_ref, "k1", SubmitRequest(
        lease_token=first.lease_token, schema_id="bbox", schema_version=1, payload=gold))
    second = await env.engine.claim(w, ClaimRequest(project_id=p.project_id))
    assert second is not None and second.asset.asset_id not in (other, first.asset.asset_id)
    assert len(await _gold_assets(env, w)) == 3            # a replacement was allocated
    assert await env.engine.claim(w, ClaimRequest(project_id=p.project_id)) is None


async def _gold_assets(env, w):
    out = []
    for sid in env.pools.shard_ids():
        out += [r["asset_id"] for r in await (await env.pools.shard(sid)).fetch(
            "SELECT asset_id FROM tasks WHERE assigned_worker=$1 AND kind='gold'", w)]
    return out
