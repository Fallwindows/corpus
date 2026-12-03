"""Ladder side of UI stage step 5 (decisions.md #52-#54): ReviewRecorded switches on `outcome`
(fix), accept_correction is a confirmed failure, and gold_wrong voids a gold fail — with the I8
replay of the invariant checker agreeing at every step."""
from __future__ import annotations

import uuid

import pytest

from corpus.common.projects import create_project
from corpus.contracts.interfaces import ProjectConfig, WorkerStatus
from corpus.identity.tests.conftest import ev
from tests.invariants.check import Report, _check_ladder_replay

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def feed(ladder, events, times=1):
    for _ in range(times):
        for e in events:
            await ladder.handle_event(e)


async def i8(env, worker) -> list[str]:
    rep = Report()
    async with env.pools.identity.acquire() as c:
        await _check_ladder_replay(c, rep)
    return [v.detail for v in rep.violations if v.entity_ids.get("worker_id") == str(worker)]


async def facts(env, worker) -> list[str]:
    return [r["kind"] for r in await env.pools.identity.fetch(
        "SELECT kind FROM score_events WHERE worker_id=$1 AND kind <> 'status_change' "
        "ORDER BY created_at", worker)]


def review(worker, decision, outcome=None, recheck=False):
    return ev("ReviewRecorded", 0, review_id=uuid.uuid4(), review_task_id=uuid.uuid4(),
              reviewed_task_id=uuid.uuid4(), label_id=uuid.uuid4(), reviewer_id=uuid.uuid4(),
              labeler_id=worker, decision=decision, is_recheck=recheck, outcome=outcome,
              correction_id=uuid.uuid4() if decision == "fix" else None)


def resolved(worker, task, resolution, kind, gold_wrong=False, project=None, bucket=0):
    return ev("DisputeResolved", bucket, dispute_id=uuid.uuid4(), dispute_ref="d", task_id=task,
              kind=kind, resolution=resolution, resolved_by=uuid.uuid4(), labeler_id=worker,
              label_id=uuid.uuid4(), reviewer_id=None, correction_id=None, gold_wrong=gold_wrong,
              project_id=project)


def gold(worker, task, passed, project):
    return ev("GoldScored", 0, task_id=task, label_id=uuid.uuid4(), worker_id=worker,
              project_id=project, passed=passed, score=1.0 if passed else 0.0)


async def small_trial_project(env, n=3):
    pid = uuid.uuid4()
    await create_project(env.pools.identity, ProjectConfig(
        project_id=pid, name="trial", schema_id="freeform", schema_version=1,
        comparer="freeform_exact", trial_size=n))
    return pid


# --------------------------------------------------------------------------- fix outcome


async def test_review_outcome_drives_check_facts(env):
    w = await env.worker()
    await feed(env.ladder, [review(w, "fix", "approve")], times=2)   # minor fix (replayed)
    await feed(env.ladder, [review(w, "fix", "reject")])             # major fix: waits for admin
    await feed(env.ladder, [review(w, "approve")])                   # legacy event: no outcome
    assert await facts(env, w) == ["check_pass", "check_pass"]
    v = await env.ladder.get_worker(w)
    assert (v.status, v.checks_passed, v.checks_failed) == (WorkerStatus.STANDARD, 2, 0)
    assert await i8(env, w) == []


async def test_accept_correction_is_a_confirmed_failure(env):
    w = await env.worker()
    await feed(env.ladder, [resolved(w, uuid.uuid4(), "accept_correction", "review_rejected")])
    v = await env.ladder.get_worker(w)
    assert v.status == WorkerStatus.PROBATION and v.checks_failed == 1
    w2 = await env.worker(WorkerStatus.PROBATION)
    await feed(env.ladder, [resolved(w2, uuid.uuid4(), "accept_correction", "recheck_failed"),
                            resolved(w2, uuid.uuid4(), "approve", "recheck_failed")])
    assert await facts(env, w2) == ["recheck_fail", "recheck_pass"]
    assert await i8(env, w) == []


# --------------------------------------------------------------------------- gold_wrong


async def test_gold_wrong_returns_an_only_fail_to_trial(env):
    pid = await small_trial_project(env, 3)
    w = await env.worker(WorkerStatus.TRIAL)
    t_pass, t_fail = uuid.uuid4(), uuid.uuid4()
    await feed(env.ladder, [gold(w, t_pass, True, pid), gold(w, t_fail, False, pid)])
    assert (await env.ladder.get_worker(w)).status == WorkerStatus.TRIAL_FAILED
    assert await i8(env, w) == []
    over = resolved(w, t_fail, "approve", "gold_failed", gold_wrong=True, project=pid)
    await feed(env.ladder, [over], times=3)                     # replays are no-ops
    v = await env.ladder.get_worker(w)
    assert (v.status, v.trial_passes, v.status_version) == (WorkerStatus.TRIAL, 2, 3)
    assert await i8(env, w) == []
    changes = [e.payload["to"] for e in env.published if e.aggregate_id == w]
    assert changes == ["trial_failed", "trial"]
    await feed(env.ladder, [gold(w, uuid.uuid4(), True, pid)])
    v = await env.ladder.get_worker(w)
    assert (v.status, v.trial_passes) == (WorkerStatus.STANDARD, 3)
    assert await i8(env, w) == []


