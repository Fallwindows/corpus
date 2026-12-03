"""UI stage step 7 (decisions.md #68-#71): admin status actions on a real identity DB, with the I8
replay of the invariant checker agreeing after every action; races with a running saga and with a
second admin; worker list, detail and history."""
from __future__ import annotations

import asyncio
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
import redis.asyncio as aioredis

from corpus.common.db import Pools
from corpus.common.errors import (IdempotencyConflict, InvalidPayload, InvalidState, NotEnoughGold,
                                  NotFound, WorkerNotAllowed)
from corpus.common.projects import create_project
from corpus.common.testing import temp_cluster
from corpus.contracts.interfaces import (CreateWorker, ProjectConfig, WorkerAction, WorkerStatus,
                                         WorkerStatusAction)
from corpus.core.tasks.gold import GoldAllocator
from corpus.identity.tests.conftest import Env, FakeRouter, ev
from corpus.identity.workers import PgWorkerService
from tests.invariants.check import Report, _check_ladder_replay

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def env():
    async with temp_cluster(n_shards=4) as cluster:
        cfg = cluster.settings()
        pools = await Pools(cluster.identity_dsn, cfg).start()
        r = aioredis.from_url(os.environ.get("CORPUS_REDIS_URL", cfg.redis_url), decode_responses=False)
        project = uuid.uuid4()
        await create_project(pools.identity, ProjectConfig(
            project_id=project, name="p", schema_id="freeform", schema_version=1,
            comparer="freeform_exact"))
        e = Env(cluster=cluster, pools=pools, redis=r, router=FakeRouter(pools), ladder=None,
                project=project)
        e.ladder = e.new_ladder()
        try:
            yield e
        finally:
            keys = [k async for k in r.scan_iter(match=f"{cluster.redis_prefix}*")]
            if keys:
                await r.delete(*keys)
            await r.aclose()
            await pools.close()


@pytest.fixture
def svc(env):
    return PgWorkerService(env.pools, env.router, env.ladder)


def act(action, version, note="because", **kw):
    return WorkerStatusAction(action=action, expected_status_version=version, note=note, **kw)


async def i8(env, worker) -> list[str]:
    rep = Report()
    async with env.pools.identity.acquire() as c:
        await _check_ladder_replay(c, rep)
    return [v.detail for v in rep.violations if v.entity_ids.get("worker_id") == str(worker)]


async def row(env, worker):
    return await env.pools.identity.fetchrow("SELECT * FROM workers WHERE worker_id=$1", worker)


async def do(env, svc, admin, worker, action, **kw):
    w = await row(env, worker)
    res, replayed = await svc.set_status(admin, worker, uuid.uuid4().hex,
                                         act(action, w["status_version"], **kw))
    assert not replayed
    return res


def feed(env, events):
    async def go():
        for e in events:
            await env.ladder.handle_event(e)
    return go()


def check_pass(worker):
    return ev("ReviewRecorded", 0, review_id=uuid.uuid4(), review_task_id=uuid.uuid4(),
              reviewed_task_id=uuid.uuid4(), label_id=uuid.uuid4(), reviewer_id=uuid.uuid4(),
              labeler_id=worker, decision="approve", is_recheck=False)


def gold_scored(worker, project, passed):
    return ev("GoldScored", 0, task_id=uuid.uuid4(), label_id=uuid.uuid4(), worker_id=worker,
              project_id=project, passed=passed, score=1.0 if passed else 0.0)


# --------------------------------------------------------------------------- probation / cut off


async def test_probation_writes_the_override_fact_and_starts_the_saga(env, svc):
    admin, w = uuid.uuid4(), await env.worker()
    await env.ladder.cache.get(w)                                        # warm the status cache
    res = await do(env, svc, admin, w, WorkerAction.PROBATION, note="three boxes on cows only")
    assert (res.from_status, res.to_status) == ("standard", "probation")
    assert res.saga is not None and res.saga.kind == "probation_recheck" and res.saga.state == "running"
    assert res.worker.status == "probation" and res.worker.status_version == 2
    facts = await env.pools.identity.fetch(
        "SELECT kind, detail, seq FROM score_events WHERE worker_id=$1 ORDER BY kind", w)
    kinds = [f["kind"] for f in facts]
    assert kinds == ["admin_override", "status_change"]
    ov = next(f for f in facts if f["kind"] == "admin_override")["detail"]
    assert ov["admin_id"] == str(admin) and ov["note"] == "three boxes on cows only"
    assert (ov["action"], ov["from"], ov["to"]) == ("probation", "standard", "probation")
    assert ov["saga_id"] == str(res.saga.saga_id)
    assert env.published and env.published[-1].event_type == "WorkerStatusChanged"
    p = env.published[-1].payload
    assert (p["reason"], p["admin_id"], p["action"], p["to"]) == ("admin_override", str(admin), "probation", "probation")
    assert await env.redis.get(f"{env.cluster.redis_prefix}status:{w}") is None   # cache dropped
    assert await i8(env, w) == []


