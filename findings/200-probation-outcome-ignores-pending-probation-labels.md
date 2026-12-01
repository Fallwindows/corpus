# FINDING-200: probation ends ("flagged") before reviews of probation-time labels are confirmed, so a worker with multiple bad labels is never cut off

**Severity:** high. The user's core ladder rule ("multiple bad labels mean cut-off") can be bypassed by timing alone.

**Contract violated:** behavior.md §7 Rulings (decisions.md #10): "Additional bad" during probation means confirmed recheck failures **plus** confirmed rejections (admin `DisputeResolved reject`, review_rejected / consensus_disagreement) of labels the worker submitted while on probation. One or more additional bad labels means `cut_off`. Also SPEC "Decided features": multiple bad → cut off; all work rechecked on cut-off. Invariant I8 (status = replay of score_events through §7).

**Where:**
- `corpus/identity/sagas.py` `SagaRunner.step` / `_probation_outcome` (lines 109-112, 251-283): the outcome fires as soon as `passed + failed >= queued`. `queued` counts only the **rechecks** of pre-probation labels. Nothing waits for the probation-time labels that are still `in_review` or `disputed` (every one of them is reviewed per §4).
- `corpus/identity/ladder.py` `_apply` check_fail branch (lines 212-226, 256-264): a check_fail is tagged `probation_saga` only while a probation saga is `running` or `waiting_results`. Once the saga is `done` and the worker is `flagged`, `flagged ∈ _SPOT_CHECK_STATUSES`. The late confirmation therefore starts a **new probation** instead of counting as an additional bad label.

**Failure scenario:**
1. Worker W fails a spot check and moves to `probation`. The saga queues rechecks for W's approved labels.
2. While on probation, W submits label L. It is reviewed (§4), the reviewer rejects it, and `disputed` waits for an admin.
3. Reviewers approve all of W's rechecks before the admin reaches L's dispute. `_probation_outcome` sees `failed=0` and `probation_bad=0` and sets W to `flagged`.
4. The admin rejects L (confirmed bad, submitted during probation). The ladder sees status `flagged` and moves W to `probation` again with a new saga. This is not `cut_off`. The new saga does not count L, because L was created before the new saga started.
5. If the second probation is clean, W returns to `flagged`. The second probation does recheck W's labels up to its own `not_before`. What is lost is the cut-off: W has two confirmed bad labels, but W is never set to `cut_off` and can keep labeling. W's labels in review, consensus or dispute are never covered by a cut-off recheck either.

SPEC "Decided features": "One bad result means they're flagged; several means they're cut off". W has several bad results and ends up flagged or in a repeating probation.

Not previously reported: handoff/ladder-identity.md describes this outcome rule as intended, and no test covers it.

Admin queues are usually slower than recheck reviews, so this ordering is likely in practice. If there are no approved pre-probation labels, `queued=0` and the outcome fires about 2×TTL after probation starts.

**Reproduction (CONFIRMED by running):** the test is
`<scratch>`.
It reuses the fixtures from `corpus/identity/tests/`. Run it with
`.venv/bin/python -m pytest -c pyproject.toml --rootdir . <file> -s`.
```python
w, labels, _ = await _probation_with_labels(env, lad)                 # probation, rechecks queued
[(t, b)] = await env.seed_labels(w, [600], state="in_review", start=later)  # probation-time label
await env.set_task_state(t, b, "disputed")                           # reviewer rejected, admin pending
for r in await rechecks_for(env, labels):
    await feed(lad, await env.decide_recheck(r, approve=True))
await drive(lad)                                                     # -> flagged
await env.set_task_state(t, b, "rejected"); await feed(lad, [resolved(w, t, b)])
assert (await lad.get_worker(w)).status == "cut_off"                 # FAILS: status is 'probation'
```
Observed: `AssertionError: worker ended probation, expected cut_off`. Status went probation → flagged → probation.

**Suggested fix direction:** make the probation outcome wait until no probation-time label of the worker is still open, i.e. no task with a label created ≥ saga.created_at in `in_review`, `in_consensus` or `disputed`. Do this check in the verify pass or in `_probation_outcome` with a shard fan-out. Alternatively, when a check_fail arrives for a label created during a probation saga that is already `done` (match on time window, not on "active"), count it against that saga and apply the cut-off rule directly instead of starting a new probation.


## Fixed
Merged from branch worktree-agent-a1090d8b2ea9ba8c7; see decisions.md #30/#31.
