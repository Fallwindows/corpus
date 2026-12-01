"""Routing across 4 shards, concurrency through HTTP, ingest -> claim, ladder sagas, bootstrap CLI."""
import asyncio
import os
import uuid

import asyncpg
import pytest

from corpus.common.ids import bucket_of, parse_task_ref
from corpus.common.testing import DEFAULT_SERVER, _with_db
from it_helpers import until

pytestmark = pytest.mark.asyncio(loop_scope="session")
COW = {"cls": "cow"}


# --------------------------------------------------------------------------- routing
async def test_assets_route_by_bucket_to_four_shards_and_claims_reach_all(stack):
    p = await stack.make_project()
    seeded = [await stack.seed_asset(p, bucket=b) for b in range(16)]
    for a in seeded:
        rows = await stack.rows("SELECT 1 FROM assets WHERE asset_id=$1", a["asset_id"])
        assert [s for s, _ in rows] == [f"shard-{a['bucket'] % 4}"]       # round-robin buckets
        assert bucket_of(a["sha"]) == a["bucket"] == parse_task_ref(a["task_ref"])[0]
    workers = [await stack.make_worker() for _ in range(6)]
    got = []
    for w in workers:
        for _ in range(3):
            r = await stack.claim(w, p)
            if r.status_code == 200:
                got.append(r.json())
    assert len(got) == 16 and len({g["task_ref"] for g in got}) == 16        # every task exactly once
    assert {parse_task_ref(g["task_ref"])[0] % 4 for g in got} == {0, 1, 2, 3}
    # submitting goes to the owning shard; every submit works regardless of shard
    byref = {g["task_ref"]: g for g in got}
    # submit as the lease holder (read from the DB), whichever shard owns the task
    for ref, g in byref.items():
        row = await stack.task_row(ref)
        r = await stack.submit(row["leased_by"], g, COW)
        assert r.status_code == 200, r.text
    led = await stack.rows("SELECT count(*) AS n FROM work_ledger WHERE task_id = ANY($1::uuid[])",
                           [a["task_id"] for a in seeded])
    assert sum(x["n"] for _, x in led) == 16
    assert {s for s, x in led if x["n"]} == {f"shard-{i}" for i in range(4)}


async def test_stale_router_wrong_shard_is_invisible_to_clients(stack):
    """Fence a bucket on its shard + map it elsewhere is rebalancer territory; here we just check that a
    request for a bucket whose owning shard row is 'fenced' never leaks WRONG_SHARD to the client."""
    p = await stack.make_project()
    w = await stack.make_worker()
    a = await stack.seed_asset(p, bucket=2)
    lease = (await stack.claim(w, p)).json()
    pool = await stack.shard_pool(2)
    await pool.execute("UPDATE owned_buckets SET state='fenced' WHERE bucket=2")
    try:
        r = await stack.submit(w, lease, COW, key="fence-key")
        assert r.status_code == 503 and r.json()["error"]["code"] == "UNAVAILABLE"
        assert "WRONG_SHARD" not in r.text and r.headers.get("retry-after")
    finally:
        await pool.execute("UPDATE owned_buckets SET state='active' WHERE bucket=2")
    # same Idempotency-Key retry succeeds afterwards (nothing was half-applied)
    assert (await stack.submit(w, lease, COW, key="fence-key")).status_code == 200


# --------------------------------------------------------------------------- concurrency
async def test_concurrent_claims_never_hand_out_a_task_twice(stack):
    p = await stack.make_project()
    for b in range(12):
        await stack.seed_asset(p, bucket=b)
    ws = [await stack.make_worker() for _ in range(12)]
    rs = await asyncio.gather(*[stack.claim(w, p) for w in ws])
    ok = [r.json()["task_ref"] for r in rs if r.status_code == 200]
    assert len(ok) == len(set(ok))                                   # never twice
    assert all(r.status_code in (200, 204) for r in rs)
    for w, r in zip(ws, rs):                                         # those who got 204 can retry
        if r.status_code == 204:
            r2 = await stack.claim(w, p)
            assert r2.status_code == 200
            ok.append(r2.json()["task_ref"])
    assert len(set(ok)) == len(ok) == 12
    queued = await stack.rows("SELECT count(*) AS n FROM tasks WHERE project_id=$1 AND state='queued'", p)
    assert sum(x["n"] for _, x in queued) == 0