async def test_probation_refused_while_a_probation_saga_runs(env, svc):
    admin, w = uuid.uuid4(), await env.worker()
    await env.pools.identity.execute(
        "INSERT INTO sagas (saga_id, kind, worker_id, state, started_status_version, not_before) "
        "VALUES ($1,'probation_recheck',$2,'waiting_results',1, now())", uuid.uuid4(), w)
    with pytest.raises(InvalidState, match="already running"):
        await do(env, svc, admin, w, WorkerAction.PROBATION)
    assert (await row(env, w))["status"] == "standard"
    assert await env.pools.identity.fetchval(
        "SELECT count(*) FROM score_events WHERE worker_id=$1", w) == 0       # nothing half-written


async def test_cut_off_then_reinstate_keeps_exclusions_and_is_not_promoted_again(env, svc):
    admin, w = uuid.uuid4(), await env.worker()
    res = await do(env, svc, admin, w, WorkerAction.CUT_OFF, note="fraud")
    assert res.saga.kind == "cutoff_recheck" and res.worker.status == "cut_off"
    assert await i8(env, w) == []
    res = await do(env, svc, admin, w, WorkerAction.REINSTATE, note="appeal accepted")
    assert (res.from_status, res.to_status) == ("cut_off", "standard")
    assert res.worker.flagged is True
    assert "stays rejected" in res.message and "exclusions" in res.message
    # the cutoff saga is NOT cancelled
    assert await env.pools.identity.fetchval(
        "SELECT count(*) FROM sagas WHERE worker_id=$1 AND state IN ('running','waiting_results')", w) == 1
    # a record that would promote anyone does not undo it (decisions.md #71)
    await env.pools.identity.execute("UPDATE workers SET checks_passed=400 WHERE worker_id=$1", w)
    await env.pools.identity.execute(
        "INSERT INTO score_events (score_event_id, worker_id, source_event_id, kind) "
        "SELECT gen_random_uuid(), $1, gen_random_uuid(), 'check_pass' FROM generate_series(1,400)", w)
    await feed(env, [check_pass(w)])
    assert (await row(env, w))["status"] == "standard"
    await env.pools.identity.execute("UPDATE workers SET checks_passed=checks_passed WHERE worker_id=$1", w)
    assert await i8(env, w) == []


async def test_promote_bypasses_thresholds_and_demote_sticks(env, svc):
    admin, w = uuid.uuid4(), await env.worker()
    res = await do(env, svc, admin, w, WorkerAction.PROMOTE, note="trusted vendor lead")
    assert res.to_status == "reviewer"
    assert await i8(env, w) == []
    res = await do(env, svc, admin, w, WorkerAction.DEMOTE, note="too many reversals")
    assert (res.to_status, res.worker.flagged) == ("standard", True)
    assert await i8(env, w) == []
    # enough passes to promote automatically, but the flag blocks it
    await env.pools.identity.execute("UPDATE workers SET checks_passed=500 WHERE worker_id=$1", w)
    await env.pools.identity.execute(
        "INSERT INTO score_events (score_event_id, worker_id, source_event_id, kind) "
        "SELECT gen_random_uuid(), $1, gen_random_uuid(), 'check_pass' FROM generate_series(1,500)", w)
    await feed(env, [check_pass(w)])
    assert (await row(env, w))["status"] == "standard"
    assert await i8(env, w) == []
    # an admin lifts the flag by promoting with clear_flag
    res = await do(env, svc, admin, w, WorkerAction.PROMOTE, clear_flag=True)
    assert (res.to_status, res.worker.flagged) == ("reviewer", False)
    assert await i8(env, w) == []


