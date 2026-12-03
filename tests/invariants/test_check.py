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
from corpus.contracts.interfaces import WorkerStatus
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


async def _insert_correction(c, r, cid=None) -> uuid.UUID:
    cid = cid or uuid.uuid4()
    await c.execute(
        "INSERT INTO label_corrections (correction_id, bucket, task_id, label_id, review_id, "
        "reviewer_id, payload, score) VALUES ($1,$2,$3,$4,$5,$6,$7,0.5)", cid, r["bucket"],
        r["reviewed_task_id"], r["label_id"], r["review_id"], r["reviewer_id"], {"text": "fixed"})
    return cid


def _details(rep, inv: str) -> list[str]:
    return [v.detail for v in rep.violations if v.invariant == inv]


async def test_label_corrections_bucket_and_one_per_review(env, baseline):
    """decisions.md #49: a correction lives in its task's bucket (I6) and a review has at most one
    correction (I2; also a UNIQUE, dropped here to prove the clause)."""
    sid, r = await one(env, "SELECT review_id, reviewed_task_id, label_id, bucket, reviewer_id "
                            "FROM reviews LIMIT 1")
    pool = await env.pools.shard(sid)
    async with maint(env, sid) as c:
        c1 = await _insert_correction(c, r)
    try:
        rep = await check(env.identity_dsn)                       # a well-formed correction is clean
        assert rep.ok and not rep.extra, rep.summary()

        other = await pool.fetchval("SELECT bucket FROM owned_buckets WHERE state='active' "
                                    "AND bucket <> $1 ORDER BY bucket LIMIT 1", r["bucket"])
        async with maint(env, sid) as c:
            await c.execute("UPDATE label_corrections SET bucket=$2 WHERE correction_id=$1", c1, other)
        rep = await check(env.identity_dsn)
        assert any("label correction in bucket" in d for d in _details(rep, "I6")), rep.summary()
        async with maint(env, sid) as c:
            await c.execute("UPDATE label_corrections SET bucket=$2 WHERE correction_id=$1", c1,
                            r["bucket"])

        await pool.execute("ALTER TABLE label_corrections DROP CONSTRAINT label_corrections_review_id_key")
        try:
            async with maint(env, sid) as c:
                await _insert_correction(c, r)
            rep = await check(env.identity_dsn)
            assert any("label_corrections for one review" in d for d in _details(rep, "I2")), \
                rep.summary()
        finally:
            async with maint(env, sid) as c:
                await c.execute("DELETE FROM label_corrections WHERE review_id=$1 AND correction_id<>$2",
                                r["review_id"], c1)
            await pool.execute("ALTER TABLE label_corrections ADD CONSTRAINT "
                               "label_corrections_review_id_key UNIQUE (review_id)")
    finally:
        async with maint(env, sid) as c:
            await c.execute("DELETE FROM label_corrections WHERE review_id=$1", r["review_id"])
    rep = await check(env.identity_dsn)
    assert rep.ok, rep.summary()


async def test_I11_accept_correction_is_unpaid(env, baseline):
    """decisions.md #53: a task approved through accept_correction has no unreversed 'approved'
    ledger row; and an approved-but-unpaid task is clean only when it was accept_correction."""
    sid, r = await one(env, "SELECT w.*, t.asset_id FROM work_ledger w JOIN tasks t "
                            "ON t.task_id=w.task_id WHERE t.state='approved' "
                            "AND w.entry_type='approved' AND t.kind='label' AND NOT EXISTS ("
                            " SELECT 1 FROM work_ledger x WHERE x.task_id=w.task_id "
                            " AND x.entry_type='reversal') LIMIT 1")
    pool = await env.pools.shard(sid)
    did = uuid.uuid4()
    await pool.execute(
        "INSERT INTO disputes (dispute_id, bucket, asset_id, task_id, kind, state, resolution, "
        "resolved_by, resolved_at) VALUES ($1,$2,$3,$4,'review_rejected','resolved',"
        "'accept_correction',$5,now())", did, r["bucket"], r["asset_id"], r["task_id"], uuid.uuid4())
    try:
        rep = await check(env.identity_dsn)
        assert any("accept_correction" in d for d in _details(rep, "I11")), rep.summary()
        async with maint(env, sid) as c:
            await c.execute("DELETE FROM work_ledger WHERE entry_id=$1", r["entry_id"])
        try:
            rep = await check(env.identity_dsn)
            assert "I11" not in rep.by_invariant(), rep.summary()
        finally:
            async with maint(env, sid) as c:
                await c.execute(
                    "INSERT INTO work_ledger (entry_id, bucket, task_id, worker_id, entry_type, "
                    "created_at) VALUES ($1,$2,$3,$4,$5,$6)", r["entry_id"], r["bucket"],
                    r["task_id"], r["worker_id"], r["entry_type"], r["created_at"])
    finally:
        await pool.execute("DELETE FROM disputes WHERE dispute_id=$1", did)
    rep = await check(env.identity_dsn)
    assert rep.ok, rep.summary()


