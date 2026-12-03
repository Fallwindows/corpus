"""UI stage steps 2-3 against Postgres: project config columns and defaults, the lease's project brief,
classify@2 consensus, validate_for_project on submit, disputes.project_id, schema re-application."""
from __future__ import annotations

import uuid

import asyncpg
import pytest
import pytest_asyncio

from corpus.common import projects
from corpus.common.errors import InvalidPayload
from corpus.common.ids import parse_task_ref
from corpus.common.migrate import apply_identity, apply_shard
from corpus.common.projects import create_project, get_project
from corpus.contracts.interfaces import (ClaimRequest, ClassExamples, ProjectClass, ProjectConfig,
                                         Role, SubmitRequest, WorkerStatus)
from corpus.core.tasks.tests.helpers import make_env, new_project, seed

pytestmark = pytest.mark.asyncio(loop_scope="session")

CLASSES = [ProjectClass(id="healthy", label_en="Healthy", label_es="Sano", color="#2e9e5b"),
           ProjectClass(id="lame", label_en="Lame", label_es="Cojo", color="#d1495b"),
           ProjectClass(id="thin", label_en="Thin", label_es="Flaco", color="#edae49")]


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def env():
    async with make_env(2) as e:
        yield e


def tags_project(**kw):
    base = dict(schema_id="classify", schema_version=2, comparer="tags_jaccard", multi_label=True,
                classes=CLASSES, instructions_md="Tag *every* condition.", vendor="v1",
                class_examples={"lame": ClassExamples(positive=["ex/lame1.jpg"])})
    base.update(kw)
    return base


async def test_existing_project_rows_get_defaults(env):
    pid = uuid.uuid4()
    # a row written by pre-UI-stage code: only the original columns
    await env.pools.identity.execute(
        "INSERT INTO projects (project_id, name, schema_id, schema_version, comparer) "
        "VALUES ($1,'legacy','bbox',1,'bbox_iou')", pid)
    p = await get_project(env.pools.identity, pid)
    assert p.classes == [] and p.instructions_md == "" and p.multi_label is False
    assert p.status == "active" and p.config_version == 1 and p.class_examples == {}
    assert p.vendor is None and p.updated_at is not None and p.spot_check_rate == 0.10


async def test_create_project_round_trips_new_fields(env):
    p = await new_project(env, **tags_project(config_version=4, status="draft"))
    projects._CACHE.clear()
    got = await get_project(env.pools.identity, p.project_id)
    assert got.classes == CLASSES and got.multi_label is True and got.vendor == "v1"
    assert got.instructions_md == "Tag *every* condition." and got.status == "draft"
    assert got.config_version == 4 and got.class_examples["lame"].positive == ["ex/lame1.jpg"]
    row = await env.pools.identity.fetchrow("SELECT classes, class_examples FROM projects "
                                            "WHERE project_id=$1", p.project_id)
    assert isinstance(row["classes"], list) and row["classes"][1]["label_es"] == "Cojo"


async def test_create_project_refuses_inconsistent_config(env):
    for bad in (dict(schema_id="classify", schema_version=1, multi_label=True),
                dict(schema_id="classify", schema_version=2, multi_label=False),
                dict(schema_id="bbox", schema_version=9)):
        cfg = ProjectConfig(project_id=uuid.uuid4(), name="bad", **bad)
        with pytest.raises(InvalidPayload):
            await create_project(env.pools.identity, cfg)
        assert await env.pools.identity.fetchval(
            "SELECT count(*) FROM projects WHERE project_id=$1", cfg.project_id) == 0