async def test_flagged_status_reinstate_and_clear_flag(env, svc):
    admin, w = uuid.uuid4(), await env.worker(WorkerStatus.FLAGGED)
    await env.pools.identity.execute("UPDATE workers SET flagged=true WHERE worker_id=$1", w)
    res = await do(env, svc, admin, w, WorkerAction.REINSTATE, clear_flag=True)
    assert (res.to_status, res.worker.flagged) == ("standard", False)
    assert await i8(env, w) == []


async def test_refusals(env, svc):
    admin, w = uuid.uuid4(), await env.worker()
    v = (await row(env, w))["status_version"]
    with pytest.raises(WorkerNotAllowed):
        await svc.set_status(w, w, "k0", act(WorkerAction.CUT_OFF, v))            # an admin on themselves
    with pytest.raises(NotFound):
        await svc.set_status(admin, uuid.uuid4(), "k1", act(WorkerAction.CUT_OFF, 1))
    with pytest.raises(InvalidState, match="status changed"):
        await svc.set_status(admin, w, "k2", act(WorkerAction.CUT_OFF, v + 5))     # expected version
    with pytest.raises(InvalidState, match="not possible"):
        await svc.set_status(admin, w, "k3", act(WorkerAction.REINSTATE, v))       # standard cannot reinstate
    with pytest.raises(InvalidState, match="not possible"):
        await svc.set_status(admin, w, "k4", act(WorkerAction.DEMOTE, v))
    with pytest.raises(InvalidPayload):
        await svc.set_status(admin, w, "k5", act(WorkerAction.CUT_OFF, v, note="   "))
    with pytest.raises(InvalidPayload):
        await svc.set_status(admin, w, "k6", act(WorkerAction.CUT_OFF, v, clear_flag=True))
    assert await env.pools.identity.fetchval("SELECT count(*) FROM score_events WHERE worker_id=$1", w) == 0
    cut = await env.worker(WorkerStatus.CUT_OFF)
    vc = (await row(env, cut))["status_version"]
    for a in (WorkerAction.PROBATION, WorkerAction.PROMOTE, WorkerAction.CUT_OFF):
        with pytest.raises(InvalidState):
            await svc.set_status(admin, cut, uuid.uuid4().hex, act(a, vc))


async def test_idempotent_replay_even_after_the_status_moved(env, svc):
    admin, w = uuid.uuid4(), await env.worker()
    v = (await row(env, w))["status_version"]
    first, rep1 = await svc.set_status(admin, w, "key-1", act(WorkerAction.PROBATION, v, note="n"))
    assert not rep1
    # a retry of the same request: same answer, no new status version, no second saga
    again, rep2 = await svc.set_status(admin, w, "key-1", act(WorkerAction.PROBATION, v, note="n"))
    assert rep2 and again.to_status == "probation" and again.message == first.message
    assert again.saga.saga_id == first.saga.saga_id
    assert (await row(env, w))["status_version"] == v + 1
    assert await env.pools.identity.fetchval(
        "SELECT count(*) FROM score_events WHERE worker_id=$1 AND kind='admin_override'", w) == 1
    # same key, another body: a conflict
    with pytest.raises(IdempotencyConflict):
        await svc.set_status(admin, w, "key-1", act(WorkerAction.CUT_OFF, v, note="n"))
    # same key for another worker: a conflict as well, nothing happens to that worker
    w2 = await env.worker()
    with pytest.raises(IdempotencyConflict):
        await svc.set_status(admin, w2, "key-1", act(WorkerAction.PROBATION, v, note="n"))
    assert (await row(env, w2))["status"] == "standard"
    # another admin with the same key text is a different request
    other = uuid.uuid4()
    res, rep = await svc.set_status(other, w2, "key-1", act(WorkerAction.PROBATION, v, note="n"))
    assert not rep and res.to_status == "probation"


# --------------------------------------------------------------------------- reinstate a failed trial


async def seed_gold_assets(env, project, n):
    out = []
    for _ in range(n):
        b = secrets.randbelow(4096)
        sid = await env.shard_of(b)
        pool = await env.pools.shard(sid)
        aid = uuid.uuid4()
        sha = f"{b:03x}" + secrets.token_hex(31) + "0"
        await pool.execute(
            "INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes, gold_answer) "
            "VALUES ($1,$2,$3,$4,$5,'image',10,$6)", aid, sha, b, project, sha, {"v": 1})
        out.append((aid, b))
    return out


