"""Locust scenarios for the Corpus API (docs/contracts/openapi.yaml, behavior.md).

Users: Labeler (claim -> think -> submit, with replay / late / double-submit / release variants),
Reviewer (claim role=reviewer -> decide), Admin (list disputes -> resolve).

Everything is configured through env vars (run_experiment.py sets them):
  CORPUS_STRESS_BASE        API base URL                          (default http://127.0.0.1:16800)
  CORPUS_STRESS_PROJECT     project uuid to claim from
  CORPUS_RUN_DIR            run dir: acks.jsonl + request_bins/ are written here
  CORPUS_STRESS_POOL_LABELERS / _REVIEWERS / _ADMINS   pre-created worker pool sizes (200/50/2)
  CORPUS_STRESS_W_LABELER / _W_REVIEWER / _W_ADMIN     user-class weights (90/9/1)
  CORPUS_STRESS_THINK_MS    max think time between claim and submit (default 100)
  CORPUS_STRESS_P_REPLAY / _P_LATE / _P_DOUBLE / _P_RELEASE   behaviour probabilities
                            (defaults 0.05 / 0.01 / 0.02 / 0.02)
  CORPUS_STRESS_DISAGREE    P(second blind label deliberately differs)  (default 0.0)
  CORPUS_STRESS_REJECT      P(reviewer rejects)                         (default 0: rejects feed the ladder)
  CORPUS_STRESS_ADMIN_REJECT P(admin rejects a dispute)                 (default 0)
  CORPUS_STRESS_LATE_CAP_S  do not sleep longer than this for a late submit (default 20)
  CORPUS_STRESS_MAX_RETRIES retries (SAME idempotency key) on 503/timeout (default 8)
  CORPUS_STRESS_PLAN        JSON load plan (see PlanShape); absent => use -u/-r
  CORPUS_STRESS_PROCS       number of locust worker processes (worker-id striping by runner.worker_index)

Request classification (stats are per second, see recorder.py):
  ok   expected success                         neg  deliberate/expected non-2xx (409 late submit...)
  err  anything unexpected (this is what "any error appears" in experiment A means)
"""
from __future__ import annotations

import json
import os
import random
import time
import uuid
from datetime import datetime

import gevent
from locust import HttpUser, LoadTestShape, between, events, task

from stress import common as C

THINK_MS = C.env_f("CORPUS_STRESS_THINK_MS", 100)
P_REPLAY = C.env_f("CORPUS_STRESS_P_REPLAY", 0.05)
P_LATE = C.env_f("CORPUS_STRESS_P_LATE", 0.01)
P_DOUBLE = C.env_f("CORPUS_STRESS_P_DOUBLE", 0.02)
P_RELEASE = C.env_f("CORPUS_STRESS_P_RELEASE", 0.02)
P_DISAGREE = C.env_f("CORPUS_STRESS_DISAGREE", 0.0)
P_REJECT = C.env_f("CORPUS_STRESS_REJECT", 0.0)
P_ADMIN_REJECT = C.env_f("CORPUS_STRESS_ADMIN_REJECT", 0.0)
LATE_CAP_S = C.env_f("CORPUS_STRESS_LATE_CAP_S", 20)
MAX_RETRIES = C.env_i("CORPUS_STRESS_MAX_RETRIES", 8)
REQ_TIMEOUT = C.env_f("CORPUS_STRESS_REQ_TIMEOUT", 30)
POOL = {"labeler": C.env_i("CORPUS_STRESS_POOL_LABELERS", 200),
        "reviewer": C.env_i("CORPUS_STRESS_POOL_REVIEWERS", 50),
        "admin": C.env_i("CORPUS_STRESS_POOL_ADMINS", 2)}
NPROCS = max(1, C.env_i("CORPUS_STRESS_PROCS", 1))

_acks: C.AckLog | None = None
_blocked: C.AckLog | None = None


def blocked_log() -> C.AckLog:
    global _blocked
    if _blocked is None:
        _blocked = C.AckLog(C.run_dir() / "blocked_workers.jsonl")
    return _blocked


def acks() -> C.AckLog:
    global _acks
    if _acks is None:
        _acks = C.AckLog()
    return _acks