async def test_lease_carries_project_brief_and_classify2_consensus(env):
    p = await new_project(env, **tags_project(double_label_rate=1.0))
    [(_, b, tid)] = await seed(env, p, 1)
    w1, w2 = uuid.uuid4(), uuid.uuid4()
    l1 = await env.engine.claim(w1, ClaimRequest(project_id=p.project_id))
    assert l1.schema_id == "classify" and l1.schema_version == 2
    br = l1.project
    assert br.name == p.name and br.classes == CLASSES and br.multi_label is True
    assert br.instructions_md == "Tag *every* condition." and br.config_version == 1
    assert br.fix_allowed is True and br.class_examples["lame"].positive == ["ex/lame1.jpg"]
    sub = lambda l, tags: SubmitRequest(lease_token=l.lease_token, schema_id="classify",  # noqa: E731
                                        schema_version=2, payload={"tags": tags})
    with pytest.raises(InvalidPayload, match="not a class"):
        await env.engine.submit(w1, l1.task_ref, "bad", sub(l1, ["healthy", "zebra"]))
    with pytest.raises(InvalidPayload):
        await env.engine.submit(w1, l1.task_ref, "dup", sub(l1, ["thin", "thin"]))
    r1, _ = await env.engine.submit(w1, l1.task_ref, "k1", sub(l1, ["lame", "thin", "healthy"]))
    assert r1.next_state == "in_consensus"
    l2 = await env.engine.claim(w2, ClaimRequest(project_id=p.project_id))
    assert l2.kind == "double_label" and l2.project.classes == CLASSES
    # 2/3 < 0.8 -> disagreement -> two disputes, both carrying the project id
    r2, _ = await env.engine.submit(w2, l2.task_ref, "k2", sub(l2, ["lame", "thin"]))
    assert r2.next_state == "disputed"
    pool = await env.pools.shard(await env.router.shard_for_bucket(b))
    pair = await pool.fetchrow("SELECT score, agreed, comparer FROM consensus_pairs WHERE first_task_id=$1", tid)
    assert pair["comparer"] == "tags_jaccard@1" and not pair["agreed"]
    assert pair["score"] == pytest.approx(2 / 3)
    ds = await pool.fetch("SELECT project_id FROM disputes WHERE task_id = ANY($1::uuid[])",
                          [tid, parse_task_ref(l2.task_ref)[1]])
    assert len(ds) == 2 and {d["project_id"] for d in ds} == {p.project_id}


async def test_classify1_brief_and_review_label_is_object(env):
    p = await new_project(env, schema_id="classify", schema_version=1, comparer="classify_exact",
                          classes=CLASSES[:2])
    await seed(env, p, 1)
    lab, rev = uuid.uuid4(), uuid.uuid4()
    env.status.set(lab, WorkerStatus.PROBATION)
    env.status.set(rev, WorkerStatus.REVIEWER)
    l1 = await env.engine.claim(lab, ClaimRequest(project_id=p.project_id))
    assert l1.project.fix_allowed is False and l1.project.multi_label is False
    with pytest.raises(InvalidPayload, match="not a class"):
        await env.engine.submit(lab, l1.task_ref, "x", SubmitRequest(
            lease_token=l1.lease_token, schema_id="classify", schema_version=1,
            payload={"cls": "thin"}))
    await env.engine.submit(lab, l1.task_ref, "y", SubmitRequest(
        lease_token=l1.lease_token, schema_id="classify", schema_version=1, payload={"cls": "lame"}))
    lr = await env.engine.claim(rev, ClaimRequest(project_id=p.project_id, role=Role.REVIEWER))
    assert lr.kind == "review" and lr.label_under_review == {"cls": "lame"}
    assert isinstance(lr.label_under_review, dict)
    j = lr.model_dump(mode="json")
    assert j["label_under_review"] == {"cls": "lame"} and j["project"]["fix_allowed"] is False