async def give_gold_tasks(env, project, worker, assets, state="approved"):
    for aid, b in assets:
        pool = await env.pools.shard(await env.shard_of(b))
        await pool.execute(
            "INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state, assigned_worker) "
            "VALUES ($1,$2,$3,$4,'gold',$5,$6)", uuid.uuid4(), b, aid, project, state, worker)


async def trial_project(env, n):
    pid = uuid.uuid4()
    await create_project(env.pools.identity, ProjectConfig(
        project_id=pid, name="trial", schema_id="freeform", schema_version=1, comparer="freeform_exact",
        trial_size=n))
    return pid


async def failed_trial_worker(env, project):
    w = await env.worker(WorkerStatus.TRIAL)
    await feed(env, [gold_scored(w, project, True), gold_scored(w, project, False)])
    assert (await row(env, w))["status"] == "trial_failed"
    return w


async def test_reinstate_trial_failed_needs_fresh_gold(env, svc):
    admin, project = uuid.uuid4(), await trial_project(env, 3)
    w = await failed_trial_worker(env, project)
    seen = await seed_gold_assets(env, project, 3)
    await give_gold_tasks(env, project, w, seen, state="disputed")          # all three already seen
    await seed_gold_assets(env, project, 2)                                  # only two unseen ones
    v = (await row(env, w))["status_version"]
    with pytest.raises(NotEnoughGold) as ei:
        await svc.set_status(admin, w, "g1", act(WorkerAction.REINSTATE, v))
    assert "3 unseen gold" in str(ei.value) and "only 2" in str(ei.value)
    r = await row(env, w)
    assert (r["status"], r["status_version"]) == ("trial_failed", v)         # nothing changed
    await seed_gold_assets(env, project, 1)                                  # now three unseen
    res, _ = await svc.set_status(admin, w, "g2", act(WorkerAction.REINSTATE, v))
    assert (res.from_status, res.to_status) == ("trial_failed", "trial")
    r = await row(env, w)
    assert r["trial_passes"] == 0 and r["trial_reset_seq"] > 0 and r["trial_reset_at"] is not None
    assert await i8(env, w) == []
    # the allocator hands out exactly trial_size NEW gold tasks, none of the seen assets
    alloc = GoldAllocator(env.pools, env.router, env.cluster.settings())
    from corpus.common.projects import get_project
    proj = await get_project(env.pools.identity, project)
    assert await alloc.allocate(w, proj) == 3
    assert await alloc.allocate(w, proj) == 0
    mine = []
    for sid in env.pools.shard_ids():
        mine += await (await env.pools.shard(sid)).fetch(
            "SELECT asset_id, state FROM tasks WHERE assigned_worker=$1 AND project_id=$2", w, project)
    assert len(mine) == 6 and len({m["asset_id"] for m in mine}) == 6


async def test_reinstate_trial_failed_end_to_end(env, svc):
    """fail -> reinstate -> pass trial_size gold items -> standard, with the checker clean throughout:
    the old trial's pass and fail no longer count (decisions.md #70)."""
    admin, project = uuid.uuid4(), await trial_project(env, 3)
    await seed_gold_assets(env, project, 4)
    w = await failed_trial_worker(env, project)
    v = (await row(env, w))["status_version"]
    await svc.set_status(admin, w, "e2e", act(WorkerAction.REINSTATE, v))
    assert await i8(env, w) == []
    for i in range(3):
        assert (await row(env, w))["status"] == "trial"
        await feed(env, [gold_scored(w, project, True)])
        assert await i8(env, w) == [], i
    r = await row(env, w)
    assert (r["status"], r["trial_passes"]) == ("standard", 3)
    assert await i8(env, w) == []
    # a second failure after the reset is a new trial_failed, and a second reinstate is possible
    w2 = await failed_trial_worker(env, project)
    v2 = (await row(env, w2))["status_version"]
    await seed_gold_assets(env, project, 6)
    await svc.set_status(admin, w2, "e2e-2", act(WorkerAction.REINSTATE, v2))
    await feed(env, [gold_scored(w2, project, False)])
    assert (await row(env, w2))["status"] == "trial_failed"
    assert await i8(env, w2) == []