# ---------------------------------------------------------------------------- per-second bins
class Binner:
    """Aggregates every request per epoch second (counts by class/code + latency histogram) and
    appends finished seconds to request_bins/bins-<pid>.jsonl. recorder.py merges the files."""

    def __init__(self, environment):
        self.env = environment
        d = C.run_dir() / "request_bins"
        d.mkdir(parents=True, exist_ok=True)
        self.path = d / f"bins-{os.getpid()}.jsonl"
        self.bins: dict[int, dict] = {}
        self.stop = False
        from locust.runners import MasterRunner
        self.is_master = isinstance(environment.runner, MasterRunner)
        self.users_by_sec: dict[int, int] = {}

    def add(self, cls: str, code: str, ms: float | None):
        sec = int(time.time())
        b = self.bins.setdefault(sec, {"n": 0, "ok": 0, "neg": 0, "err": 0, "empty": 0, "codes": {}, "hist": {}})
        b["n"] += 1
        if code == "204":
            b["empty"] += 1
        b[cls] += 1
        if cls == "err":
            b["codes"][code] = b["codes"].get(code, 0) + 1
        if ms is not None and code != "conn":
            k = str(C.hist_bucket(ms))
            b["hist"][k] = b["hist"].get(k, 0) + 1

    def flush(self, everything=False):
        if self.is_master:  # the master only aggregates stats; its user_count would double count
            return
        now = int(time.time())
        users = getattr(self.env.runner, "user_count", 0) if self.env.runner else 0
        done = [s for s in self.bins if everything or s < now]
        if not done and not everything:
            return
        lines = []
        for s in sorted(done):
            row = dict(self.bins.pop(s), sec=s, pid=os.getpid(), users=users)
            lines.append(json.dumps(row, separators=(",", ":")))
        if not done and everything:  # still record the user count
            lines.append(json.dumps({"sec": now, "pid": os.getpid(), "users": users, "n": 0, "ok": 0,
                                     "neg": 0, "err": 0, "empty": 0, "codes": {}, "hist": {}}))
        with open(self.path, "a") as fh:
            fh.write("\n".join(lines) + "\n")

    def loop(self):
        while not self.stop:
            gevent.sleep(0.5)
            try:
                self.flush()
            except Exception as e:  # never let metrics kill the load
                print("binner flush failed:", e)


_binner: Binner | None = None


@events.init.add_listener
def _on_init(environment, **_kw):
    global _binner
    _binner = Binner(environment)
    gevent.spawn(_binner.loop)


@events.quitting.add_listener
def _on_quit(environment, **_kw):
    if _binner:
        _binner.stop = True
        _binner.flush(everything=True)


@events.request.add_listener
def _on_request(request_type=None, name=None, response_time=None, response=None, context=None,
                exception=None, **_kw):
    if _binner is None or _binner.is_master:
        return
    ctx = context if isinstance(context, dict) else {}
    cls = ctx.get("cls") or ("err" if exception else "ok")
    code = ctx.get("code") or ("conn" if exception else str(getattr(response, "status_code", "")))
    _binner.add(cls, code, response_time)


# ---------------------------------------------------------------------------- load shape
STAGE_LOG = C.run_dir() / "shape_log.csv"


class _Plan:
    """JSON plan: {"stages":[{"name","duration_s","users","spawn_rate","adaptive":bool}],
                   "stop_p99_ms":300, "stop_on_error":true, "adaptive_window_s":8}"""

    def __init__(self, raw: str):
        self.p = json.loads(raw)
        self.stages = self.p["stages"]
        self.idx = -1
        self.stage_started = 0.0
        self.fail_base = 0
        self.stopped_reason = None

    def log(self, row: str):
        new = not STAGE_LOG.exists()
        with open(STAGE_LOG, "a") as fh:
            if new:
                fh.write("ts,stage,users_target,note\n")
            fh.write(row + "\n")


