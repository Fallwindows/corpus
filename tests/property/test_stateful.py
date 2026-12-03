"""Hypothesis stateful test: the REAL PgTaskEngine + PgReviewService + PgAdminService + PgLadder +
ShardRouter (+ the real corpus.rebalancer for bucket moves) on temp_cluster(n_shards=4), driven
against a model of behavior.md §3–§8.

Every example gets a fresh project (double_label_rate / spot_check_rate drawn from {0, 1} so the
follow-up of every submit is deterministic and predictable by the model) and fresh workers. The
model predicts every response (lease token, error code, next_state, replay body, parent state)
and after every step the DB state of every task of the project must equal the model. At teardown
the cluster is quiesced (leases expired + swept, outbox relayed, ladder fed, sagas run) and the
full invariant checker must report zero violations.

Rules: claim (labeler / reviewer), submit (valid / invalid payload / replay / conflicting replay /
stale token), late submit (an expired lease nobody took, <= 30 min old: success, version + 1;
older: LEASE_EXPIRED / INVALID_STATE), release, skip (release + exclusion for good), expire (+ sweep), review approve/reject, review fix (minor = same text,
major = other text, freeform_exact) + its preview, admin resolve incl. accept_correction (only on a
dispute carrying a correction, else INVALID_PAYLOAD), decision-card resolve (every dispute behind
the card moves together, decisions.md #57), ladder event delivery (duplicated +
reordered), bucket move between shards mid-run (real rebalancer).
"""
from __future__ import annotations

import asyncio
import os
import random
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, Phase, settings, strategies as st
from hypothesis.stateful import (RuleBasedStateMachine, initialize, invariant, precondition, rule,
                                 run_state_machine_as_test)

from corpus.common.errors import CorpusError
from corpus.common.ids import parse_dispute_ref, parse_task_ref
from corpus.contracts.interfaces import (ClaimRequest, Decision, PreviewFixRequest, Resolution,
                                         ResolveRequest, ReviewDecision, ReviewRequest, Role,
                                         SubmitRequest, WorkerStatus)
from tests.invariants.check import check
from tests.invariants.harness import (Pump, expire_leases, make_env, new_project, new_workers,
                                      relay_all, seed_tasks, sweep_all, write_metrics)

MAX_EXAMPLES = int(os.environ.get("CORPUS_PROP_EXAMPLES", "25"))
STEPS = int(os.environ.get("CORPUS_PROP_STEPS", "40"))
K = st.integers(0, 10**6)
POOL = {"label": "label", "double_label": "label", "gold": "gold", "review": "review",
        "recheck": "review"}
DONE_STATES = {"approved", "rejected", "disputed", "in_review", "in_consensus", "recheck_pending"}


class World:
    """One event loop + one cluster for the whole test (examples share it; each uses its own
    project, so the model only covers its own rows)."""

    def __init__(self, run_dir: Path):
        self.loop = asyncio.new_event_loop()
        self.run_dir = run_dir
        self._cm = make_env(4, run_dir=run_dir, saga_delay_s=0.0)
        self.env = self.run(self._cm.__aenter__())
        self.pump = Pump(self.env)
        self.trace: list[str] = []
        self.stats = __import__("collections").Counter()

    def run(self, coro):
        return self.loop.run_until_complete(coro)

    def close(self):
        try:
            self.run(self._cm.__aexit__(None, None, None))
        finally:
            self.loop.close()


@dataclass
class T:
    ref: str
    kind: str
    state: str
    token: int = 0
    holder: uuid.UUID | None = None
    excluded: set = field(default_factory=set)
    parent: str | None = None
    expired: bool = False
    ancient: bool = False            # the lease ended > 30 min ago (no late submit; decisions.md #72)
    late_holder: uuid.UUID | None = None   # queued after an expiry / release of an ENDED lease: may still submit
    late_token: int = 0


@dataclass
class Done:
    worker: uuid.UUID
    ref: str
    key: str
    req: Any
    body: Any
    op: str