async def test_gold_overturn_counts_for_the_new_trial_only(env, svc):
    admin, project = uuid.uuid4(), await trial_project(env, 2)
    await seed_gold_assets(env, project, 6)
    w = await failed_trial_worker(env, project)
    v = (await row(env, w))["status_version"]
    await svc.set_status(admin, w, "ov", act(WorkerAction.REINSTATE, v))
    # an admin now rules the OLD failed item's gold answer wrong: it must not count for the new trial
    old_fail = await env.pools.identity.fetchval(
        "SELECT task_id FROM score_events WHERE worker_id=$1 AND kind='gold_fail'", w)
    await feed(env, [ev("DisputeResolved", 0, dispute_id=uuid.uuid4(), dispute_ref="d", task_id=old_fail,
                        kind="gold_failed", resolution="approve", resolved_by=uuid.uuid4(), labeler_id=w,
                        label_id=None, gold_wrong=True, project_id=project)])
    r = await row(env, w)
    assert (r["status"], r["trial_passes"]) == ("trial", 0)
    assert await i8(env, w) == []


# --------------------------------------------------------------------------- the checker catches bad overrides


async def test_i8_catches_a_status_change_without_its_override_fact(env, svc):
    admin, w = uuid.uuid4(), await env.worker()
    await do(env, svc, admin, w, WorkerAction.CUT_OFF)
    assert await i8(env, w) == []
    await env.pools.identity.execute("DELETE FROM score_events WHERE worker_id=$1 AND kind='admin_override'", w)
    bad = await i8(env, w)
    assert bad and any("not implied by score_events" in b for b in bad), bad


async def test_i8_catches_a_wrong_or_unattributed_override(env, svc):
    admin = uuid.uuid4()
    for patch, needle in [
        ({"note": ""}, "no note"),
        ({"admin_id": None}, "no admin id"),
        ({"action": "promote"}, "does not allow"),
    ]:
        w = await env.worker()
        await do(env, svc, admin, w, WorkerAction.CUT_OFF)
        d = await env.pools.identity.fetchval(
            "SELECT detail FROM score_events WHERE worker_id=$1 AND kind='admin_override'", w)
        d.update(patch)
        await env.pools.identity.execute(
            "UPDATE score_events SET detail=$2 WHERE worker_id=$1 AND kind='admin_override'", w, d)
        bad = await i8(env, w)
        assert any(needle in b for b in bad), (patch, bad)


async def test_i8_catches_a_cut_off_without_a_saga(env, svc):
    admin, w = uuid.uuid4(), await env.worker()
    await do(env, svc, admin, w, WorkerAction.CUT_OFF)
    await env.pools.identity.execute("DELETE FROM sagas WHERE worker_id=$1", w)
    assert any("started no cutoff_recheck saga" in b for b in await i8(env, w))


async def test_i8_catches_a_trial_reset_that_does_not_match(env, svc):
    admin, project = uuid.uuid4(), await trial_project(env, 2)
    await seed_gold_assets(env, project, 4)
    w = await failed_trial_worker(env, project)
    v = (await row(env, w))["status_version"]
    await svc.set_status(admin, w, "tr", act(WorkerAction.REINSTATE, v))
    await env.pools.identity.execute("UPDATE workers SET trial_reset_seq=0 WHERE worker_id=$1", w)
    assert any("trial_reset_seq" in b for b in await i8(env, w))


# --------------------------------------------------------------------------- races


async def test_race_two_admins_on_one_worker(env, svc):
    for _ in range(5):
        w = await env.worker()
        v = (await row(env, w))["status_version"]
        a1, a2 = uuid.uuid4(), uuid.uuid4()
        out = await asyncio.gather(
            svc.set_status(a1, w, uuid.uuid4().hex, act(WorkerAction.PROBATION, v, note="a")),
            svc.set_status(a2, w, uuid.uuid4().hex, act(WorkerAction.CUT_OFF, v, note="b")),
            return_exceptions=True)
        wins = [o for o in out if not isinstance(o, BaseException)]
        losses = [o for o in out if isinstance(o, BaseException)]
        assert len(wins) == 1 and len(losses) == 1 and isinstance(losses[0], InvalidState), out
        r = await row(env, w)
        assert r["status_version"] == v + 1 and r["status"] == wins[0][0].to_status
        assert await env.pools.identity.fetchval(
            "SELECT count(*) FROM score_events WHERE worker_id=$1 AND kind='admin_override'", w) == 1
        assert await i8(env, w) == []