async def test_dispute_project_id_trigger_and_backfill(env):
    p = await new_project(env)
    [(aid, b, tid)] = await seed(env, p, 1)
    pool = await env.pools.shard(await env.router.shard_for_bucket(b))
    async with pool.acquire() as c, c.transaction():
        await c.execute("UPDATE tasks SET state='leased', leased_by=$2, lease_expires_at=now() "
                        "+ interval '1 minute', lease_version=1 WHERE task_id=$1", tid, uuid.uuid4())
        await c.execute("UPDATE tasks SET state='submitted', leased_by=NULL, lease_expires_at=NULL "
                        "WHERE task_id=$1", tid)
        await c.execute("UPDATE tasks SET state='disputed' WHERE task_id=$1", tid)
        did = uuid.uuid4()
        # writer that omits project_id (old code / seed SQL): the trigger fills it
        await c.execute("INSERT INTO disputes (dispute_id, bucket, asset_id, task_id, kind) "
                        "VALUES ($1,$2,$3,$4,'gold_failed')", did, b, aid, tid)
    assert await pool.fetchval("SELECT project_id FROM disputes WHERE dispute_id=$1", did) == p.project_id
    # a pre-stage row (NULL) is backfilled when the schema is applied again
    await pool.execute("ALTER TABLE disputes DISABLE TRIGGER disputes_project")
    try:
        await pool.execute("UPDATE disputes SET project_id = NULL WHERE dispute_id=$1", did)
    finally:
        await pool.execute("ALTER TABLE disputes ENABLE TRIGGER disputes_project")
    async with pool.acquire() as c:
        await apply_shard(c)
    assert await pool.fetchval("SELECT project_id FROM disputes WHERE dispute_id=$1", did) == p.project_id
    assert await pool.fetchval("SELECT count(*) FROM pg_indexes WHERE indexname='disputes_queue_idx'") == 1


async def test_schema_reapply_is_idempotent_and_widens_old_reviews_check(env):
    sid = env.pools.shard_ids()[0]
    pool = await env.pools.shard(sid)
    # simulate a pre-stage database: the old decision CHECK and no outcome column
    async with pool.acquire() as c, c.transaction():
        await c.execute("ALTER TABLE reviews DROP CONSTRAINT reviews_fix_outcome_check")
        await c.execute("ALTER TABLE reviews DROP CONSTRAINT reviews_decision_check")
        await c.execute("ALTER TABLE reviews ADD CONSTRAINT reviews_decision_check "
                        "CHECK (decision IN ('approve','reject'))")
        await c.execute("ALTER TABLE reviews DROP COLUMN outcome")
    for _ in range(2):
        async with pool.acquire() as c:
            await apply_shard(c)
        async with env.pools.identity.acquire() as c:
            await apply_identity(c)
    defs = {r["conname"]: r["d"] for r in await pool.fetch(
        "SELECT conname, pg_get_constraintdef(oid) d FROM pg_constraint WHERE conrelid='reviews'::regclass "
        "AND conname IN ('reviews_decision_check','reviews_fix_outcome_check')")}
    assert "fix" in defs["reviews_decision_check"] and "reviews_fix_outcome_check" in defs
    assert await pool.fetchval("SELECT count(*) FROM information_schema.columns WHERE "
                               "table_name='reviews' AND column_name='outcome'") == 1
    # identity tables exist with their constraints
    w = uuid.uuid4()
    await env.pools.identity.execute(
        "INSERT INTO workers (worker_id, display_name, country, timezone) VALUES ($1,'tz','CO','America/Bogota')", w)
    await env.pools.identity.execute("INSERT INTO reviewer_stats (worker_id, calls, upheld, overturned) "
                                     "VALUES ($1, 3, 2, 1)", w)
    with pytest.raises(asyncpg.CheckViolationError):
        await env.pools.identity.execute("UPDATE reviewer_stats SET upheld = 3 WHERE worker_id=$1", w)
    a = uuid.uuid4()
    with pytest.raises(asyncpg.CheckViolationError):
        await env.pools.identity.execute(
            "INSERT INTO admin_audits (audit_id, card_ref, first_admin, first_choice, second_admin) "
            "VALUES ($1,'c1',$2,'a',$2)", uuid.uuid4(), a)
    await env.pools.identity.execute(
        "INSERT INTO admin_audits (audit_id, card_ref, first_admin, first_choice) VALUES ($1,'c1',$2,'a')",
        uuid.uuid4(), a)