if os.environ.get("CORPUS_STRESS_PLAN"):

    class PlanShape(LoadTestShape):
        def __init__(self):
            super().__init__()
            self.plan = _Plan(os.environ["CORPUS_STRESS_PLAN"])

        def tick(self):
            pl = self.plan
            t = self.get_run_time()
            acc = 0.0
            for i, st in enumerate(pl.stages):
                if t < acc + st["duration_s"]:
                    break
                acc += st["duration_s"]
            else:
                pl.log(f"{time.time():.3f},END,0,plan complete")
                return None
            if i != pl.idx:
                pl.idx, pl.stage_started = i, t
                pl.fail_base = self.runner.stats.total.num_failures if self.runner else 0
                pl.log(f"{time.time():.3f},{st['name']},{st['users']},")
            if st.get("adaptive") and self.runner:
                in_stage = t - pl.stage_started
                if in_stage >= min(pl.p.get("adaptive_window_s", 8), st["duration_s"] * 0.8):
                    tot = self.runner.stats.total
                    p99 = tot.get_current_response_time_percentile(0.99) or 0
                    new_fail = tot.num_failures - pl.fail_base
                    why = None
                    if pl.p.get("stop_p99_ms") and p99 > pl.p["stop_p99_ms"]:
                        why = f"p99 {p99:.0f}ms > {pl.p['stop_p99_ms']}ms"
                    elif pl.p.get("stop_on_error", True) and new_fail > 0:
                        why = f"{new_fail} unexpected errors in stage"
                    if why:
                        pl.log(f"{time.time():.3f},STOP,{st['users']},{why} at stage {st['name']}")
                        return None
            return st["users"], st["spawn_rate"]


# ---------------------------------------------------------------------------- users
class _Res:
    __slots__ = ("status", "body", "replay", "hash", "cls")

    def __init__(self, status, body, replay, cls):
        self.status, self.body, self.replay, self.cls = status, body, replay, cls
        self.hash = C.canonical_hash(body) if body is not None else None


class _Base(HttpUser):
    abstract = True
    wait_time = between(0, 0)
    kind = "labeler"
    _counter = 0

    def on_start(self):
        self.blocked = False
        self.assign_worker()
        self.project = C.project_id()

    def assign_worker(self):
        cls = type(self)
        wi = getattr(self.environment.runner, "worker_index", 0) or 0   # set on locust worker processes
        idx = (cls._counter * NPROCS + max(0, wi)) % POOL[self.kind]
        cls._counter += 1
        self.worker_idx = idx
        self.worker_id = C.worker_uuid(self.kind, idx)
        self.headers = {"X-Worker-Id": self.worker_id}
        if self.kind == "admin":
            self.headers["X-Admin"] = "1"

    def rotate_if_blocked(self):
        """The ladder cut this worker off / failed its trial (403 WORKER_NOT_ALLOWED): that is the system
        working, not an error. Log it and continue as a fresh worker of the pool."""
        if self.blocked:
            blocked_log().write(worker_id=self.worker_id, kind=self.kind, pid=os.getpid())
            self.blocked = False
            self.assign_worker()

    # -------------------------------------------------------------- plumbing
    def call(self, method, path, name, ok=(200,), neg=(), json_body=None, idem=None, params=None,
             bad_code=None) -> _Res:
        h = dict(self.headers)
        if idem:
            h["Idempotency-Key"] = idem
        with self.client.request(method, path, name=name, json=json_body, headers=h, params=params,
                                 catch_response=True, timeout=REQ_TIMEOUT) as r:
            status = r.status_code or 0
            body = None
            if status:
                try:
                    body = r.json()
                except Exception:
                    body = None
            replay = False
            try:
                replay = r.headers.get("Idempotent-Replay", "").lower() == "true"
            except Exception:
                pass
            if status in ok:
                cls = "ok"
            elif status in neg:
                cls = "neg"
            else:
                cls = "err"
            code = str(status or "conn")
            if (status == 403 and self.kind != "admin" and isinstance(body, dict)
                    and (body.get("error") or {}).get("code") == "WORKER_NOT_ALLOWED"):
                cls, code, self.blocked = "neg", "403_blocked", True
            if cls == "err" and status and 200 <= status < 300 and bad_code:
                code = bad_code
            r.request_meta["context"] = {"cls": cls, "code": code}
            if cls == "err":
                r.failure(f"{name}: {code}")
            else:
                r.success()
        return _Res(status, body, replay, cls)

    def violation(self, name: str, msg: str):
        """Report a semantic violation (e.g. late submit accepted) as an unexpected error."""
        print(f"VIOLATION {name}: {msg}", flush=True)
        self.environment.events.request.fire(
            request_type="CHECK", name=name, response_time=0, response_length=0,
            exception=Exception(msg), context={"cls": "err", "code": name}, response=None)

    def think(self):
        if THINK_MS > 0:
            gevent.sleep(random.random() * THINK_MS / 1000.0)

    def ack(self, kind, res: _Res, lease, idem, **extra):
        b = res.body if isinstance(res.body, dict) else {}
        acks().write(
            kind=kind, task_ref=b.get("task_ref") or (lease or {}).get("task_ref"),
            task_kind=(lease or {}).get("kind"), worker_id=self.worker_id, idem_key=idem,
            lease_token=(lease or {}).get("lease_token"), http_status=res.status,
            label_id=b.get("label_id"), review_id=b.get("review_id"),
            dispute_ref=b.get("dispute_ref"),
            next_state=b.get("next_state") or b.get("reviewed_task_state") or b.get("task_state"),
            response_hash=res.hash, replay_header=res.replay, pid=os.getpid(), **extra)

    def mutate(self, kind, method_path, name, lease, body, idem, ok=(200,), neg=(409,),
               retry=True, deliberate=None, group=None, bad_code=None, replay=False) -> _Res:
        """POST with retries (SAME key) on 503/timeouts; acks any 2xx AFTER receiving it."""
        attempt = 0
        while True:
            attempt += 1
            res = self.call("POST", method_path, name, ok=ok, neg=neg, json_body=body, idem=idem,
                            bad_code=bad_code)
            if 200 <= res.status < 300:
                self.ack(kind, res, lease, idem, is_retry=replay or attempt > 1, attempt=attempt,
                         deliberate=deliberate, group=group)
                return res
            if os.environ.get("CORPUS_STRESS_DEBUG"):
                print(f"DBG {name} attempt={attempt} status={res.status} retry={retry}", flush=True)
            if retry and (res.status in (0, 503)) and attempt <= MAX_RETRIES:
                gevent.sleep(min(1.0, 0.05 * 2 ** (attempt - 1)) * (0.5 + random.random()))
                continue
            return res

    def claim(self, role: str):
        res = self.call("POST", "/v1/tasks/claim", "claim", ok=(200, 204), neg=(429,),
                        json_body={"project_id": self.project, "role": role})
        if res.status == 200 and isinstance(res.body, dict):
            return res.body
        return None

    @staticmethod
    def seconds_until(iso: str) -> float | None:
        try:
            return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() - time.time()
        except Exception:
            return None

    def payload_for(self, lease) -> dict:
        disagree = lease.get("kind") == "double_label" and random.random() < P_DISAGREE
        return C.make_payload(lease["schema_id"], lease["asset"]["asset_id"], disagree)