async def test_race_same_key_twice_at_once(env, svc):
    w = await env.worker()
    v = (await row(env, w))["status_version"]
    admin = uuid.uuid4()
    out = await asyncio.gather(*[svc.set_status(admin, w, "same", act(WorkerAction.PROBATION, v)) for _ in range(6)])
    assert sorted(r for _, r in out) == [False] + [True] * 5
    assert len({o[0].saga.saga_id for o in out}) == 1
    assert (await row(env, w))["status_version"] == v + 1


async def test_race_admin_cut_off_vs_a_running_probation_saga(env, svc):
    """The saga's outcome step and an admin's cut_off both lock the worker row first: whichever wins,
    the other sees the new state (outcome: not on probation any more; cut_off: version moved)."""
    lad = env.new_ladder(saga_delay_s=0)
    s = PgWorkerService(env.pools, env.router, lad)
    for round_ in range(4):
        admin, w = uuid.uuid4(), await env.worker()
        await env.seed_labels(w, [secrets.randbelow(4096) for _ in range(4)])
        res = await do(env, s, admin, w, WorkerAction.PROBATION)
        v = res.worker.status_version

        async def drive():
            for _ in range(40):
                await lad.run_sagas_once()
                await asyncio.sleep(0)

        out = await asyncio.gather(
            s.set_status(admin, w, uuid.uuid4().hex, act(WorkerAction.CUT_OFF, v, note="r")),
            drive(), return_exceptions=True)
        cut = out[0]
        assert not isinstance(out[1], BaseException), out[1]
        if isinstance(cut, BaseException):
            assert isinstance(cut, InvalidState), cut                      # the saga's outcome came first
        for _ in range(60):                                                  # settle whatever is left
            if await lad.run_sagas_once() == 0:
                break
        r = await row(env, w)
        if not isinstance(cut, BaseException):
            assert r["status"] == "cut_off"
        assert r["status"] in ("cut_off", "flagged", "probation")
        assert await i8(env, w) == [], (round_, r["status"])


# --------------------------------------------------------------------------- list, detail, history


async def test_list_filters_and_keyset_paging(env, svc):
    marker = f"zz{secrets.token_hex(3)}"
    ids = []
    for i in range(7):
        wid = uuid.uuid4()
        await env.ladder.create_worker(CreateWorker(
            worker_id=wid, display_name=f"{marker}-{i}", country="MX" if i % 2 else "CO",
            status=WorkerStatus.STANDARD if i < 5 else WorkerStatus.PROBATION))
        await env.pools.identity.execute(
            "UPDATE workers SET created_at = now() - make_interval(secs => $2) WHERE worker_id=$1", wid, float(i * 10))
        ids.append(wid)
    page = await svc.list_workers(q=marker.upper(), limit=3)
    assert len(page.items) == 3 and page.next_cursor
    seen = [i.worker_id for i in page.items]
    page2 = await svc.list_workers(q=marker, limit=3, cursor=page.next_cursor)
    page3 = await svc.list_workers(q=marker, limit=3, cursor=page2.next_cursor)
    seen += [i.worker_id for i in page2.items] + [i.worker_id for i in page3.items]
    assert page3.next_cursor is None and seen == ids                    # newest first, no gaps or repeats
    only_prob = await svc.list_workers(q=marker, status=WorkerStatus.PROBATION)
    assert {i.display_name for i in only_prob.items} == {f"{marker}-5", f"{marker}-6"}
    mx = await svc.list_workers(q=marker, country="MX")
    assert {i.display_name for i in mx.items} == {f"{marker}-1", f"{marker}-3", f"{marker}-5"}
    by_id = await svc.list_workers(q=str(ids[2]))
    assert [i.worker_id for i in by_id.items] == [ids[2]]
    with pytest.raises(InvalidPayload):
        await svc.list_workers(country="FR")
    with pytest.raises(InvalidPayload):
        await svc.list_workers(cursor="not-a-cursor")
    assert (await svc.list_workers(q="%_" + marker)).items == []         # LIKE metacharacters are literal


