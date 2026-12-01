# FINDING-201: worker status is read once, before the WRONG_SHARD retry loop, so labels are accepted long after cut-off/probation (more than 2×TTL)

**Severity:** medium. A cut-off worker's label is accepted, and a probation worker's label can skip both the probation review and the probation recheck window. The window opens whenever a bucket move or fence coincides with a status change.

**Contract violated:** behavior.md §2 ("Submit re-checks status (from cache)... sagas start scanning only after `not_before = status_change_time + 2 × TTL`"). Invariant I8: "no label of theirs was *created* later than status-change time + 2×TTL". §7 ruling #9: probation rechecks cover labels up to `not_before`; later labels are all reviewed at submit.

**Where:** `corpus/core/tasks/engine.py` `PgTaskEngine.submit`, lines 305-311. `status = ...status_cache.get(worker_id)` runs once, outside `router.with_bucket(...)`. `with_bucket` (`corpus/core/routing/router.py` 263-296) keeps retrying on `WrongShard` until a 7 s deadline (decisions.md #17). The deadline is only checked at the start of each attempt, and an attempt can block on `owned_buckets ... FOR SHARE` behind a fence. The stale `status` is then used in `_submit_tx`, both for the cut_off/trial_failed gate (line 344) and for the probation review decision in `_after_label` (line 448). `PgReviewService.decide` (`corpus/core/review/service.py` 113) has the same pattern for the reviewer-status gate.

The 2×TTL margin assumes "cache staleness ≤ TTL, and the request finishes immediately". The request can actually outlive the read by about 7 s or more: TTL staleness (5 s) + retry budget (7 s) + fence wait gives more than 10 s.

**Failure scenario:** W's submit reads status `standard`. Immediately afterwards the ladder sets W to `cut_off` (or `probation`). The bucket is fenced for a move, so `with_bucket` retries for about 6.5 s, and the submit then commits with the stale status:
- cut_off: the label is accepted (`approved`, ledger row written). Its `created_at` can exceed change + 2×TTL, which violates I8.
- probation: `_after_label` sees `standard` and approves the label without review. If `created_at > not_before` the probation saga (bounded by `not_before`) never rechecks it either, so a probation-time label escapes every check.

**What the run confirms, and what is derived:** the run confirms that the status is not re-read and that a cut-off worker's label is accepted 6.4 s after the change. The `> not_before` (10 s) consequences (I8 violation, the probation label escaping both review and the recheck window) are derived, not run. They need an additional ~3.6 s of real cache staleness (TTL 5 s, e.g. the ladder's cache invalidate fails or races with a concurrent re-set) or a fence wait inside the last retry attempt.

**Reproduction (CONFIRMED by running):** the test is
`<scratch>`.
It uses the real `PgTaskEngine` + `ShardRouter` from `corpus/core/tasks/tests/helpers.make_env`. Steps:
1. Claim a task.
2. Set `owned_buckets.state='fenced'` for its bucket.
3. Wrap the status cache so that, right after returning `standard`, the status flips to `cut_off`.
4. Unfence after 6.5 s.

Core of the test:
```python
lease = await env.engine.claim(w, ClaimRequest(project_id=p.project_id))
await pool.execute("UPDATE owned_buckets SET state='fenced' WHERE bucket=$1", b)   # move in flight
orig_get = env.status.get
async def get_then_cut_off(wid):
    r = await orig_get(wid)                                # 'standard'
    env.status.set(wid, WorkerStatus.CUT_OFF)              # ladder cuts W off right after the read
    changed_at.setdefault("t", await pool.fetchval("SELECT clock_timestamp()"))
    return r
env.status.get = get_then_cut_off
asyncio.create_task(unfence_after(6.5))                    # < 7 s router retry budget
res, _ = await env.engine.submit(w, lease.task_ref, "k", SubmitRequest(...))   # accepted
```
Output: `submit took 6.63 s`, `status now: cut_off | submit accepted: approved | label created 6.405371 s after cut-off`. With real cache staleness (up to the 5 s TTL) on top, the label lands about 11.4 s after the change, which is past `not_before` (10 s).

**Suggested fix direction:** read the status inside each attempt, i.e. in `_submit_tx` and `_decide_tx`, after the bucket check. An even stronger option: compare the cached `status_version` with the identity value when the attempt starts later than T_read + small slack. Or bound the whole request (cache read → commit) to less than TTL and fail with UNAVAILABLE beyond that, so the 2×TTL argument holds.


## Fixed in d9d7483
See merge commit message and decisions.md.
