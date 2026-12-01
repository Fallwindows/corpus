"""The checker must (a) pass a clean end-to-end run and (b) catch one seeded violation per
invariant. Without (b) a green checker proves nothing.

One module-scoped cluster runs a real scenario (labels, double labels, reviews, rejections, admin
decisions, probation/cut-off sagas). Each test injects ONE violation (direct SQL, maintenance
mode where the table is append-only, or a doctored copy of the run artefacts), asserts the checker
reports it, and undoes it.
"""
from __future__ import annotations

import json
import shutil
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import pytest_asyncio

from corpus.common.db import maintenance
from tests.invariants.check import check
from tests.invariants.harness import make_env, run_scenario, write_metrics

pytestmark = pytest.mark.asyncio(loop_scope="module")


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def env(tmp_path_factory):
    rd = tmp_path_factory.mktemp("chk_run")
    async with make_env(4, run_dir=rd) as e:
        await run_scenario(e, n_tasks=60, seed=0)
        yield e


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def baseline(env):
    # metrics: rebuild from the outbox itself (every event published by the scenario pump)
    ids = []
    for sid in env.pools.shard_ids():
        ids += [str(r["event_id"]) for r in await (await env.pools.shard(sid)).fetch(
            "SELECT event_id FROM outbox")]
    (env.run_dir / "metrics.json").write_text(json.dumps(
        {"counts": {}, "deliveries": len(ids), "duplicates": 0, "event_ids": ids}))
    rep = await check(env.identity_dsn, env.run_dir)
    assert rep.ok, rep.summary()
    assert not rep.extra, rep.summary()
    return rep


def copy_run(env, tmp_path: Path) -> Path:
    d = tmp_path / "run"
    shutil.copytree(env.run_dir, d)
    return d


async def one(env, sql: str, *args, shard: str | None = None):
    for sid in ([shard] if shard else env.pools.shard_ids()):
        r = await (await env.pools.shard(sid)).fetchrow(sql, *args)
        if r is not None:
            return sid, r
    raise AssertionError(f"no row for {sql}")


@asynccontextmanager
async def maint(env, sid):
    pool = await env.pools.shard(sid)
    async with pool.acquire() as c:
        async with maintenance(c):
            yield c


def acks(d: Path) -> list[dict]:
    return [json.loads(l) for l in (d / "acks.jsonl").read_text().splitlines() if l.strip()]


def append_ack(d: Path, rec: dict) -> None:
    with open(d / "acks.jsonl", "a") as f:
        f.write(json.dumps(rec) + "\n")


async def test_clean_run_passes(env, baseline):
    assert baseline.stats["acks"] > 100
    assert baseline.quiescent


async def test_I1_lost_ack(env, baseline, tmp_path):
    d = copy_run(env, tmp_path)
    a = next(x for x in acks(d) if x["op"] == "submit")
    append_ack(d, {**a, "label_id": str(uuid.uuid4()), "key": "lost", "replay": False})
    rep = await check(env.identity_dsn, d)
    assert "I1" in rep.by_invariant(), rep.summary()


async def test_I2_replay_body_differs(env, baseline, tmp_path):
    d = copy_run(env, tmp_path)
    a = next(x for x in acks(d) if x["op"] == "review")
    append_ack(d, {**a, "replay": True, "body_hash": "0" * 64})
    rep = await check(env.identity_dsn, d)
    assert "I2" in rep.by_invariant(), rep.summary()


async def test_I3_two_winners_in_acks(env, baseline, tmp_path):
    d = copy_run(env, tmp_path)
    a = next(x for x in acks(d) if x["op"] == "claim")
    append_ack(d, {**a, "worker": str(uuid.uuid4())})
    rep = await check(env.identity_dsn, d)
    assert rep.by_invariant().get("I3", 0) >= 2, rep.summary()   # offline + leases-row check


async def test_I3_lease_version_without_lease_row(env, baseline):
    sid, r = await one(env, "SELECT task_id FROM tasks WHERE kind='label' AND state='approved' LIMIT 1")
    async with maint(env, sid) as c:
        await c.execute("UPDATE tasks SET lease_version = lease_version + 7 WHERE task_id=$1", r["task_id"])
    try:
        rep = await check(env.identity_dsn)
        assert "I3" in rep.by_invariant(), rep.summary()
    finally:
        async with maint(env, sid) as c:
            await c.execute("UPDATE tasks SET lease_version = lease_version - 7 WHERE task_id=$1",
                            r["task_id"])