# ------------------------------------------------------------------ decision cards (decisions.md #60)


def _expected_card_ref(bucket: int, ref_id, dispute_id) -> str:
    return f"c{bucket:03x}{(ref_id or dispute_id).hex}"


async def test_I4_admin_resolved_own_or_own_reviewed_work(env, baseline):
    """The resolving admin must not be the labeler / reviewer / pair worker (decisions.md #60)."""
    sid, r = await one(env,
        "SELECT d.dispute_id, d.resolved_by, lv.worker_id AS labeler FROM disputes d "
        "JOIN label_versions lv ON lv.task_id = d.task_id WHERE d.state='resolved' LIMIT 1")
    pool = await env.pools.shard(sid)
    await pool.execute("UPDATE disputes SET resolved_by=$2 WHERE dispute_id=$1", r["dispute_id"], r["labeler"])
    try:
        rep = await check(env.identity_dsn)
        assert any("labeled or reviewed" in d for d in _details(rep, "I4")), rep.summary()
    finally:
        await pool.execute("UPDATE disputes SET resolved_by=$2 WHERE dispute_id=$1", r["dispute_id"], r["resolved_by"])
    # the reviewer of a rejected / major-fix review
    got = None
    for s in env.pools.shard_ids():
        got = await (await env.pools.shard(s)).fetchrow(
            "SELECT d.dispute_id, d.resolved_by, rv.reviewer_id FROM disputes d JOIN reviews rv "
            "ON rv.review_id = d.ref_id WHERE d.state='resolved' LIMIT 1")
        if got:
            sid2 = s
            break
    assert got, "the scenario resolves a review dispute"
    pool2 = await env.pools.shard(sid2)
    await pool2.execute("UPDATE disputes SET resolved_by=$2 WHERE dispute_id=$1", got["dispute_id"], got["reviewer_id"])
    try:
        rep = await check(env.identity_dsn)
        assert any("labeled or reviewed" in d for d in _details(rep, "I4")), rep.summary()
    finally:
        await pool2.execute("UPDATE disputes SET resolved_by=$2 WHERE dispute_id=$1", got["dispute_id"], got["resolved_by"])
    rep = await check(env.identity_dsn)
    assert rep.ok, rep.summary()