class CorpusMachine(RuleBasedStateMachine):
    W: World = None   # set by the test

    def __init__(self):
        super().__init__()
        self.w = self.W
        self.env = self.w.env
        self.tasks: dict[str, T] = {}
        self.done: list[Done] = []
        self.texts: dict[str, str] = {}       # label task ref -> submitted text
        self.corrected: set[str] = set()      # disputed task refs whose open dispute has a fix
        self.moved = False

    # ------------------------------------------------------------------ helpers
    def run(self, coro):
        return self.w.run(coro)

    def note(self, s: str) -> None:
        self.w.trace.append(s)

    async def _status(self, wid) -> str:
        return (await self.env.ladder.get_worker(wid)).status.value

    def status(self, wid) -> str:
        return self.run(self._status(wid))

    def sync_new_tasks(self) -> None:
        """Pick up tasks created by the services (children, saga rechecks) and saga-driven parent
        transitions (approved -> recheck_pending, the only change the model does not drive)."""
        async def go():
            rows = []
            for sid in self.env.pools.shard_ids():
                rows += await (await self.env.pools.shard(sid)).fetch(
                    "SELECT t.task_id, t.bucket, t.kind, t.state, t.lease_version, t.leased_by, "
                    "t.excluded_workers, t.parent_task_id, p.bucket pb FROM tasks t LEFT JOIN tasks p "
                    "ON p.task_id = t.parent_task_id WHERE t.project_id=$1 AND EXISTS (SELECT 1 FROM "
                    "owned_buckets ob WHERE ob.bucket=t.bucket AND ob.state='active')", self.project.project_id)
            return rows
        from corpus.common.ids import task_ref
        for r in self.run(go()):
            ref = task_ref(r["bucket"], r["task_id"])
            t = self.tasks.get(ref)
            if t is None:
                self.tasks[ref] = T(ref, r["kind"], r["state"], r["lease_version"], r["leased_by"],
                                    set(r["excluded_workers"]),
                                    task_ref(r["pb"], r["parent_task_id"]) if r["parent_task_id"] else None)
                assert r["state"] == "queued", f"new task {ref} born {r['state']}"
                if r["kind"] == "recheck":
                    self.note(f"recheck_seen {ref}")
            elif t.state == "approved" and r["state"] == "recheck_pending":
                t.state = "recheck_pending"   # saga queued a recheck

    async def _db_states(self) -> dict[str, tuple]:
        from corpus.common.ids import task_ref
        out = {}
        for sid in self.env.pools.shard_ids():
            for r in await (await self.env.pools.shard(sid)).fetch(
                    "SELECT task_id, bucket, state, lease_version, leased_by FROM tasks t WHERE "
                    "project_id=$1 AND EXISTS (SELECT 1 FROM owned_buckets ob WHERE ob.bucket=t.bucket "
                    "AND ob.state='active')", self.project.project_id):
                out[task_ref(r["bucket"], r["task_id"])] = (r["state"], r["lease_version"], r["leased_by"])
        return out

    def live_leases(self, w) -> list[T]:
        return [t for t in self.tasks.values() if t.state == "leased" and t.holder == w and not t.expired]

    def predict_error(self, t: T, w, token: int, late_allowed: bool = False) -> str | None:
        """The error code the engine must answer with, None = success. `late_allowed`: the submit
        endpoint, which accepts an expired lease of this worker that nobody else took, at most 30
        minutes old (decisions.md #72); review decisions never do."""
        if t.state == "queued":
            if late_allowed and t.late_holder == w and t.late_token == token == t.token:
                return None
            return "INVALID_STATE"
        if t.state != "leased":
            return "INVALID_STATE"
        if t.holder != w or t.token != token:
            return "LEASE_MISMATCH"
        if t.expired and not (late_allowed and not t.ancient):
            return "LEASE_EXPIRED"
        return None

    def is_late(self, t: T, w, token: int) -> bool:
        """Would a successful submit by `w` with `token` be a late one?"""
        return (t.state == "queued") or (t.state == "leased" and t.expired)

    # ------------------------------------------------------------------ setup
    # weighted toward dl=0, spot=1 so reviews / disputes / probation / rechecks are reached
    @initialize(dl=st.sampled_from([0.0, 0.0, 0.0, 1.0]), spot=st.sampled_from([1.0, 1.0, 0.0]),
                n=st.integers(3, 8), nb=st.integers(1, 3), seed=st.integers(0, 2**16))
    def setup(self, dl, spot, n, nb, seed):
        rng = random.Random(seed)
        random.seed(seed)      # the router shuffles claim order with the global RNG: keep replays stable
        self.project = self.run(new_project(self.env.pools, double_label_rate=dl,
                                            spot_check_rate=spot))
        self.labelers = self.run(new_workers(self.env.pools, 3))
        self.reviewers = self.run(new_workers(self.env.pools, 2, WorkerStatus.REVIEWER))
        self.admin = uuid.uuid4()
        self.buckets = [rng.randrange(4096) for _ in range(nb)]
        self.run(seed_tasks(self.env.pools, self.env.router, self.project,
                            [self.buckets[i % nb] for i in range(n)]))
        self.note(f"setup dl={dl} spot={spot} n={n} buckets={self.buckets}")
        self.sync_new_tasks()
        if spot >= 1.0 and dl == 0.0:
            # deterministic prefix (still model-checked): approve one label, reject + confirm
            # another → labeler on probation with a recheck saga, so the random steps that follow
            # exercise recheck tasks, probation-time labels and saga outcomes.
            self.reject_flow(0, 0, True, "a")

    # ------------------------------------------------------------------ claim
    @rule(i=st.integers(0, 4))
    def claim(self, i):
        self._claim(i, Role.REVIEWER if i >= 3 and i % 2 == 1 else Role.LABELER)

    @rule(i=st.integers(0, 4), text=st.sampled_from(["a", "b"]))
    def work(self, i, text):
        """A labeler (or a reviewer working the label pool) claims and submits straight away."""
        t = self._claim(i, Role.LABELER)
        if t is not None and t.kind in ("label", "double_label"):
            self._submit(t, text)

    @rule(j=st.integers(0, 1), mode=st.sampled_from(["approve", "reject", "minor", "major"]),
          preview=st.booleans())
    def review_work(self, j, mode, preview):
        t = self._claim(3 + j, Role.REVIEWER)
        if t is None:
            return
        if mode in ("approve", "reject"):
            self._review(t, mode == "approve")
        else:
            self._fix(t, mode == "minor", preview)

    def _claim(self, i, role):
        w = (self.labelers + self.reviewers)[i]
        status = self.status(w)
        pool = "review" if role == Role.REVIEWER else ("gold" if status == "trial" else "label")
        try:
            lease = self.run(self.env.engine.claim(w, ClaimRequest(project_id=self.project.project_id,
                                                                   role=role)))
            err = None
        except CorpusError as e:
            lease, err = None, e.code.value
        self.note(f"claim {w.hex[:6]} {role.value} -> {lease.task_ref if lease else err}")
        if status in ("cut_off", "trial_failed") or (role == Role.REVIEWER and status != "reviewer"):
            assert err == "WORKER_NOT_ALLOWED", err
            return None
        if len(self.live_leases(w)) >= 3:
            # Best-effort cap (decisions.md #7): Redis ops time out after 0.25 s on a busy shared
            # machine, and after a bucket move the cap may forget live leases (FINDING-002, which
            # has its own deterministic repro). Tolerate a miss here, count it.
            assert err in ("TOO_MANY_LEASES", None), (err, lease)
            if err:
                return None
            self.note(f"cap_missed moved={self.moved}")
        assert err is None, err
        self.sync_new_tasks()
        if lease is None:
            claimable = [t.ref for t in self.tasks.values() if t.state == "queued"
                         and POOL[t.kind] == pool and w not in t.excluded]
            assert not claimable, f"claim returned 204 but {claimable} are claimable by {w}"
            return None
        t = self.tasks[lease.task_ref]
        assert t.state == "queued" and POOL[t.kind] == pool and w not in t.excluded, t
        assert lease.lease_token == t.token + 1
        assert lease.kind.value == t.kind
        if t.kind in ("review", "recheck"):
            assert lease.label_under_review == {"text": self.texts.get(t.parent)}, lease
        if t.kind == "double_label":
            assert lease.label_under_review is None
        t.state, t.token, t.holder, t.expired = "leased", lease.lease_token, w, False
        t.ancient, t.late_holder = False, None
        self.env.acks.claim(w, lease)
        return t

    # ------------------------------------------------------------------ submit
    @staticmethod
    def _pick(k: int, xs: list):
        """Index-based choice: the SAME draws happen whatever the (external) state is, so
        Hypothesis replays stay consistent even though shard load scores, timing and the shared
        cluster make the service's choices nondeterministic."""
        return xs[k % len(xs)] if xs else None

    def _held(self, k, kinds=("label", "double_label")):
        held = [t for t in self.tasks.values() if t.state == "leased" and t.kind in kinds]
        return self._pick(k, held)

    @rule(k=K, text=st.sampled_from(["a", "b"]))
    def submit_valid(self, k, text):
        t = self._held(k)
        if t is not None:
            self._submit(t, text)

    def _submit(self, t, text, worker=None, token=None):
        w = worker or t.holder
        tok = t.token if token is None else token
        status = self.status(w)
        key = uuid.uuid4().hex
        req = SubmitRequest(lease_token=tok, schema_id="freeform", schema_version=1,
                            payload={"text": text})
        exp_err = self.predict_error(t, w, tok, late_allowed=True)
        late = exp_err is None and self.is_late(t, w, tok)
        if late and w in t.excluded:
            exp_err = "WORKER_NOT_ALLOWED"          # a skipper never gets the task back, late or not
        if exp_err is None and status in ("cut_off", "trial_failed"):
            exp_err = "WORKER_NOT_ALLOWED"
        try:
            res, rep = self.run(self.env.engine.submit(w, t.ref, key, req))
            err = None
        except CorpusError as e:
            err = e.code.value
        self.note(f"submit {t.ref} by {w.hex[:6]} text={text} late={late} -> {err or res.next_state}")
        assert err == exp_err, (err, exp_err, t)
        if err:
            return
        assert not rep
        assert res.late == late, (res.late, late)
        self.env.acks.submit(w, t.ref, key, res, rep, tok)
        self.done.append(Done(w, t.ref, key, req, res, "submit"))
        if late:
            self.w.stats["late_ok"] += 1
            t.token += 1                            # re-leased in the same transaction: version + 1
            t.expired, t.ancient, t.late_holder = False, False, None
        self.texts[t.ref] = text
        t.holder = None
        if t.kind == "label":
            if self.project.double_label_rate >= 1.0:
                exp = "in_consensus"
            elif status == "probation" or self.project.spot_check_rate >= 1.0:
                exp = "in_review"
            else:
                exp = "approved"
            assert res.next_state.value == exp, (res.next_state, exp, status)
            t.state = exp
        else:   # double_label: compare with the parent's text
            p = self.tasks[t.parent]
            agreed = self.texts[t.parent] == text
            exp = "approved" if agreed else "disputed"
            assert res.next_state.value == exp
            t.state = exp
            if p.state == "in_consensus":
                p.state = exp
        self.sync_new_tasks()

    @rule(k=K)
    def submit_invalid_payload(self, k):
        t = self._held(k)
        if t is None:
            return
        req = SubmitRequest(lease_token=t.token, schema_id="freeform", schema_version=1,
                            payload={"text": "x", "extra": 1})
        try:
            self.run(self.env.engine.submit(t.holder, t.ref, uuid.uuid4().hex, req))
            err = None
        except CorpusError as e:
            err = e.code.value
        exp = self.predict_error(t, t.holder, t.token, late_allowed=True) or (
            "WORKER_NOT_ALLOWED" if self.status(t.holder) in ("cut_off", "trial_failed") else "INVALID_PAYLOAD")
        self.note(f"submit_invalid {t.ref} -> {err}")
        assert err == exp, (err, exp)

    @rule(k=K, conflict=st.booleans())
    def submit_replay(self, k, conflict):
        d = self._pick(k, [d for d in self.done if d.op == "submit"])
        if d is None:
            return
        req = d.req
        if conflict:
            req = req.model_copy(update={"payload": {"text": d.req.payload["text"] + "z"}})
        try:
            res, rep = self.run(self.env.engine.submit(d.worker, d.ref, d.key, req))
            err = None
        except CorpusError as e:
            err = e.code.value
        self.note(f"replay {d.ref} conflict={conflict} -> {err or 'replay'}")
        if conflict:
            assert err == "IDEMPOTENCY_CONFLICT", err
        else:
            assert err is None and rep and res == d.body, (err, res, d.body)
            self.env.acks.submit(d.worker, d.ref, d.key, res, rep, req.lease_token)

    @rule(k=K, bump=st.integers(-1, 1), i=st.integers(0, 2))
    def submit_stale(self, k, bump, i):
        cand = [t for t in self.tasks.values() if t.kind in ("label", "double_label") and t.token > 0]
        if not cand:
            return
        t = self._pick(k, cand)
        w = self.labelers[i]
        tok = t.token + bump
        if t.state == "leased" and w == t.holder and bump == 0:
            tok = t.token - 1       # make it stale for sure
        if self.predict_error(t, w, tok, late_allowed=True) is None:
            return                  # that would be a (valid) late submit: the late_submit rule covers it
        req = SubmitRequest(lease_token=tok, schema_id="freeform", schema_version=1,
                            payload={"text": "a"})
        try:
            self.run(self.env.engine.submit(w, t.ref, uuid.uuid4().hex, req))
            err = None
        except CorpusError as e:
            err = e.code.value
        self.note(f"stale {t.ref} by {w.hex[:6]} tok={tok} (cur {t.token}) -> {err}")
        assert err == self.predict_error(t, w, tok, late_allowed=True), (err, t, tok)

    @rule(k=K, text=st.sampled_from(["a", "b"]))
    def late_submit(self, k, text):
        """Late submit (decisions.md #72): an ended lease nobody took, used by its own worker."""
        cand = [t for t in self.tasks.values() if t.kind in ("label", "double_label")
                and t.state == "queued" and t.late_holder is not None]
        t = self._pick(k, cand)
        if t is not None:
            self._submit(t, text, worker=t.late_holder, token=t.late_token)
            self.w.stats["late"] += 1

    # ------------------------------------------------------------------ release / expire
    @rule(k=K)
    def release(self, k):
        t = self._held(k, kinds=tuple(POOL))
        if t is None:
            return
        exp = self.predict_error(t, t.holder, t.token)
        if exp == "LEASE_EXPIRED":
            exp = None          # release does not check expiry (an expired lease may be returned)
        try:
            self.run(self.env.engine.release(t.holder, t.ref, uuid.uuid4().hex, t.token))
            err = None
        except CorpusError as e:
            err = e.code.value
        self.note(f"release {t.ref} -> {err}")
        assert err == exp, (err, exp)
        # a lease that had run out and is then given back is still an ended lease; one given back
        # while it was running is not (the leases row says when it ends)
        t.late_holder, t.late_token = ((t.holder, t.token) if t.expired and not t.ancient else (None, 0))
        t.state, t.holder, t.expired, t.ancient = "queued", None, False, False

    @rule(k=K, reason=st.sampled_from(["cant_see", "not_sure", "image_broken", "other"]))
    def skip(self, k, reason):
        """Release with skip (decisions.md #74): the worker is excluded for good."""
        t = self._held(k, kinds=tuple(POOL))
        if t is not None:
            self._skip(t, reason)

    @rule(i=st.integers(0, 4), reason=st.sampled_from(["cant_see", "not_sure", "image_broken", "other"]))
    def claim_and_skip(self, i, reason):
        """A worker claims a task and skips it at once (the phone flow: Skip on the first screen)."""
        t = self._claim(i, Role.LABELER)
        if t is not None:
            self._skip(t, reason)

    def _skip(self, t, reason):
        exp = self.predict_error(t, t.holder, t.token)
        if exp == "LEASE_EXPIRED":
            exp = None
        if exp is None and t.kind == "gold":
            exp = "INVALID_STATE"
        try:
            self.run(self.env.engine.release(t.holder, t.ref, uuid.uuid4().hex, t.token, skip=True,
                                             reason=reason))
            err = None
        except CorpusError as e:
            err = e.code.value
        self.note(f"skip {t.ref} {reason} -> {err}")
        assert err == exp, (err, exp)
        if err:
            return
        t.excluded.add(t.holder)
        t.late_holder, t.late_token = ((t.holder, t.token) if t.expired and not t.ancient else (None, 0))
        t.state, t.holder, t.expired, t.ancient = "queued", None, False, False

    @rule(k=K, sweep=st.booleans(), text=st.sampled_from(["a", "b"]))
    def expire_one_then_late_submit(self, k, sweep, text):
        """One lease runs out (the sweeper may or may not have run), and its worker submits late."""
        t = self._held(k)
        if t is None:
            return
        self.run(expire_leases(self.env.pools, [parse_task_ref(t.ref)[1]]))
        t.expired, t.ancient = True, False
        holder, token = t.holder, t.token
        if sweep:
            self.run(sweep_all(self.env))
            for x in self.tasks.values():           # the sweep returns EVERY expired lease
                if x.state == "leased" and x.expired:
                    x.late_holder, x.late_token = ((x.holder, x.token) if not x.ancient else (None, 0))
                    x.state, x.holder, x.expired, x.ancient = "queued", None, False, False
        self.note(f"expire_one {t.ref} sweep={sweep}")
        self._submit(t, text, worker=holder, token=token)

    @rule(sweep=st.booleans(), ancient=st.sampled_from([False, False, True]))
    def expire(self, sweep, ancient):
        held = [t for t in self.tasks.values() if t.state == "leased"]
        if not held:
            return
        self.run(expire_leases(self.env.pools, [parse_task_ref(t.ref)[1] for t in held],
                               seconds_ago=31 * 60.0 if ancient else 5.0))
        for t in held:
            t.expired, t.ancient = True, ancient
        if sweep:
            self.run(sweep_all(self.env))
            for t in held:
                t.late_holder, t.late_token = ((t.holder, t.token) if not ancient else (None, 0))
                t.state, t.holder, t.expired, t.ancient = "queued", None, False, False
        self.note(f"expire {len(held)} sweep={sweep} ancient={ancient}")

    # ------------------------------------------------------------------ review / admin
    @rule(k=K, approve=st.booleans())
    def review(self, k, approve):
        t = self._held(k, kinds=("review", "recheck"))
        if t is not None:
            self._review(t, approve)

    def _review(self, t, approve):
        dec = Decision.APPROVE if approve else Decision.REJECT
        key = uuid.uuid4().hex
        # §5 order: the reviewer's status is checked before the lease (a reviewer who labeled and
        # got a confirmed rejection is on probation while still holding a review lease)
        exp = ("WORKER_NOT_ALLOWED" if self.status(t.holder) != "reviewer"
               else self.predict_error(t, t.holder, t.token))
        try:
            res, rep = self.run(self.env.reviews.decide(t.holder, t.ref, key,
                                                        ReviewRequest(lease_token=t.token, decision=dec)))
            err = None
        except CorpusError as e:
            err = e.code.value
        self.note(f"review {t.ref} {dec.value} -> {err}")
        assert err == exp, (err, exp)
        if err:
            return
        self.env.acks.review(t.holder, t.ref, key, res, rep)
        p = self.tasks[t.parent]
        want_parent = {"review": "in_review", "recheck": "recheck_pending"}[t.kind]
        assert p.state == want_parent, (p, t)
        p.state = "approved" if approve else "disputed"
        assert res.reviewed_task_state.value == p.state
        t.state, t.holder = "approved", None
        self.sync_new_tasks()

    @rule(k=K, same=st.booleans(), preview=st.booleans())
    def review_fix(self, k, same, preview):
        t = self._held(k, kinds=("review", "recheck"))
        if t is not None:
            self._fix(t, same, preview)

    def _fix(self, t, same, preview):
        """decisions.md #52: the original is {"text": parent text}; a fix with the same text is
        minor (approve path), any other text is major (reject path + a correction)."""
        orig = self.texts.get(t.parent)
        text = orig if same else f"{orig}-fixed"
        exp = ("WORKER_NOT_ALLOWED" if self.status(t.holder) != "reviewer"
               else self.predict_error(t, t.holder, t.token))
        if preview:
            try:
                pv = self.run(self.env.reviews.preview_fix(t.holder, t.ref, PreviewFixRequest(
                    lease_token=t.token, corrected_payload={"text": text})))
                perr = None
            except CorpusError as e:
                perr, pv = e.code.value, None
            assert perr == exp, (perr, exp)
            if pv is not None:
                assert pv.severity == ("minor" if same else "major")
        key = uuid.uuid4().hex
        try:
            res, rep = self.run(self.env.reviews.decide(t.holder, t.ref, key, ReviewRequest(
                lease_token=t.token, decision=ReviewDecision.FIX,
                corrected_payload={"text": text})))
            err = None
        except CorpusError as e:
            err = e.code.value
        self.note(f"fix {t.ref} {'minor' if same else 'major'} -> {err}")
        assert err == exp, (err, exp)
        if err:
            return
        self.env.acks.review(t.holder, t.ref, key, res, rep)
        p = self.tasks[t.parent]
        assert p.state == {"review": "in_review", "recheck": "recheck_pending"}[t.kind], (p, t)
        p.state = "approved" if same else "disputed"
        assert res.reviewed_task_state.value == p.state
        assert res.severity == ("minor" if same else "major") and res.correction_id is not None
        if not same:
            self.corrected.add(t.parent)
        t.state, t.holder = "approved", None
        self.sync_new_tasks()

    @rule(i=st.integers(0, 2), j=st.integers(0, 1), admin_reject=st.booleans(),
          text=st.sampled_from(["a", "b"]))
    def reject_flow(self, i, j, admin_reject, text):
        """label → review APPROVE, then label → review REJECT → admin decision → ladder pump:
        drives disputes, check failures, probation and the recheck sagas (the earlier approved
        label is what the probation saga rechecks). {0,1} rates keep every step predictable."""
        for approve_first in (True, False):
            t = self._claim(i, Role.LABELER)
            if t is None or t.kind not in ("label", "double_label"):
                return
            self._submit(t, text)
            if not approve_first:
                break
            r = self._claim(3 + j, Role.REVIEWER)
            if r is None:
                return
            self._review(r, True)
        r = self._claim(3 + j, Role.REVIEWER)
        if r is None:
            return
        self._review(r, False)
        for dref, tref in self.run(self._open_disputes()):
            if tref == r.parent and self.tasks[tref].state == "disputed":
                req = ResolveRequest(resolution=Decision.REJECT if admin_reject else Decision.APPROVE)
                key = uuid.uuid4().hex
                res, rep = self.run(self.env.admin.resolve(self.admin, dref, key, req))
                self.env.acks.resolve(self.admin, dref, key, res, rep)
                self.tasks[tref].state = res.task_state.value
                self.corrected.discard(tref)
                assert res.task_state.value == ("rejected" if admin_reject else "approved")
                self.note(f"resolve {dref} {req.resolution.value} (flow)")
        self.run(self.w.pump())
        self.sync_new_tasks()

    @rule(i=st.integers(0, 2), j=st.integers(0, 1),
          choice=st.sampled_from(["accept_correction", "accept_correction", "approve", "reject"]),
          text=st.sampled_from(["a", "b"]))
    def fix_flow(self, i, j, choice, text):
        """label → a reviewer's MAJOR fix → the admin resolves the dispute carrying the correction
        (mostly accept_correction) → ladder pump: drives decisions.md #52/#53 end to end so the
        checker sees accepted corrections next to sagas and bucket moves."""
        t = self._claim(i, Role.LABELER)
        if t is None or t.kind not in ("label", "double_label"):
            return
        self._submit(t, text)
        r = self._claim(3 + j, Role.REVIEWER)
        if r is None:
            return
        self._fix(r, False, True)
        tref = r.parent
        if self.tasks[tref].state != "disputed" or tref not in self.corrected:
            return
        for dref, tr in self.run(self._open_disputes()):
            if tr != tref:
                continue
            key = uuid.uuid4().hex
            res, rep = self.run(self.env.admin.resolve(self.admin, dref, key,
                                                       ResolveRequest(resolution=Resolution(choice))))
            self.env.acks.resolve(self.admin, dref, key, res, rep)
            self.corrected.discard(tref)
            self.tasks[tref].state = res.task_state.value
            assert res.task_state.value == ("rejected" if choice == "reject" else "approved")
            self.note(f"acflow {choice} {dref}")
        n = self.run(self.w.pump())
        self.note(f"pump (fix_flow) -> {n}")
        self.sync_new_tasks()

    @rule(k=K, choice=st.sampled_from(["approve", "reject", "accept_correction"]),
          twice=st.booleans())
    def admin_resolve(self, k, choice, twice):
        disputes = self.run(self._open_disputes())
        if not disputes:
            return
        dref, tref = self._pick(k, disputes)
        key = uuid.uuid4().hex
        req = ResolveRequest(resolution=Resolution(choice))
        approve = choice != "reject"
        if choice == "accept_correction" and tref not in self.corrected:
            with pytest.raises(CorpusError) as ei:
                self.run(self.env.admin.resolve(self.admin, dref, key, req))
            assert ei.value.code.value == "INVALID_PAYLOAD"
            self.note(f"resolve {dref} accept_correction -> INVALID_PAYLOAD (no correction)")
            return
        res, rep = self.run(self.env.admin.resolve(self.admin, dref, key, req))
        self.env.acks.resolve(self.admin, dref, key, res, rep)
        self.corrected.discard(tref)
        t = self.tasks[tref]
        assert t.state == "disputed", t
        t.state = "approved" if approve else "rejected"
        assert res.task_state.value == t.state
        self.note(f"resolve {dref} {req.resolution.value}")
        if twice:   # replay same key → same body; new key → INVALID_STATE
            res2, rep2 = self.run(self.env.admin.resolve(self.admin, dref, key, req))
            assert rep2 and res2 == res
            with pytest.raises(CorpusError) as ei:
                self.run(self.env.admin.resolve(self.admin, dref, uuid.uuid4().hex, req))
            assert ei.value.code.value == "INVALID_STATE"

    @rule(k=K, twice=st.booleans())
    def card_resolve(self, k, twice):
        """Resolve one DECISION CARD (decisions.md #57): every dispute behind it moves together, as
        the choice table says (a pair's A/B sides included); a second resolve is INVALID_STATE and the
        same key replays."""
        from corpus.contracts.interfaces import DecisionResolveRequest
        from corpus.core.review.decisions import resolution_for
        out = self.run(self.env.decisions.list_cards(self.admin, project_id=self.project.project_id, limit=50))
        if not out.cards:
            return
        card = out.cards[k % len(out.cards)]
        ch = card.choices[(k // 7) % len(card.choices)]
        req = DecisionResolveRequest(choice=ch.id, note="n", mode="rapid")
        key = uuid.uuid4().hex
        res, rep = self.run(self.env.decisions.resolve(self.admin, card.card_ref, key, req))
        # a half-resolved pair (one dispute taken by admin_resolve) resolves only what is still open
        open_refs = {lb.dispute_ref for lb in card.labels if lb.dispute_ref
                     and self.tasks[lb.task_ref].state == "disputed"}
        assert not rep and {r.dispute_ref for r in res.results} == open_refs, (open_refs, res.results)
        side = {lb.dispute_ref: lb.slot for lb in card.labels if lb.dispute_ref}
        for r in res.results:
            exp, _ = resolution_for(card.card_type, ch.id, side.get(r.dispute_ref))
            expected = "rejected" if exp == Resolution.REJECT else "approved"
            assert r.task_state.value == expected, (card.card_type, ch.id, r)
            tref = r.task_ref
            assert self.tasks[tref].state == "disputed", self.tasks[tref]
            self.tasks[tref].state = expected
            self.corrected.discard(tref)
            self.env.acks.resolve(self.admin, r.dispute_ref, key + r.dispute_ref[-8:], r, False)
        self.note(f"card {card.card_type.value} {ch.id.value} {card.card_ref}")
        if twice:
            res2, rep2 = self.run(self.env.decisions.resolve(self.admin, card.card_ref, key, req))
            assert rep2 and res2 == res
            with pytest.raises(CorpusError) as ei:
                self.run(self.env.decisions.resolve(self.admin, card.card_ref, uuid.uuid4().hex, req))
            assert ei.value.code.value == "INVALID_STATE"

    # ------------------------------------------------------------------ read-only: progress, export, dry run
    def _work(self, state=None):
        return [t for t in self.tasks.values() if t.kind in ("label", "double_label") and (state is None or t.state == state)]

    @rule()
    def progress_matches_model(self):
        """The progress counts (read bucket by bucket) equal the model's tasks per state, mid-move included."""
        from corpus.contracts.interfaces import TASK_STATES
        from corpus.core.progress import PgProgressService
        self.sync_new_tasks()
        svc = PgProgressService(self.env.pools, self.env.router, self.env.cfg)
        rep = self.run(svc.progress(project_id=self.project.project_id, days=3))
        pp = rep.vendors[0].projects[0]
        want = {st_: len(self._work(st_)) for st_ in TASK_STATES}
        assert pp.tasks == want, (pp.tasks, want)
        dec = want["approved"] + want["rejected"]
        assert pp.approval_rate == (round(want["approved"] / dec, 4) if dec else None)
        self.note("progress ok")

    async def _export_lines(self):
        from corpus.contracts.interfaces import ExportRequest
        from corpus.core.export import MemorySink, PgExportService
        sinks = []
        svc = PgExportService(self.env.pools, self.env.router, self.env.cfg, page_size=2,
                              sink_factory=lambda *_: (sinks.append(MemorySink()) or sinks[-1]))
        job, _ = await svc.create(self.admin, uuid.uuid4().hex, ExportRequest(project_id=self.project.project_id))
        await svc.wait(job.job_id)
        done = await svc.get(job.job_id)
        assert done.status == "done", done.error
        return bytes(sinks[0].data).decode().splitlines()

    @rule()
    def export_matches_model(self):
        """Approved work only; every approved work task is there unless its original label is excluded
        (a failed recheck) and no correction was applied; no worker id; each task once."""
        import json as _j
        self.sync_new_tasks()
        lines = self.run(self._export_lines())
        got = [_j.loads(x) for x in lines]
        from corpus.common.ids import task_ref
        approved = {t.ref for t in self._work("approved")}
        ids = []
        async def refs():
            out = {}
            for sid in self.env.pools.shard_ids():
                for r in await (await self.env.pools.shard(sid)).fetch(
                        "SELECT task_id, bucket FROM tasks WHERE project_id=$1", self.project.project_id):
                    out[str(r["task_id"])] = task_ref(r["bucket"], r["task_id"])
            return out
        by_id = self.run(refs())
        for g in got:
            assert g["export_version"] == 1 and g["task_id"] in by_id
            ids.append(by_id[g["task_id"]])
        assert len(ids) == len(set(ids)), "a task exported twice"
        assert set(ids) <= approved, f"exported tasks that are not approved work: {set(ids) - approved}"
        missing = approved - set(ids)
        if missing:
            async def excluded():
                n = 0
                for sid in self.env.pools.shard_ids():
                    n += await (await self.env.pools.shard(sid)).fetchval(
                        "SELECT count(*) FROM export_exclusions x JOIN label_versions lv ON lv.label_id = x.label_id "
                        "WHERE lv.project_id=$1", self.project.project_id)
                return n
            assert self.run(excluded()) >= len(missing), f"approved tasks missing from the export: {missing}"
        raw = "\n".join(lines)
        for w_ in self.labelers + self.reviewers + [self.admin]:
            assert str(w_) not in raw and w_.hex not in raw, "a worker id is in the export"
        self.note(f"export {len(lines)} lines")

    @rule(kind=st.sampled_from(["review_reject", "major_fix", "gold_fail", "disagreement"]))
    def bulk_dry_run_matches_queue(self, kind):
        """A dry run counts what the queue counts, previews at most 6 cards and changes nothing."""
        from corpus.contracts.interfaces import BulkFilter, BulkRequest, CardType, DecisionChoice
        ct = CardType(kind)
        choice = {"review_reject": DecisionChoice.UPHOLD, "major_fix": DecisionChoice.USE_CORRECTION,
                  "gold_fail": DecisionChoice.PASS_THEM, "disagreement": DecisionChoice.BOTH_FINE}[kind]
        pid = self.project.project_id

        async def counts():
            n = 0
            for sid in self.env.pools.shard_ids():
                n += await (await self.env.pools.shard(sid)).fetchval(
                    "SELECT count(*) FROM disputes WHERE bulk_id IS NOT NULL")
            return n
        before = self.run(counts())
        out = self.run(self.env.decisions.bulk(self.admin, None, BulkRequest(
            filter=BulkFilter(kind=ct, project_id=pid), choice=choice, dry_run=True)))
        q = self.run(self.env.decisions.list_cards(self.admin, project_id=pid, kind=ct, limit=1)).queue_size
        assert out.dry_run and out.count == q and len(out.preview) == min(q, 6), (out.count, q, len(out.preview))
        assert self.run(counts()) == before
        self.note(f"dry_run {kind} {q}")

    async def _open_disputes(self):
        from corpus.common.ids import dispute_ref, task_ref
        out = []
        for sid in self.env.pools.shard_ids():
            for r in await (await self.env.pools.shard(sid)).fetch(
                    "SELECT d.dispute_id, d.bucket, d.task_id FROM disputes d JOIN tasks t ON "
                    "t.task_id=d.task_id WHERE t.project_id=$1 AND d.state='open' AND EXISTS (SELECT 1 "
                    "FROM owned_buckets ob WHERE ob.bucket=d.bucket AND ob.state='active') "
                    "ORDER BY d.created_at", self.project.project_id):
                out.append((dispute_ref(r["bucket"], r["dispute_id"]), task_ref(r["bucket"], r["task_id"])))
        return out

    # ------------------------------------------------------------------ ladder / moves
    @rule(dup=st.sampled_from([0.0, 0.5]), shuffle=st.booleans(), seed=st.integers(0, 100))
    def deliver_events(self, dup, shuffle, seed):
        n = self.run(self.w.pump(dup=dup, shuffle=shuffle, rng=random.Random(seed)))
        self.note(f"pump dup={dup} shuffle={shuffle} -> {n}")
        self.sync_new_tasks()

    @rule(bi=st.integers(0, 2), dest=st.sampled_from(["shard-0", "shard-1", "shard-2", "shard-3"]))
    def move_bucket(self, bi, dest):
        target = dest
        from corpus.rebalancer import PgRebalancer
        b = self.buckets[bi % len(self.buckets)]

        async def hook(point, bucket):
            if point == "switched:target_active":
                await relay_all(self.env, self.w.pump.pub)

        async def go():
            rb = PgRebalancer(self.env.pools, None, self.env.redis, self.env.cfg, hook=hook)
            return await rb.move_bucket_outcome(b, target, drain_wait_s=10)
        out = self.run(go())
        self.moved = self.moved or out.status == "cleaned"
        self.note(f"move bucket {b} -> {target}: {out.status}")
        assert out.status in ("cleaned", "noop"), out

    # ------------------------------------------------------------------ invariants
    @invariant()
    def model_matches_db(self):
        if not hasattr(self, "project"):
            return
        db = self.run(self._db_states())
        for ref, t in self.tasks.items():
            assert ref in db, f"task {ref} vanished (bucket moves must keep it routable)"
            state, ver, by = db[ref]
            assert state == t.state, f"{ref}: db {state} model {t.state}"
            assert ver == t.token, f"{ref}: db token {ver} model {t.token}"
            if state == "leased":
                assert by == t.holder

    async def _drain_to_quiescence(self) -> None:
        """Quiescence for the checker (invariants.md): no live leases, every review / recheck
        decided by fresh reviewers, every dispute resolved, outbox relayed, ladder caught up and
        no recheck saga still running — so I5/I8 are judged on a finished system."""
        env = self.env
        fresh = await new_workers(env.pools, 2, WorkerStatus.REVIEWER)
        pid = self.project.project_id
        for _ in range(40):
            await expire_leases(env.pools)
            await sweep_all(env)
            for r in fresh:
                while True:
                    lease = await env.engine.claim(r, ClaimRequest(project_id=pid, role=Role.REVIEWER))
                    if lease is None:
                        break
                    env.acks.claim(r, lease)
                    key = uuid.uuid4().hex
                    res, rep = await env.reviews.decide(r, lease.task_ref, key, ReviewRequest(
                        lease_token=lease.lease_token, decision=Decision.APPROVE))
                    env.acks.review(r, lease.task_ref, key, res, rep)
            for dref, _ in await self._open_disputes():
                key = uuid.uuid4().hex
                res, rep = await env.admin.resolve(self.admin, dref, key,
                                                   ResolveRequest(resolution=Decision.APPROVE))
                env.acks.resolve(self.admin, dref, key, res, rep)
            moved = await self.w.pump()
            active = await env.pools.identity.fetchval(
                "SELECT count(*) FROM sagas WHERE state IN ('running','waiting_results') "
                "AND worker_id = ANY($1::uuid[])", self.labelers + self.reviewers)
            if not moved and not active and not await self._open_disputes():
                return
        raise AssertionError("could not reach quiescence in 40 drain rounds")

    def teardown(self):
        if not hasattr(self, "project"):
            return
        env = self.env
        self.run(self._drain_to_quiescence())
        write_metrics(env.run_dir, self.w.pump.pub.events)
        rep = self.run(check(env.identity_dsn, env.run_dir))
        assert rep.ok, rep.summary(40) + "\nTRACE:\n" + "\n".join(self.w.trace[-80:])
        assert not rep.extra, rep.summary(40)
        from tests.invariants.check import check_export
        lines = self.run(self._export_lines())
        erep = self.run(check_export(env.identity_dsn, lines, self.project.project_id))
        assert erep.ok, erep.summary(40) + "\nTRACE:\n" + "\n".join(self.w.trace[-80:])
        ops = __import__("collections").Counter(x.split()[0] for x in self.w.trace)
        if os.environ.get("CORPUS_PROP_TRACE"):
            print("\n".join(self.w.trace))
        self.w.stats.update(ops)
        self.w.trace.clear()


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    w = World(tmp_path_factory.mktemp("prop_run"))
    yield w
    w.close()


def test_corpus_state_machine(world):
    CorpusMachine.W = world
    run_state_machine_as_test(CorpusMachine, settings=settings(
        max_examples=MAX_EXAMPLES, stateful_step_count=STEPS, deadline=None,
        suppress_health_check=list(HealthCheck), derandomize=False, print_blob=True,
        # CORPUS_PROP_NOSHRINK=1 reports the first failure as generated (shrinking replays a
        # nondeterministic system and can end in Flaky, hiding the original error)
        phases=([Phase.explicit, Phase.reuse, Phase.generate]
                if os.environ.get("CORPUS_PROP_NOSHRINK") else list(Phase))))
    print("\nstateful op counts:", dict(world.stats))
    if MAX_EXAMPLES >= 25 and STEPS >= 40:
        # coverage floors: a collapse of the interesting paths must fail, not pass vacuously
        floors = {"submit": 30, "review": 10, "fix": 1, "resolve": 5, "move": 5, "pump": 10,
                  "recheck_seen": 1, "skip": 1, "late_ok": 1}
        low = {k: world.stats.get(k, 0) for k, v in floors.items() if world.stats.get(k, 0) < v}
        assert not low, f"stateful coverage below floor: {low} (all: {dict(world.stats)})"