async def test_I4_review_child_not_excluding_labeler(env, baseline):
    sid, r = await one(env, "SELECT task_id, excluded_workers FROM tasks WHERE kind='review' LIMIT 1")
    async with maint(env, sid) as c:
        await c.execute("UPDATE tasks SET excluded_workers='{}' WHERE task_id=$1", r["task_id"])
    try:
        rep = await check(env.identity_dsn)
        assert "I4" in rep.by_invariant(), rep.summary()
    finally:
        async with maint(env, sid) as c:
            await c.execute("UPDATE tasks SET excluded_workers=$2 WHERE task_id=$1", r["task_id"],
                            r["excluded_workers"])


async def test_I5_task_stuck_submitted(env, baseline):
    sid, r = await one(env, "SELECT task_id FROM tasks WHERE kind='review' AND state='approved' LIMIT 1")
    async with maint(env, sid) as c:
        await c.execute("UPDATE tasks SET state='submitted' WHERE task_id=$1", r["task_id"])
    try:
        rep = await check(env.identity_dsn)
        assert "I5" in rep.by_invariant(), rep.summary()
    finally:
        async with maint(env, sid) as c:
            await c.execute("UPDATE tasks SET state='approved' WHERE task_id=$1", r["task_id"])


async def test_I6_bucket_active_on_two_shards(env, baseline):
    pool = await env.pools.shard("shard-1")
    await pool.execute("INSERT INTO owned_buckets (bucket, state, epoch) VALUES (0,'active',1)")
    try:
        rep = await check(env.identity_dsn)
        assert "I6" in rep.by_invariant(), rep.summary()
    finally:
        await pool.execute("DELETE FROM owned_buckets WHERE bucket=0")


async def test_I6_stray_rows(env, baseline):
    sid, r = await one(env, "SELECT task_id, bucket FROM tasks WHERE kind='label' LIMIT 1")
    async with maint(env, sid) as c:
        await c.execute("UPDATE owned_buckets SET state='fenced' WHERE bucket=$1", r["bucket"])
    try:
        rep = await check(env.identity_dsn)
        assert "I6" in rep.by_invariant(), rep.summary()
    finally:
        async with maint(env, sid) as c:
            await c.execute("UPDATE owned_buckets SET state='active' WHERE bucket=$1", r["bucket"])


async def test_I7_unpublished_and_missing_from_topic(env, baseline, tmp_path):
    sid, r = await one(env, "SELECT seq, event_id FROM outbox LIMIT 1")
    pool = await env.pools.shard(sid)
    await pool.execute("UPDATE outbox SET published_at=NULL WHERE seq=$1", r["seq"])
    try:
        rep = await check(env.identity_dsn)
        assert "I7" in rep.by_invariant(), rep.summary()
    finally:
        await pool.execute("UPDATE outbox SET published_at=now() WHERE seq=$1", r["seq"])
    d = copy_run(env, tmp_path)
    m = json.loads((d / "metrics.json").read_text())
    m["event_ids"] = [x for x in m["event_ids"] if x != str(r["event_id"])]
    (d / "metrics.json").write_text(json.dumps(m))
    rep = await check(env.identity_dsn, d)
    assert "I7" in rep.by_invariant(), rep.summary()
    (d / "metrics.json.journal").write_text(f"{r['event_id']}\tX\n")   # journal union restores it
    rep = await check(env.identity_dsn, d)
    assert "I7" not in rep.by_invariant(), rep.summary()


async def test_I8_unapplied_check_fail(env, baseline):
    w = await env.pools.identity.fetchval("SELECT worker_id FROM workers WHERE status='reviewer' LIMIT 1")
    sid = uuid.uuid4()
    await env.pools.identity.execute(
        "INSERT INTO score_events (score_event_id, worker_id, source_event_id, kind) "
        "VALUES ($1,$2,$1,'check_fail')", sid, w)
    try:
        rep = await check(env.identity_dsn)
        assert "I8" in rep.by_invariant(), rep.summary()
    finally:
        await env.pools.identity.execute("DELETE FROM score_events WHERE score_event_id=$1", sid)


async def test_I8_status_without_justification(env, baseline):
    w = await env.pools.identity.fetchrow(
        "SELECT worker_id, status, status_version FROM workers WHERE status='reviewer' LIMIT 1")
    sid = uuid.uuid4()
    await env.pools.identity.execute(
        "INSERT INTO score_events (score_event_id, worker_id, source_event_id, kind, detail) "
        "VALUES ($1,$2,$1,'status_change',$3)", sid, w["worker_id"],
        {"from": "reviewer", "to": "standard", "status_version": w["status_version"] + 1})
    try:
        rep = await check(env.identity_dsn)
        assert "I8" in rep.by_invariant(), rep.summary()
    finally:
        await env.pools.identity.execute("DELETE FROM score_events WHERE score_event_id=$1", sid)