async def test_gold_wrong_keeps_trial_failed_while_another_fail_stands(env):
    pid = await small_trial_project(env, 3)
    w = await env.worker(WorkerStatus.TRIAL)
    f1, f2 = uuid.uuid4(), uuid.uuid4()
    await feed(env.ladder, [gold(w, f1, False, pid), gold(w, f2, False, pid)])
    await feed(env.ladder, [resolved(w, f1, "approve", "gold_failed", True, pid)])
    assert (await env.ladder.get_worker(w)).status == WorkerStatus.TRIAL_FAILED
    assert await i8(env, w) == []
    await feed(env.ladder, [resolved(w, f2, "approve", "gold_failed", True, pid)])
    v = await env.ladder.get_worker(w)
    assert (v.status, v.trial_passes) == (WorkerStatus.TRIAL, 2)
    assert await i8(env, w) == []


async def test_gold_wrong_reaching_trial_size_goes_straight_to_standard(env):
    pid = await small_trial_project(env, 3)
    w = await env.worker(WorkerStatus.TRIAL)
    f = uuid.uuid4()
    await feed(env.ladder, [gold(w, uuid.uuid4(), True, pid), gold(w, f, False, pid),
                            gold(w, uuid.uuid4(), True, pid)])   # last pass lands after the fail
    v = await env.ladder.get_worker(w)
    assert (v.status, v.trial_passes) == (WorkerStatus.TRIAL_FAILED, 1)
    await feed(env.ladder, [resolved(w, f, "approve", "gold_failed", True, pid)])
    v = await env.ladder.get_worker(w)
    # every pass counts (incl. the one scored while trial_failed): one status change, no loss
    assert (v.status, v.trial_passes, v.status_version) == (WorkerStatus.STANDARD, 3, 3)
    assert await i8(env, w) == []


async def test_gold_wrong_before_its_gold_fail_arrives(env):
    """Different aggregates, so the overturn may be consumed before the GoldScored fail."""
    pid = await small_trial_project(env, 3)
    w = await env.worker(WorkerStatus.TRIAL)
    f = uuid.uuid4()
    await feed(env.ladder, [resolved(w, f, "approve", "gold_failed", True, pid)])
    assert (await env.ladder.get_worker(w)).status == WorkerStatus.TRIAL
    await feed(env.ladder, [gold(w, f, False, pid)], times=2)
    v = await env.ladder.get_worker(w)
    assert (v.status, v.trial_passes) == (WorkerStatus.TRIAL, 1)  # counted as a pass
    assert await i8(env, w) == []
    await feed(env.ladder, [gold(w, uuid.uuid4(), True, pid), gold(w, uuid.uuid4(), True, pid)])
    assert (await env.ladder.get_worker(w)).status == WorkerStatus.STANDARD
    assert await i8(env, w) == []


async def test_gold_wrong_ignored_for_a_plain_approve(env):
    pid = await small_trial_project(env, 3)
    w = await env.worker(WorkerStatus.TRIAL)
    f = uuid.uuid4()
    await feed(env.ladder, [gold(w, f, False, pid),
                            resolved(w, f, "approve", "gold_failed", False, pid)])
    assert (await env.ladder.get_worker(w)).status == WorkerStatus.TRIAL_FAILED
    assert await facts(env, w) == ["gold_fail"]


async def test_i8_flags_a_return_to_trial_without_an_overturn(env):
    """Seeded violation for the new I8 clause: trial_failed -> trial needs a gold_overturned fact."""
    pid = await small_trial_project(env, 3)
    w = await env.worker(WorkerStatus.TRIAL)
    await feed(env.ladder, [gold(w, uuid.uuid4(), False, pid)])
    src = uuid.uuid4()
    await env.pools.identity.execute(
        "INSERT INTO score_events (score_event_id, worker_id, source_event_id, kind, detail) "
        "VALUES ($1,$2,$3,'status_change',$4)", uuid.uuid4(), w, src,
        {"from": "trial_failed", "to": "trial", "reason": "forged", "status_version": 3})
    await env.pools.identity.execute(
        "UPDATE workers SET status='trial', status_version=3 WHERE worker_id=$1", w)
    out = await i8(env, w)
    assert any("trial_failed->trial" in d and "gold_overturned" in d for d in out), out
    assert any("still trial despite a gold_fail" in d for d in out), out


async def test_probation_outcome_waits_for_an_accept_correction_fact(env):
    """FINDING-200 for #53: a probation-time label approved through accept_correction is a
    confirmed rejection; while its check_fail is unconsumed the outcome must wait, and once
    consumed it counts as an additional bad (cut_off, not flagged)."""
    from datetime import datetime, timedelta, timezone
    from corpus.identity.tests.test_ladder import _probation_with_labels, drive, rechecks_for
    lad = env.new_ladder()
    later = datetime.now(timezone.utc) + timedelta(seconds=5)
    w, labels, _old = await _probation_with_labels(env, lad)
    [(t, b)] = await env.seed_labels(w, [603], state="approved", start=later)
    pool = await env.pools.shard(await env.shard_of(b))
    aid = await pool.fetchval("SELECT asset_id FROM tasks WHERE task_id=$1", t)
    await pool.execute(
        "INSERT INTO disputes (dispute_id, bucket, asset_id, task_id, kind, state, resolution, "
        "resolved_by, resolved_at) VALUES ($1,$2,$3,$4,'review_rejected','resolved',"
        "'accept_correction',$5,now())", uuid.uuid4(), b, aid, t, uuid.uuid4())
    for r in await rechecks_for(env, labels):
        await feed(lad, await env.decide_recheck(r, approve=True))
    await drive(lad)
    assert (await lad.get_worker(w)).status == WorkerStatus.PROBATION
    await feed(lad, [resolved(w, t, "accept_correction", "review_rejected", bucket=b)])
    await drive(lad)
    assert (await lad.get_worker(w)).status == WorkerStatus.CUT_OFF
    # the cut-off saga does not recheck the accept_correction task (#53)
    await drive(lad)
    assert not await env.tasks_of("kind='recheck' AND parent_task_id=$1", t)
