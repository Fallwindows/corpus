"""I13: the export file agrees with the database. One real scenario (labels, reviews, admin decisions),
a real export job into a memory sink, then one seeded violation per clause: the checker must say so.
Without the self-tests a green export check proves nothing."""
from __future__ import annotations

import json
import uuid
from uuid import UUID

import pytest
import pytest_asyncio

from corpus.contracts.interfaces import ExportRequest
from corpus.core.export import MemorySink, PgExportService
from tests.invariants.check import check_export
from tests.invariants.harness import make_env, run_scenario

pytestmark = pytest.mark.asyncio(loop_scope="module")


async def _approved_with_correction(env, project_id: UUID, bucket: int, *, applied: bool = True,
                                    excluded: bool = False) -> UUID:
    """An approved label task whose reviewer's minor fix (applied) or overruled major fix is stored."""
    pool = await env.pools.shard(await env.router.shard_for_bucket(bucket))
    asset, task, rtask, label, review, corr = (uuid.uuid4() for _ in range(6))
    labeler, reviewer = uuid.uuid4(), uuid.uuid4()
    async with pool.acquire() as c, c.transaction():
        await c.execute("INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes) "
                        "VALUES ($1,$2,$3,$4,'k','image',1)", asset, f"{bucket:03x}{uuid.uuid4().hex}{'0' * 29}", bucket, project_id)
        await c.execute("INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, lease_version) "
                        "VALUES ($1,$2,$3,$4,'label','approved',1)", task, bucket, asset, project_id)
        await c.execute("INSERT INTO label_versions (label_id, task_id, bucket, asset_id, project_id, worker_id, "
                        "lease_version, schema_id, schema_version, payload, idempotency_key) "
                        "VALUES ($1,$2,$3,$4,$5,$6,1,'freeform',1,$7,'k')", label, task, bucket, asset, project_id,
                        labeler, {"text": "original"})
        await c.execute("INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, parent_task_id, "
                        "excluded_workers, lease_version) VALUES ($1,$2,$3,$4,'review','approved',$5,$6,1)",
                        rtask, bucket, asset, project_id, task, [labeler])
        await c.execute("INSERT INTO reviews (review_id, review_task_id, reviewed_task_id, label_id, bucket, "
                        "reviewer_id, labeler_id, decision, outcome, idempotency_key) "
                        "VALUES ($1,$2,$3,$4,$5,$6,$7,'fix',$8,'r')", review, rtask, task, label, bucket, reviewer,
                        labeler, "approve" if applied else "reject")
        await c.execute("INSERT INTO label_corrections (correction_id, bucket, task_id, label_id, review_id, "
                        "reviewer_id, payload, score) VALUES ($1,$2,$3,$4,$5,$6,$7,0.5)", corr, bucket, task, label,
                        review, reviewer, {"text": "corrected"})
        if excluded:
            await c.execute("INSERT INTO export_exclusions (label_id, bucket, reason) VALUES ($1,$2,'recheck')", label, bucket)
    return task


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def world(tmp_path_factory):
    async with make_env(4, run_dir=tmp_path_factory.mktemp("exp_run")) as env:
        project, *_ = await run_scenario(env, n_tasks=60, seed=3)
        pid = project.project_id
        t_applied = await _approved_with_correction(env, pid, 7, applied=True)
        t_overruled = await _approved_with_correction(env, pid, 9, applied=False)
        t_excluded = await _approved_with_correction(env, pid, 11, applied=False, excluded=True)
        sinks: list[MemorySink] = []

        def factory(_p, _j):
            sinks.append(MemorySink())
            return sinks[-1]
        svc = PgExportService(env.pools, env.router, env.cfg, sink_factory=factory, page_size=3)
        job, _ = await svc.create(uuid.uuid4(), "k1", ExportRequest(project_id=pid))
        await svc.wait(job.job_id)
        done = await svc.get(job.job_id)
        assert done.status == "done", done.error
        lines = bytes(sinks[0].data).decode().splitlines()
        yield env, pid, lines, dict(applied=t_applied, overruled=t_overruled, excluded=t_excluded), done
        await svc.close()


def by_task(lines):
    return {json.loads(x)["task_id"]: json.loads(x) for x in lines}