async def test_list_and_detail_carry_the_reviewer_flag_and_the_saga(env, svc):
    admin = uuid.uuid4()
    rv = await env.worker(WorkerStatus.REVIEWER)
    for i in range(30):
        await feed(env, [ev("DisputeResolved", 0, dispute_id=uuid.uuid4(), dispute_ref="d", task_id=uuid.uuid4(),
                            kind="review_rejected", resolution="reject" if i < 22 else "approve",
                            resolved_by=uuid.uuid4(), labeler_id=await env.worker(), label_id=None,
                            reviewer_id=rv, correction_id=None, choice="uphold" if i < 22 else "overturn")])
    page = await svc.list_workers(q=str(rv))
    [it] = page.items
    assert it.reviewer.calls == 30 and it.reviewer.upheld == 22 and it.reviewer.overturned == 8
    assert it.reviewer.last100_calls == 30 and it.reviewer.below_threshold is True      # 73 % < 85 %
    d = await svc.get_worker_detail(rv)
    assert d.reviewer.below_threshold and d.allowed_actions == ["probation", "cut_off", "demote"]
    res = await do(env, svc, admin, rv, WorkerAction.PROBATION)
    d = await svc.get_worker_detail(rv)
    assert d.saga.saga_id == res.saga.saga_id and d.sagas[0].saga_id == res.saga.saga_id
    ok = await env.worker(WorkerStatus.REVIEWER)
    for i in range(25):
        await feed(env, [ev("DisputeResolved", 0, dispute_id=uuid.uuid4(), dispute_ref="d", task_id=uuid.uuid4(),
                            kind="review_rejected", resolution="reject", resolved_by=uuid.uuid4(),
                            labeler_id=await env.worker(), label_id=None, reviewer_id=ok, correction_id=None,
                            choice="uphold")])
    [it] = (await svc.list_workers(q=str(ok))).items
    assert it.reviewer.upheld_rate == 1.0 and it.reviewer.below_threshold is False
    # a reviewer with too few calls is not flagged
    few = await env.worker(WorkerStatus.REVIEWER)
    await feed(env, [ev("DisputeResolved", 0, dispute_id=uuid.uuid4(), dispute_ref="d", task_id=uuid.uuid4(),
                        kind="review_rejected", resolution="approve", resolved_by=uuid.uuid4(),
                        labeler_id=await env.worker(), label_id=None, reviewer_id=few, correction_id=None,
                        choice="overturn")])
    [it] = (await svc.list_workers(q=str(few))).items
    assert it.reviewer.upheld_rate == 0.0 and it.reviewer.below_threshold is False


async def test_detail_recent_labels_and_unknown_worker(env, svc):
    w = await env.worker()
    for i in range(3):
        await feed(env, [ev("LabelSubmitted", 5 + i, task_id=uuid.uuid4(), task_ref="t", label_id=uuid.uuid4(),
                            worker_id=w, kind="label", project_id=env.project, asset_id=uuid.uuid4(),
                            next_state="approved" if i == 0 else "in_review",
                            created_at=(datetime.now(timezone.utc) - timedelta(minutes=i)).isoformat())])
    d = await svc.get_worker_detail(w)
    assert d.labels_total == 3 and d.labels_7d == 3 and len(d.recent_labels) == 3
    assert [r.outcome for r in d.recent_labels] == ["approved", "submitted", "submitted"]
    assert d.recent_labels[0].task_ref.startswith("t")
    with pytest.raises(NotFound):
        await svc.get_worker_detail(uuid.uuid4())
    with pytest.raises(NotFound):
        await svc.history(uuid.uuid4())


async def test_history_timeline_has_overrides_sagas_and_pages(env, svc):
    admin, w = uuid.uuid4(), await env.worker()
    await feed(env, [check_pass(w) for _ in range(3)])
    await do(env, svc, admin, w, WorkerAction.PROBATION, note="p-note")
    await do(env, svc, admin, w, WorkerAction.CUT_OFF, note="c-note")
    full = await svc.history(w, limit=50)
    kinds = [e.kind for e in full.items]
    assert kinds.count("admin_override") == 2 and kinds.count("check_pass") == 3
    assert "status_change" not in kinds                                    # folded into the overrides
    assert kinds.count("saga_started") == 2
    ov = [e for e in full.items if e.kind == "admin_override"]
    assert {(e.action, e.admin_id, e.note, e.to_status) for e in ov} == {
        ("probation", admin, "p-note", "probation"), ("cut_off", admin, "c-note", "cut_off")}
    assert all(full.items[i].at >= full.items[i + 1].at for i in range(len(full.items) - 1))
    seen, cursor = [], None
    for _ in range(10):
        pg = await svc.history(w, limit=2, cursor=cursor)
        seen += [e.entry_id for e in pg.items]
        cursor = pg.next_cursor
        if not cursor:
            break
    assert seen == [e.entry_id for e in full.items]