class Labeler(_Base):
    kind = "labeler"
    weight = C.env_i("CORPUS_STRESS_W_LABELER", 90)

    @task
    def work(self):
        self.rotate_if_blocked()
        lease = self.claim("labeler")
        if lease is None:
            gevent.sleep(0.2 + random.random() * 0.6)
            return
        self.think()
        ref, tok = lease["task_ref"], lease["lease_token"]
        body = {"lease_token": tok, "schema_id": lease["schema_id"],
                "schema_version": lease["schema_version"], "payload": self.payload_for(lease)}
        r = random.random()
        left = self.seconds_until(lease["expires_at"])
        can_late = left is not None and left < LATE_CAP_S   # unparseable expiry / long lease: no late path
        if r < P_RELEASE:
            self.mutate("release", f"/v1/tasks/{ref}/release", "release", lease, {"lease_token": tok},
                        uuid.uuid4().hex, ok=(200,), neg=(409,))
        elif r < P_RELEASE + P_LATE and can_late:
            self.late_submit(lease, body)
        elif P_RELEASE + P_LATE <= r < P_RELEASE + P_LATE + P_DOUBLE:
            self.double_submit(lease, body)
        else:
            self.normal_submit(lease, body)

    def normal_submit(self, lease, body):
        ref = lease["task_ref"]
        key = uuid.uuid4().hex
        res = self.mutate("submit", f"/v1/tasks/{ref}/submit", "submit", lease, body, key, ok=(200,), neg=())
        if res.status == 200 and random.random() < P_REPLAY:  # client retry of an applied write
            rep = self.mutate("submit", f"/v1/tasks/{ref}/submit", "submit_replay", lease, body, key,
                              ok=(200,), neg=(), retry=True, replay=True)
            if rep.status == 200 and (not rep.replay or rep.hash != res.hash):
                self.violation("replay_mismatch",
                               f"{ref} replay header={rep.replay} same_body={rep.hash == res.hash}")

    def late_submit(self, lease, body):
        gevent.sleep(max(0.0, self.seconds_until(lease["expires_at"]) or 0.0) + 0.4)
        ref = lease["task_ref"]
        res = self.mutate("submit", f"/v1/tasks/{ref}/submit", "submit_late", lease, body, uuid.uuid4().hex,
                          ok=(), neg=(409,), retry=False, deliberate="late", bad_code="late_accepted")
        if 200 <= res.status < 300:
            self.violation("late_accepted", f"submit after lease expiry accepted for {ref}")

    def double_submit(self, lease, body):
        ref = lease["task_ref"]
        same_key = random.random() < 0.5
        k1 = uuid.uuid4().hex
        k2 = k1 if same_key else uuid.uuid4().hex
        grp = uuid.uuid4().hex[:12]
        out: list[_Res] = []

        def go(k, nm):
            out.append(self.mutate("submit", f"/v1/tasks/{ref}/submit", nm, lease, body, k, ok=(200,),
                                   neg=(409,), retry=True, deliberate="double", group=grp))

        g = [gevent.spawn(go, k1, "submit_double_a"), gevent.spawn(go, k2, "submit_double_b")]
        gevent.joinall(g)
        wins = [x for x in out if x.status == 200]
        if same_key:
            if len(wins) == 2 and wins[0].hash != wins[1].hash:
                self.violation("double_same_key_bodies_differ", ref)
        elif len(wins) > 1:
            self.violation("double_submit_both_accepted", f"{ref} accepted {len(wins)} different-key submits")