async def run(env, lines, pid):
    return await check_export(env.identity_dsn, lines, pid)


async def test_real_export_is_clean_and_picks_the_right_labels(world):
    env, pid, lines, t, job = world
    rep = await run(env, lines, pid)
    assert rep.ok, rep.summary()
    got = by_task(lines)
    assert len(lines) == job.rows > 10 and rep.stats["export_lines"] == len(lines)
    assert got[str(t["applied"])]["source"] == "correction" and got[str(t["applied"])]["label"] == {"text": "corrected"}
    assert got[str(t["overruled"])]["source"] == "original" and got[str(t["overruled"])]["label"] == {"text": "original"}
    assert str(t["excluded"]) not in got
    assert all(json.loads(x)["export_version"] == 1 for x in lines)
    ids = [json.loads(x)["task_id"] for x in lines]
    assert len(ids) == len(set(ids))


# ----------------------------------------------------------------------- seeded violations


async def _violates(env, lines, pid, needle: str):
    rep = await run(env, lines, pid)
    assert not rep.ok and any(v.invariant == "I13" and needle in v.detail for v in rep.violations), rep.summary()


def _edit(lines, i, fn):
    d = json.loads(lines[i])
    fn(d)
    return lines[:i] + [json.dumps(d)] + lines[i + 1:]


async def test_seeded_worker_id_in_a_line(world):
    env, pid, lines, *_ = world
    wid = await env.pools.identity.fetchval("SELECT worker_id FROM workers LIMIT 1")
    await _violates(env, _edit(lines, 0, lambda d: d["label"].update(note=f"by {wid}")), pid, "worker, reviewer or admin id")
    await _violates(env, _edit(lines, 0, lambda d: d["label"].update(note=f"by {wid.hex}")), pid, "worker, reviewer or admin id")


async def test_seeded_stray_uuid(world):
    env, pid, lines, *_ = world
    await _violates(env, _edit(lines, 0, lambda d: d["label"].update(note=str(uuid.uuid4()))), pid, "not project, task or asset")


async def test_seeded_extra_or_missing_field(world):
    env, pid, lines, *_ = world
    await _violates(env, _edit(lines, 0, lambda d: d.update(labeler="x")), pid, "export_version 1 fields")
    await _violates(env, _edit(lines, 0, lambda d: d.update(export_version=2)), pid, "export_version 1 fields")


async def test_seeded_unapproved_task_exported(world):
    env, pid, lines, *_ = world
    tid = None
    for sid in env.pools.shard_ids():
        r = await (await env.pools.shard(sid)).fetchrow(
            "SELECT t.task_id FROM tasks t WHERE t.state <> 'approved' AND t.project_id = $1 LIMIT 1", pid)
        if r:
            tid = r["task_id"]
            break
    assert tid is not None
    bad = _edit(lines, 0, lambda d: d.update(task_id=str(tid)))
    await _violates(env, bad, pid, "not approved work")
    await _violates(env, bad, pid, "missing from the export")


async def test_seeded_original_instead_of_the_applied_correction(world):
    env, pid, lines, t, _ = world
    i = next(k for k, x in enumerate(lines) if json.loads(x)["task_id"] == str(t["applied"]))
    await _violates(env, _edit(lines, i, lambda d: d.update(source="original", label={"text": "original"})), pid,
                    "label the rule picks")


async def test_seeded_applied_correction_for_an_overruled_one(world):
    env, pid, lines, t, _ = world
    i = next(k for k, x in enumerate(lines) if json.loads(x)["task_id"] == str(t["overruled"]))
    await _violates(env, _edit(lines, i, lambda d: d.update(source="correction", label={"text": "corrected"})), pid,
                    "label the rule picks")


async def test_seeded_excluded_label_exported(world):
    env, pid, lines, t, _ = world
    extra = json.dumps({**json.loads(lines[0]), "task_id": str(t["excluded"])})
    await _violates(env, lines + [extra], pid, "not approved work (or whose label is excluded)")


async def test_seeded_missing_and_duplicate_lines(world):
    env, pid, lines, *_ = world
    await _violates(env, lines[1:], pid, "missing from the export")
    await _violates(env, lines + [lines[0]], pid, "more than once")