async def test_claim_not_starved_by_inflight_claimer_locking_spare_candidates(stack):
    p = await stack.make_project()
    for b in (0, 4, 8):                                              # three queued tasks, all on shard-0
        await stack.seed_asset(p, bucket=b)
    pool = await stack.pools.shard("shard-0")
    from corpus.core.tasks.engine import _CLAIM_SQL
    async with pool.acquire() as conn:
        tx = conn.transaction()
        await tx.start()
        try:
            rows = await conn.fetch(_CLAIM_SQL, p, "label", uuid.uuid4(), [])  # an in-flight claimer
            assert len(rows) == 1                                            # decisions #20: locks ONE row
            r = await stack.claim(await stack.make_worker(), p)
            assert r.status_code == 200, "2 of the 3 queued tasks are still unleased but claim returned 204"
        finally:
            await tx.rollback()


async def test_concurrent_same_key_submits_apply_once(stack):
    p = await stack.make_project()
    w = await stack.make_worker()
    await stack.seed_asset(p)
    lease = (await stack.claim(w, p)).json()
    rs = await asyncio.gather(*[stack.submit(w, lease, COW, key="race") for _ in range(8)])
    assert all(r.status_code == 200 for r in rs), [r.text for r in rs]
    assert len({r.json()["label_id"] for r in rs}) == 1
    assert sum(1 for r in rs if r.headers.get("idempotent-replay") != "true") == 1
    n = await stack.rows("SELECT count(*) AS n FROM work_ledger WHERE task_id=$1", parse_task_ref(lease["task_ref"])[1])
    assert sum(x["n"] for _, x in n) == 1


async def test_concurrent_different_keys_single_winner(stack):
    p = await stack.make_project()
    w = await stack.make_worker()
    await stack.seed_asset(p)
    lease = (await stack.claim(w, p)).json()
    rs = await asyncio.gather(*[stack.submit(w, lease, COW) for _ in range(6)])
    codes = sorted(r.status_code for r in rs)
    assert codes == [200] + [409] * 5, codes


# --------------------------------------------------------------------------- ingest -> claim
async def test_ingest_worker_assets_are_claimable_through_the_api(stack):
    from corpus.ingest import Outcome
    from corpus.ingest.synth import GOLD_ANSWER, upload
    from corpus.ingest.aws import client
    p = await stack.make_project()
    up = await asyncio.get_running_loop().run_in_executor(
        None, lambda: upload(stack.cfg, p, 6, gold=2, seed=int(uuid.uuid4().int % 10**6)))
    iw = stack.ingest_worker()
    import json
    outs = []
    for k in up["keys"]:
        msg = {"Body": json.dumps({"Records": [{"s3": {"bucket": {"name": stack.res["vendor_bucket"]},
                                                       "object": {"key": k}}}]}), "ReceiptHandle": "x"}
        outs.append(await iw.process_message(msg))
    assert outs.count(Outcome.INGESTED) == 6
    again = await iw.process_message({"Body": json.dumps({"bucket": stack.res["vendor_bucket"], "key": up["keys"][-1]})})
    assert again == Outcome.DUPLICATE
    assets = await stack.rows("SELECT sha256, gold_answer, bucket FROM assets WHERE project_id=$1", p)
    assert len(assets) == 6 and sum(1 for _, a in assets if a["gold_answer"] is not None) == 2
    for sid, a in assets:
        assert a["bucket"] == bucket_of(a["sha256"]) and sid == f"shard-{a['bucket'] % 4}"
    tasks = await stack.rows("SELECT kind FROM tasks WHERE project_id=$1", p)
    assert [t["kind"] for _, t in tasks] == ["label"] * 4                    # gold assets get no label task
    w = await stack.make_worker()
    leases = []
    for _ in range(3):
        r = await stack.claim(w, p)
        assert r.status_code == 200
        leases.append(r.json())
        assert leases[-1]["asset"]["thumb_url"].startswith("http")
        assert f"{stack.cfg.resource_prefix}-media" in leases[-1]["asset"]["thumb_url"]
        assert leases[-1]["asset"]["media_type"] == "image"
    s3 = client("s3", stack.cfg)
    for l in leases:                                                          # presigned URLs really resolve
        import httpx
        async with httpx.AsyncClient() as c:
            resp = await c.get(l["asset"]["thumb_url"])
        assert resp.status_code == 200 and resp.content[:2] == b"\xff\xd8"
    assert GOLD_ANSWER == {"label": "cow"}