async def test_I8_cut_off_label_not_rechecked(env, baseline):
    cut = [r["worker_id"] for r in await env.pools.identity.fetch(
        "SELECT worker_id FROM workers WHERE status='cut_off'")]
    assert cut, "scenario produced no cut_off worker"
    sid, r = await one(env, "SELECT r.reviewed_task_id FROM reviews r JOIN tasks t ON t.task_id = "
                            "r.reviewed_task_id WHERE r.is_recheck AND r.labeler_id = ANY($1::uuid[]) "
                            "AND t.state='approved' LIMIT 1", cut)
    async with maint(env, sid) as c:
        flipped = await c.fetch("UPDATE reviews SET is_recheck=false WHERE reviewed_task_id=$1 "
                                "AND is_recheck RETURNING review_id", r["reviewed_task_id"])
    try:
        rep = await check(env.identity_dsn)
        assert "I8" in rep.by_invariant(), rep.summary()
    finally:
        async with maint(env, sid) as c:
            await c.execute("UPDATE reviews SET is_recheck=true WHERE review_id = ANY($1::uuid[])",
                            [x["review_id"] for x in flipped])


async def test_I9_double_label_rate(env, baseline):
    pid = await env.pools.identity.fetchval("SELECT project_id FROM projects LIMIT 1")
    await env.pools.identity.execute("UPDATE projects SET double_label_rate=0.1 WHERE project_id=$1", pid)  # ~10σ from the seeded ~0.5 yet n·p ≥ 5 so the check runs
    try:
        rep = await check(env.identity_dsn)
        assert "I9" in rep.by_invariant(), rep.summary()
    finally:
        await env.pools.identity.execute("UPDATE projects SET double_label_rate=0.5 WHERE project_id=$1", pid)


async def test_I10_rejection_without_dispute(env, baseline):
    sid, r = await one(env, "SELECT dispute_id, ref_id FROM disputes WHERE kind='review_rejected' LIMIT 1")
    pool = await env.pools.shard(sid)
    await pool.execute("UPDATE disputes SET ref_id=$2 WHERE dispute_id=$1", r["dispute_id"], uuid.uuid4())
    try:
        rep = await check(env.identity_dsn)
        assert "I10" in rep.by_invariant(), rep.summary()
    finally:
        await pool.execute("UPDATE disputes SET ref_id=$2 WHERE dispute_id=$1", r["dispute_id"], r["ref_id"])


async def test_I10_disagreement_without_dispute(env, baseline):
    sid, r = await one(env, "SELECT d.dispute_id, d.ref_id FROM disputes d WHERE "
                            "d.kind='consensus_disagreement' LIMIT 1")
    pool = await env.pools.shard(sid)
    await pool.execute("UPDATE disputes SET ref_id=$2 WHERE dispute_id=$1", r["dispute_id"], uuid.uuid4())
    try:
        rep = await check(env.identity_dsn)
        assert "I10" in rep.by_invariant(), rep.summary()
    finally:
        await pool.execute("UPDATE disputes SET ref_id=$2 WHERE dispute_id=$1", r["dispute_id"], r["ref_id"])


async def test_I11_missing_ledger_row(env, baseline):
    sid, r = await one(env, "SELECT w.* FROM work_ledger w JOIN tasks t ON t.task_id=w.task_id "
                            "WHERE t.state='approved' AND w.entry_type='approved' LIMIT 1")
    async with maint(env, sid) as c:
        await c.execute("DELETE FROM work_ledger WHERE entry_id=$1", r["entry_id"])
    try:
        rep = await check(env.identity_dsn)
        assert "I11" in rep.by_invariant(), rep.summary()
    finally:
        async with maint(env, sid) as c:
            await c.execute(
                "INSERT INTO work_ledger (entry_id, bucket, task_id, worker_id, entry_type, created_at) "
                "VALUES ($1,$2,$3,$4,$5,$6)", r["entry_id"], r["bucket"], r["task_id"],
                r["worker_id"], r["entry_type"], r["created_at"])