async def test_I10_a_pair_is_resolved_by_one_card(env, baseline):
    sid, r = await one(env,
        "SELECT d.dispute_id, d.bucket, d.ref_id, s.dispute_id AS sib FROM disputes d JOIN disputes s "
        "ON s.ref_id = d.ref_id AND s.dispute_id <> d.dispute_id AND s.kind = d.kind "
        "WHERE d.kind='consensus_disagreement' AND d.state='resolved' AND s.state='resolved' LIMIT 1")
    pool = await env.pools.shard(sid)
    ref = _expected_card_ref(r["bucket"], r["ref_id"], r["dispute_id"])
    a = await pool.fetchrow("SELECT resolved_by, choice FROM disputes WHERE dispute_id=$1", r["dispute_id"])
    b = await pool.fetchrow("SELECT resolved_by, choice, resolution, resolved_at FROM disputes WHERE dispute_id=$1",
                            r["sib"])

    async def restore():
        await pool.execute("UPDATE disputes SET card_ref=NULL, choice=$2, resolved_by=$3 WHERE dispute_id=$1",
                           r["dispute_id"], a["choice"], a["resolved_by"])
        await pool.execute("UPDATE disputes SET card_ref=NULL, choice=$2, resolved_by=$3 WHERE dispute_id=$1",
                           r["sib"], b["choice"], b["resolved_by"])

    try:
        # a card-resolved dispute whose sibling was resolved with another admin and choice
        await pool.execute("UPDATE disputes SET card_ref=$2, choice='a_right' WHERE dispute_id=$1", r["dispute_id"], ref)
        await pool.execute("UPDATE disputes SET card_ref=$2, choice='b_right', resolved_by=$3 WHERE dispute_id=$1",
                           r["sib"], ref, uuid.uuid4())
        rep = await check(env.identity_dsn)
        assert any("not resolved by one card" in d for d in _details(rep, "I10")), rep.summary()
        # a card_ref that is not the card its (bucket, ref_id) implies
        await pool.execute("UPDATE disputes SET card_ref=$2, choice='a_right', resolved_by=$3 WHERE dispute_id=$1",
                           r["sib"], ref, a["resolved_by"])
        await pool.execute("UPDATE disputes SET card_ref=$2 WHERE dispute_id=$1", r["dispute_id"], "c" + "0" * 35)
        rep = await check(env.identity_dsn)
        assert any("implies" in d or "not resolved by one card" in d for d in _details(rep, "I10")), rep.summary()
        # an open sibling next to a card-resolved dispute (a card never leaves one behind)
        await restore()
        await pool.execute("UPDATE disputes SET card_ref=$2 WHERE dispute_id=$1", r["dispute_id"], ref)
        await pool.execute("UPDATE disputes SET state='open', resolution=NULL, resolved_by=NULL, resolved_at=NULL "
                           "WHERE dispute_id=$1", r["sib"])
        rep = await check(env.identity_dsn)
        assert any("not resolved by one card" in d for d in _details(rep, "I10")), rep.summary()
    finally:
        await pool.execute("UPDATE disputes SET state='resolved', resolution=$2, resolved_by=$3, resolved_at=$4 "
                           "WHERE dispute_id=$1", r["sib"], b["resolution"], b["resolved_by"], b["resolved_at"])
        await restore()
    rep = await check(env.identity_dsn)
    assert rep.ok, rep.summary()


# --------------------------------------------------------------------------- UI stage step 7 / 8


async def test_I8_replays_an_admin_override_and_catches_a_doctored_one(env, baseline):
    """Correction 5 (decisions.md #68): an admin status change is justified by its admin_override fact
    (admin id, note, an action that allows the move); the replay applies it."""
    from corpus.contracts.interfaces import CreateWorker, WorkerAction, WorkerStatusAction
    wid, admin = uuid.uuid4(), uuid.uuid4()
    await env.ladder.create_worker(CreateWorker(worker_id=wid, display_name="ovr", status=WorkerStatus.STANDARD))
    res, _ = await env.ladder.admin_set_status(admin, wid, "chk-1", WorkerStatusAction(
        action=WorkerAction.PROMOTE, expected_status_version=1, note="lead's call"))
    assert res["to"] == "reviewer"
    try:
        rep = await check(env.identity_dsn)
        assert not [v for v in rep.violations if v.entity_ids.get("worker_id") == str(wid)], rep.summary()
        # seeded violation 1: the justifying fact is gone
        stash = await env.pools.identity.fetchrow(
            "DELETE FROM score_events WHERE worker_id=$1 AND kind='admin_override' RETURNING *", wid)
        rep = await check(env.identity_dsn)
        assert "I8" in rep.by_invariant(), rep.summary()
        # seeded violation 2: the fact is there but names no admin
        d = dict(stash["detail"])
        d["admin_id"] = None
        await env.pools.identity.execute(
            "INSERT INTO score_events (score_event_id, worker_id, source_event_id, kind, detail) VALUES ($1,$2,$3,'admin_override',$4)",
            stash["score_event_id"], wid, stash["source_event_id"], d)
        rep = await check(env.identity_dsn)
        assert any("no admin id" in v.detail for v in rep.violations), rep.summary()
        # seeded violation 3: an action that cannot produce the move
        d["admin_id"], d["action"] = str(admin), "probation"
        await env.pools.identity.execute("UPDATE score_events SET detail=$2 WHERE score_event_id=$1",
                                         stash["score_event_id"], d)
        rep = await check(env.identity_dsn)
        assert any("does not allow" in v.detail for v in rep.violations), rep.summary()
    finally:
        await env.pools.identity.execute("DELETE FROM score_events WHERE worker_id=$1", wid)
        await env.pools.identity.execute("DELETE FROM workers WHERE worker_id=$1", wid)