# --------------------------------------------------------------------------- ladder sagas
async def _bad_label_to_probation(stack, labeler, good_project, bad_project, reviewer, admin, n_good=2):
    """labeler gets n_good paid labels in good_project, then one bad one in bad_project (spot=1.0)."""
    good = []
    for _ in range(n_good):
        a = await stack.seed_asset(good_project)
        l = (await stack.claim(labeler, good_project)).json()
        r = await stack.submit(labeler, l, COW)
        assert r.json()["next_state"] == "approved"
        good.append(l["task_ref"])
    await stack.seed_asset(bad_project)
    l = (await stack.claim(labeler, bad_project)).json()
    assert (await stack.submit(labeler, l, COW)).json()["next_state"] == "in_review"
    rl = (await stack.claim(reviewer, bad_project, "reviewer")).json()
    d = (await stack.decide(reviewer, rl, "reject", "bad")).json()
    assert (await stack.resolve(admin, d["dispute_ref"], "reject")).status_code == 200
    await until(lambda: _is(stack, labeler, "probation"), what="probation")
    return good


async def _is(stack, wid, status):
    return await stack.worker_status(wid) == status


async def _pump_sagas(stack, cond, timeout=90, what="saga progress"):
    async def step():
        await stack.svc.ladder.run_sagas_once()
        return await cond()
    return await until(step, timeout=timeout, interval=1.0, what=what)


async def test_probation_recheck_all_good_ends_flagged(stack):
    pg, pb = await stack.make_project(), await stack.make_project(spot=1.0)
    lab, rev, admin = await stack.make_worker(), await stack.make_worker("reviewer"), uuid.uuid4()
    good = await _bad_label_to_probation(stack, lab, pg, pb, rev, admin)
    # saga rechecks the two approved labels (after not_before = change + 2*TTL)
    async def queued():
        return [await stack.task_state(g) for g in good] == ["recheck_pending"] * len(good)
    await _pump_sagas(stack, queued, what="approved labels moved to recheck_pending")
    rechecks = []
    for _ in range(2):
        r = await stack.claim(rev, pg, "reviewer")
        assert r.status_code == 200, r.text
        rl = r.json()
        assert rl["kind"] == "recheck" and rl["label_under_review"] == COW
        rechecks.append(rl)
    for rl in rechecks:
        d = await stack.decide(rev, rl, "approve")
        assert d.status_code == 200 and d.json()["reviewed_task_state"] == "approved"
    # labeler may not recheck their own work, and the original was never re-ledgered
    led = await stack.rows("SELECT count(*) AS n FROM work_ledger WHERE worker_id=$1 AND entry_type='approved'", lab)
    assert sum(x["n"] for _, x in led) == 2
    async def flagged():
        return await stack.worker_status(lab) == "flagged"
    await _pump_sagas(stack, flagged, what="flagged")
    me = (await stack.call("GET", "/v1/workers/me", worker=lab)).json()
    assert me["flagged"] is True
    await stack.redis.delete(f"{stack.cfg.redis_prefix}wstatus:{lab}")
    await stack.seed_asset(pg)
    assert (await stack.claim(lab, pg)).status_code == 200                  # back to normal work