async def test_I12_trigger_disabled_and_rows_decrease(env, baseline):
    pool = await env.pools.shard("shard-0")
    await pool.execute("ALTER TABLE leases DISABLE TRIGGER leases_append_only")
    try:
        rep = await check(env.identity_dsn)
        assert "I12" in rep.by_invariant(), rep.summary()
    finally:
        await pool.execute("ALTER TABLE leases ENABLE TRIGGER leases_append_only")
    prev = {s: {t: n + 1 for t, n in c.items()} for s, c in baseline.counts.items()}
    rep = await check(env.identity_dsn, prev_counts=prev)
    assert rep.by_invariant().get("I12", 0) >= 4, rep.summary()


async def test_cli_json(env, baseline, tmp_path):
    from tests.invariants.check import main
    out = tmp_path / "r.json"
    import asyncio
    rc = await asyncio.to_thread(main, ["--identity", env.identity_dsn, "--run", str(env.run_dir),
                                       "--json", str(out)])
    assert rc == 0
    assert json.loads(out.read_text())["ok"] is True


async def test_I8_label_created_after_cut_off(env, baseline):
    cut = [r["worker_id"] for r in await env.pools.identity.fetch(
        "SELECT worker_id FROM workers WHERE status='cut_off'")]
    sid, r = await one(env, "SELECT label_id, created_at FROM label_versions WHERE "
                            "worker_id = ANY($1::uuid[]) LIMIT 1", cut)
    async with maint(env, sid) as c:
        await c.execute("UPDATE label_versions SET created_at = now() + interval '1 hour' "
                        "WHERE label_id=$1", r["label_id"])
    try:
        rep = await check(env.identity_dsn)
        assert any("cut_off time + 2xTTL" in v.detail for v in rep.violations), rep.summary()
    finally:
        async with maint(env, sid) as c:
            await c.execute("UPDATE label_versions SET created_at=$2 WHERE label_id=$1",
                            r["label_id"], r["created_at"])


async def test_norm_ack_accepts_the_load_harness_format():
    """stress/common.py AckLog + stress/locustfile.py `ack()` field names, literally."""
    from tests.invariants.check import _norm_ack
    w, lid, tid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    ref = f"t00a{tid.hex}"
    base = {"ts": 1.0, "task_ref": ref, "task_kind": "label", "worker_id": str(w),
            "idem_key": "k1", "lease_token": 3, "http_status": 200, "label_id": None,
            "review_id": None, "dispute_ref": None, "next_state": "approved",
            "response_hash": "ab" * 16, "replay_header": False, "is_retry": False, "attempt": 1,
            "deliberate": None, "group": None, "pid": 1}
    a = _norm_ack({**base, "kind": "submit", "label_id": str(lid)}, 1)
    assert (a.op, a.worker, a.key, a.label_id, a.lease_token, a.replay, a.body_hash, a.bucket,
            a.task_id) == ("submit", w, "k1", lid, 3, False, "ab" * 16, 10, tid)
    assert _norm_ack({**base, "kind": "submit", "label_id": str(lid), "replay_header": True}, 2).replay
    rid, did = uuid.uuid4(), uuid.uuid4()
    r = _norm_ack({**base, "kind": "review", "review_id": str(rid), "dispute_ref": f"d00a{did.hex}"}, 3)
    assert r.op == "review" and r.review_id == rid
    s = _norm_ack({**base, "kind": "resolve", "lease_token": None, "dispute_ref": f"d00b{did.hex}"}, 4)
    assert s.op == "resolve" and s.dispute_id == did and s.dispute_bucket == 11
    assert _norm_ack({**base, "kind": "release"}, 5).op == "release"
    assert _norm_ack({**base, "kind": "submit", "http_status": 409}, 6) is None


async def test_I1_lost_write_seen_only_as_a_replay_ack(env, baseline, tmp_path):
    d = copy_run(env, tmp_path)
    a = next(x for x in acks(d) if x["op"] == "submit")
    append_ack(d, {**a, "label_id": str(uuid.uuid4()), "key": "retry-only", "replay": True})
    rep = await check(env.identity_dsn, d)
    assert "I1" in rep.by_invariant(), rep.summary()


async def test_I3_acked_token_differs_from_accepted(env, baseline, tmp_path):
    d = copy_run(env, tmp_path)
    a = next(x for x in acks(d) if x["op"] == "submit")
    append_ack(d, {**a, "lease_token": a["lease_token"] + 5, "key": "tok", "replay": True})
    rep = await check(env.identity_dsn, d)
    assert "I3" in rep.by_invariant(), rep.summary()