@asynccontextmanager
async def skip_row(env, *, worker=None, reason="cant_see", lease_version=1, n=1):
    sid, t = await one(env, "SELECT t.task_id, t.bucket, t.asset_id, lv.worker_id FROM tasks t JOIN "
                            "label_versions lv ON lv.task_id = t.task_id WHERE t.kind='label' "
                            "AND t.state='approved' LIMIT 1")
    ids = []
    async with maint(env, sid) as c:
        for i in range(n):
            w = worker or (t["worker_id"] if i == 0 else uuid.uuid4())
            sk = uuid.uuid4()
            ids.append(sk)
            await c.execute(
                "INSERT INTO task_skips (skip_id, task_id, asset_id, bucket, worker_id, reason, lease_version) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7)", sk, t["task_id"], t["asset_id"], t["bucket"], w, reason,
                lease_version)
    try:
        yield sid, t
    finally:
        async with maint(env, sid) as c:
            await c.execute("DELETE FROM task_skips WHERE skip_id = ANY($1::uuid[])", ids)
            await c.execute("UPDATE assets SET broken_flagged=false WHERE asset_id=$1", t["asset_id"])


async def test_I3_a_skipper_not_excluded_or_re_leased(env, baseline):
    # skip recorded but the worker is not in excluded_workers
    async with skip_row(env, worker=uuid.uuid4()):
        rep = await check(env.identity_dsn)
        assert any("not in its excluded_workers" in v.detail for v in rep.violations), rep.summary()
    # excluded, but the skipper holds a LATER lease of the task (the label's own worker leased it at 1)
    async with skip_row(env, lease_version=0) as (sid, t):
        async with maint(env, sid) as c:
            await c.execute("UPDATE tasks SET excluded_workers = ARRAY[$2]::uuid[] WHERE task_id=$1",
                            t["task_id"], t["worker_id"])
        try:
            rep = await check(env.identity_dsn)
            assert any("leased it again" in v.detail for v in rep.violations), rep.summary()
            assert not any("not in its excluded_workers" in v.detail for v in rep.violations)
        finally:
            async with maint(env, sid) as c:
                await c.execute("UPDATE tasks SET excluded_workers = '{}' WHERE task_id=$1", t["task_id"])


async def test_I3_three_broken_skips_need_the_flag(env, baseline):
    async with skip_row(env, reason="image_broken", n=3):
        rep = await check(env.identity_dsn)
        assert any("not broken_flagged" in v.detail for v in rep.violations), rep.summary()
    # a clean slate afterwards
    rep = await check(env.identity_dsn)
    assert not any("broken_flagged" in v.detail or "skipped" in v.detail for v in rep.violations)


async def test_X_expired_submit_is_only_allowed_for_a_proper_late_submit(env, baseline):
    """A label created after its lease ended is flagged unless it is a late submit (decisions.md #72):
    within 30 minutes and with the re-lease row (version + 1, same worker, granted with the label)."""
    sid, r = await one(env, "SELECT lv.task_id, lv.lease_version, l.expires_at FROM label_versions lv "
                            "JOIN leases l ON l.task_id=lv.task_id AND l.lease_version=lv.lease_version "
                            "JOIN tasks t ON t.task_id = lv.task_id WHERE t.kind='label' AND t.state='approved' LIMIT 1")
    async with maint(env, sid) as c:
        await c.execute("UPDATE leases SET expires_at = now() - interval '1 minute' WHERE task_id=$1 AND lease_version=$2",
                        r["task_id"], r["lease_version"])
    try:
        rep = await check(env.identity_dsn)
        assert any(v.invariant == "X-expired-submit" for v in rep.extra), rep.summary()
    finally:
        async with maint(env, sid) as c:
            await c.execute("UPDATE leases SET expires_at=$3 WHERE task_id=$1 AND lease_version=$2",
                            r["task_id"], r["lease_version"], r["expires_at"])