async def test_probation_with_bad_recheck_cuts_worker_off_and_pulls_label(stack):
    pg, pb = await stack.make_project(), await stack.make_project(spot=1.0)
    lab, rev, admin = await stack.make_worker(), await stack.make_worker("reviewer"), uuid.uuid4()
    good = await _bad_label_to_probation(stack, lab, pg, pb, rev, admin)
    async def queued():
        return [await stack.task_state(g) for g in good] == ["recheck_pending"] * len(good)
    await _pump_sagas(stack, queued, what="recheck queued")
    r1 = (await stack.claim(rev, pg, "reviewer")).json()
    r2 = (await stack.claim(rev, pg, "reviewer")).json()
    bad = (await stack.decide(rev, r1, "reject", "wrong")).json()
    assert bad["dispute_ref"]
    assert (await stack.decide(rev, r2, "approve")).status_code == 200
    # recheck reject of paid work: reversal + export exclusion immediately
    ex = await stack.rows("SELECT e.reason FROM export_exclusions e JOIN label_versions l USING (label_id) "
                          "WHERE e.reason='recheck_failed' AND l.worker_id=$1", lab)
    bt = parse_task_ref(bad["reviewed_task_ref"])[1]
    rv = await stack.rows("SELECT entry_type FROM work_ledger WHERE task_id=$1 ORDER BY created_at", bt)
    assert [x["entry_type"] for _, x in rv] == ["approved", "reversal"]
    assert ex
    assert (await stack.resolve(admin, bad["dispute_ref"], "reject")).status_code == 200

    async def cut():
        return await stack.worker_status(lab) == "cut_off"
    await _pump_sagas(stack, cut, what="cut_off")
    await stack.redis.delete(f"{stack.cfg.redis_prefix}wstatus:{lab}")
    err = await stack.claim(lab, pg)
    assert err.status_code == 403 and err.json()["error"]["code"] == "WORKER_NOT_ALLOWED"
    # the cut-off saga re-checks the remaining approved work (the one that passed probation recheck)
    ok_task = parse_task_ref(r2["task_ref"])
    parent = await stack.rows("SELECT parent_task_id FROM tasks WHERE task_id=$1", ok_task[1])
    parent_ref = [g for g in good if parse_task_ref(g)[1] == parent[0][1]["parent_task_id"]][0]

    async def rechecked_again():
        return await stack.task_state(parent_ref) == "recheck_pending"
    await _pump_sagas(stack, rechecked_again, what="cut-off recheck of remaining approved work")
    # I4: the labeler is excluded from every recheck of their own work
    rc = await stack.rows("SELECT excluded_workers FROM tasks WHERE kind='recheck' AND project_id=$1", pg)
    assert rc and all(lab in x["excluded_workers"] for _, x in rc)


# --------------------------------------------------------------------------- bootstrap CLI
async def test_bootstrap_applies_schema_routes_buckets_creates_project_idempotently():
    from corpus.cli import bootstrap, build_parser
    server = os.environ.get("CORPUS_TEST_PG", DEFAULT_SERVER)
    pre = f"cpx_t_boot{uuid.uuid4().hex[:8]}"
    dbs = [f"{pre}_id", f"{pre}_s0", f"{pre}_s1"]
    c = await asyncpg.connect(server)
    try:
        for d in dbs:
            await c.execute(f'CREATE DATABASE "{d}"')
        idd, s0, s1 = (_with_db(server, d) for d in dbs)
        pid = uuid.uuid4()
        out = await bootstrap(idd, {"shard-0": s0, "shard-1": s1}, project_id=pid, project_name="boot")
        assert out["routing_initialised"] is True and out["project_id"] == str(pid)
        ic = await asyncpg.connect(idd)
        try:
            assert await ic.fetchval("SELECT count(*) FROM bucket_shard_map") == 4096
            assert await ic.fetchval("SELECT count(*) FROM bucket_shard_map WHERE shard_id='shard-1'") == 2048
            assert await ic.fetchval("SELECT shard_id FROM bucket_shard_map WHERE bucket=7") == "shard-1"
            assert await ic.fetchval("SELECT count(*) FROM projects WHERE project_id=$1", pid) == 1
            v1 = await ic.fetchval("SELECT version FROM routing_version WHERE id=1")
        finally:
            await ic.close()
        for dsn, sid in ((s0, "shard-0"), (s1, "shard-1")):
            sc = await asyncpg.connect(dsn)
            try:
                assert await sc.fetchval("SELECT count(*) FROM owned_buckets WHERE state='active'") == 2048
                assert await sc.fetchval("SELECT to_regclass('outbox') IS NOT NULL")
            finally:
                await sc.close()
        out2 = await bootstrap(idd, {"shard-0": s0, "shard-1": s1}, project_id=pid)       # re-run is safe
        assert out2["routing_initialised"] is False
        ic = await asyncpg.connect(idd)
        try:
            assert await ic.fetchval("SELECT version FROM routing_version WHERE id=1") == v1
            assert await ic.fetchval("SELECT count(*) FROM projects WHERE project_id=$1", pid) == 1
        finally:
            await ic.close()
    finally:
        for d in dbs:
            await c.execute(f'DROP DATABASE IF EXISTS "{d}" WITH (FORCE)')
        await c.close()
    a = build_parser().parse_args(["bootstrap", "--shards", "3", "--identity-dsn", "x"])
    assert (a.cmd, a.shards, a.identity_dsn, a.force_routing) == ("bootstrap", 3, "x", False)
    for cmd in ("sweeper", "ladder", "relay", "rebalancer", "ingest"):
        assert build_parser().parse_args([cmd]).cmd == cmd