class Reviewer(_Base):
    kind = "reviewer"
    weight = C.env_i("CORPUS_STRESS_W_REVIEWER", 9)

    @task
    def work(self):
        self.rotate_if_blocked()
        lease = self.claim("reviewer")
        if lease is None:
            gevent.sleep(0.3 + random.random() * 0.7)
            return
        self.think()
        ref, tok = lease["task_ref"], lease["lease_token"]
        if lease.get("kind") in ("review", "recheck"):
            body = {"lease_token": tok,
                    "decision": "reject" if random.random() < P_REJECT else "approve", "reason": "stress"}
            key = uuid.uuid4().hex
            res = self.mutate("review", f"/v1/reviews/{ref}/decide", "decide", lease, body, key, ok=(200,),
                              neg=(409,))
            if res.status == 200 and random.random() < P_REPLAY:
                rep = self.mutate("review", f"/v1/reviews/{ref}/decide", "decide_replay", lease, body, key,
                                  ok=(200,), neg=(), replay=True)
                if rep.status == 200 and (not rep.replay or rep.hash != res.hash):
                    self.violation("replay_mismatch", f"{ref} decide replay")
        else:  # a reviewer may also be handed labelling work
            body = {"lease_token": tok, "schema_id": lease["schema_id"],
                    "schema_version": lease["schema_version"], "payload": self.payload_for(lease)}
            self.mutate("submit", f"/v1/tasks/{ref}/submit", "submit", lease, body, uuid.uuid4().hex,
                        ok=(200,), neg=())


class Admin(_Base):
    kind = "admin"
    weight = C.env_i("CORPUS_STRESS_W_ADMIN", 1)

    @task
    def work(self):
        res = self.call("GET", "/v1/admin/disputes", "disputes_list", ok=(200,), params={"limit": 50})
        items = [d for d in (res.body or []) if isinstance(d, dict) and d.get("state", "open") == "open"] \
            if res.status == 200 and isinstance(res.body, list) else []
        if items:
            d = random.choice(items)  # several admins may pick the same one: the loser gets 409
            body = {"resolution": "reject" if random.random() < P_ADMIN_REJECT else "approve", "note": "stress"}
            self.mutate("resolve", f"/v1/admin/disputes/{d['dispute_ref']}/resolve", "dispute_resolve",
                        {"task_ref": d.get("task_ref")}, body, uuid.uuid4().hex, ok=(200,), neg=(409,))
        gevent.sleep(1.0 + random.random() * 2.0)
