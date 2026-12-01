"""Orchestrates one stress experiment end to end, under the disk guard.

    python -m stress.run_experiment A --base-url http://127.0.0.1:16800 [options]

Outer call: creates stress/results/<exp>/<UTC timestamp>/ and re-invokes itself with --inner under
`python -m stress.diskguard run --phase exp-<X> --`. Inner: prepares workers, starts the recorder,
runs locust headless (nice -n 5) with the experiment's load shape, stops everything, merges
timeseries.csv, writes run_meta.json / summary.json. A SIGTERM from the guard (shared process
group) makes the inner shut down cleanly and still produce its files.

Experiments: A step ramp until p99 > 300 ms or any error | B ramp 10x in steps then drop |
C = A on the 1 PB-sized seed (seeder hook) | D not here (tests/race) | E constant load + chaos hook |
F constant load, double-label rate | G ingest hook (corpus.ingest synth).
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shlex
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from stress import common as C
from stress import diskguard as DG

PY = sys.executable


# ----------------------------------------------------------------------------- plans
def stage(name, dur, users, rate=None, adaptive=False):
    return {"name": name, "duration_s": dur, "users": users, "spawn_rate": rate or max(1, users),
            "adaptive": adaptive}


def plan_step(a) -> dict:
    """A: +step_users every step_s, up to max_steps, adaptive stop on p99/errors."""
    st = [stage(f"step{i + 1}:{a.start_users + i * a.step_users}u", a.step_s, a.start_users + i * a.step_users,
                a.step_users * 2 or None, adaptive=True) for i in range(a.max_steps)]
    return {"stages": st, "stop_p99_ms": a.stop_p99_ms, "stop_on_error": not a.no_stop_on_error,
            "adaptive_window_s": min(10, a.step_s * 0.7)}


def plan_ramp_drop(a) -> dict:
    """B: base users, ramp x10 in n steps (geometric), hold at peak, drop to base and hold."""
    base, peak, n = a.start_users, a.start_users * 10, a.ramp_steps
    st = [stage("base", a.hold_s, base)]
    for i in range(1, n + 1):
        u = round(base * (10 ** (i / n)))
        st.append(stage(f"ramp{i}:{u}u", a.step_s, u, max(2, (u - base) // 3)))
    st.append(stage("peak", a.peak_hold_s, peak))
    st.append(stage("drop", a.cool_s, base, max(5, peak)))
    return {"stages": st}


def plan_constant(a) -> dict:
    return {"stages": [stage(f"const:{a.users}u", a.duration, a.users, max(2, a.users // 4))]}


PLANS = {"A": plan_step, "C": plan_step, "B": plan_ramp_drop, "E": plan_constant, "F": plan_constant}


# ----------------------------------------------------------------------------- helpers
def git_sha() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=C.REPO_ROOT, capture_output=True, text=True,
                              timeout=10).stdout.strip()
    except Exception:
        return ""


def host_specs() -> dict:
    d = {"platform": platform.platform(), "machine": platform.machine(), "python": platform.python_version()}
    try:
        import psutil
        d.update(cpu_count=psutil.cpu_count(), mem_total_bytes=psutil.virtual_memory().total,
                 loadavg_start=os.getloadavg())
    except Exception:
        pass
    try:
        import locust
        d["locust"] = locust.__version__
    except Exception:
        pass
    return d


def size_pools(a) -> None:
    """Never oversubscribe the worker pools: two users sharing a worker id would trip MAX_ACTIVE_LEASES."""
    if a.exp not in PLANS:
        return
    import math
    peak = max(s["users"] for s in PLANS[a.exp](a)["stages"])
    w = [int(x) for x in (a.weights or "90,9,1").split(",")]
    for attr, share in (("pool_labelers", w[0]), ("pool_reviewers", w[1]), ("pool_admins", w[2])):
        need = math.ceil(peak * share / sum(w)) + 2
        if getattr(a, attr) < need:
            print(f"pool {attr}: {getattr(a, attr)} -> {need} (peak {peak} users)", flush=True)
            setattr(a, attr, need)


def child_env(a, run_dir: Path) -> dict:
    e = dict(os.environ)
    e["PYTHONPATH"] = str(C.REPO_ROOT) + os.pathsep + e.get("PYTHONPATH", "")
    e.update(CORPUS_RUN_DIR=str(run_dir), CORPUS_STRESS_BASE=a.base_url, CORPUS_STRESS_PROJECT=a.project,
             CORPUS_STRESS_POOL_LABELERS=str(a.pool_labelers), CORPUS_STRESS_POOL_REVIEWERS=str(a.pool_reviewers),
             CORPUS_STRESS_POOL_ADMINS=str(a.pool_admins), CORPUS_STRESS_DISAGREE=str(a.disagree),
             CORPUS_STRESS_THINK_MS=str(a.think_ms), CORPUS_STRESS_REJECT=str(a.reject_rate), CORPUS_STRESS_ADMIN_REJECT=str(a.admin_reject),
             CORPUS_STRESS_PROCS=str(a.processes))
    for k, v in (("P_REPLAY", a.p_replay), ("P_LATE", a.p_late), ("P_DOUBLE", a.p_double),
                 ("P_RELEASE", a.p_release)):
        if v is not None:
            e[f"CORPUS_STRESS_{k}"] = str(v)
    if a.weights:
        wl, wr, wa = a.weights.split(",")
        e.update(CORPUS_STRESS_W_LABELER=wl, CORPUS_STRESS_W_REVIEWER=wr, CORPUS_STRESS_W_ADMIN=wa)
    return e


def prepare_workers(a) -> None:
    """Create the worker pool via /v1/admin/workers (idempotent on worker_id)."""
    import httpx
    jobs = ([("labeler", i, "standard") for i in range(a.pool_labelers)]
            + [("reviewer", i, "reviewer") for i in range(a.pool_reviewers)]
            + [("admin", i, "standard") for i in range(a.pool_admins)])
    hdr = {"X-Admin": "1", "X-Worker-Id": C.admin_uuid()}

    with httpx.Client(base_url=a.base_url, headers=hdr, timeout=30) as cl:
        def one(j):
            kind, i, status = j
            r = cl.post("/v1/admin/workers", json={"worker_id": C.worker_uuid(kind, i),
                                                   "display_name": f"stress-{kind}-{i}", "country": "US",
                                                   "status": status})
            r.raise_for_status()
        with ThreadPoolExecutor(16) as ex:
            list(ex.map(one, jobs))
    print(f"prepared {len(jobs)} workers", flush=True)


def run_hook(name: str, env_var: str, default: str, a) -> int:
    """TODO hooks owned by other builders. Command comes from env or the documented default."""
    cmd = os.environ.get(env_var, default)
    print(f"[hook:{name}] {cmd}", flush=True)
    if a.skip_hooks:
        print(f"[hook:{name}] skipped (--skip-hooks)")
        return 0
    return subprocess.call(shlex.split(cmd), cwd=C.REPO_ROOT)


def spawn_bg(cmd, env, log: Path):
    return subprocess.Popen(cmd, env=env, cwd=C.REPO_ROOT, stdout=open(log, "ab"), stderr=subprocess.STDOUT)


def terminate(p: subprocess.Popen | None, timeout=20):
    if p is None or p.poll() is not None:
        return
    p.terminate()
    try:
        p.wait(timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait(5)


# ----------------------------------------------------------------------------- inner run
def inner(a) -> int:
    rd = Path(a.run_dir)
    rd.mkdir(parents=True, exist_ok=True)
    size_pools(a)
    env = child_env(a, rd)
    meta = {"experiment": a.exp, "git_sha": git_sha(), "started": time.time(), "args": vars(a),
            "host": host_specs(), "clock": "epoch seconds UTC (time.time())"}
    got = []
    signal.signal(signal.SIGTERM, lambda *_: got.append("SIGTERM"))
    signal.signal(signal.SIGINT, lambda *_: got.append("SIGINT"))

    exp = a.exp
    if exp == "D":
        print("Experiment D (races) lives in tests/race (property-race builder); not a load run.", file=sys.stderr)
        return 5
    if exp == "G":
        rc = run_hook("ingest", "CORPUS_STRESS_INGEST_CMD",
                      f"{PY} -m corpus.ingest synth --files 2000 --workers 4 --out-json "
                      f"{rd / 'ingest.json'}", a)
        meta.update(ended=time.time(), exit=rc)
        (rd / "run_meta.json").write_text(json.dumps(meta, indent=2, default=str))
        return rc
    if exp == "C":
        rc = run_hook("seed-restore", "CORPUS_STRESS_SEED_RESTORE_CMD",
                      f"{PY} -m stress.seed restore --snapshot latest", a)  # TODO(seeder): restores cpx-seed-* volume
        if rc:
            print("seed restore hook failed (seeder builder not merged?). Use --skip-hooks if the 1 PB-sized "
                  "seed is already restored.", file=sys.stderr)
            return rc
    if exp in ("A", "B", "E", "F") and a.seed_cmd:
        rc = run_hook("seed", "CORPUS_STRESS_SEED_CMD", a.seed_cmd, a)  # TODO(seeder): project + assets + tasks
        if rc:
            return rc

    plan = PLANS[exp](a)
    meta["plan"] = plan
    (rd / "run_meta.json").write_text(json.dumps(meta, indent=2, default=str))
    total = sum(s["duration_s"] for s in plan["stages"])

    if not a.no_prepare:
        prepare_workers(a)

    rec = loc = chaos = None
    rec_cmd = [PY, "-m", "stress.recorder", "run", "--run-dir", str(rd), "--api-url", a.base_url,
               "--api-pids", a.api_pids, "--interval", "1"]
    exit_code = 0
    try:
        rec = spawn_bg(rec_cmd, env, rd / "recorder.log")
        time.sleep(1.5)
        lenv = dict(env, CORPUS_STRESS_PLAN=json.dumps(plan))
        lcmd = ["nice", "-n", "5", PY, "-m", "locust", "-f", str(C.REPO_ROOT / "stress" / "locustfile.py"),
                "--headless", "--host", a.base_url, "--csv", str(rd / "locust"), "--csv-full-history",
                "--run-time", f"{int(total + 60)}s", "--exit-code-on-error", "0", "--only-summary"]
        if a.processes > 1:
            lcmd += ["--processes", str(a.processes)]
        loc = spawn_bg(lcmd, lenv, rd / "locust.log")
        if exp == "E":
            cmd = os.environ.get("CORPUS_STRESS_CHAOS_CMD", a.chaos_cmd)
            if cmd:  # TODO(chaos builder): python -m stress.chaos run --scenario <name> --offset-s N
                time.sleep(a.chaos_offset_s)
                chaos = spawn_bg(shlex.split(cmd), env, rd / "chaos.log")
            else:
                print("E: no chaos command (CORPUS_STRESS_CHAOS_CMD / --chaos-cmd); load only", file=sys.stderr)
        deadline = time.time() + total + 90   # locust ignores --run-time when a shape is active
        while loc.poll() is None:
            if time.time() > deadline:
                print("inner: deadline exceeded, stopping locust", file=sys.stderr)
                exit_code = 124
                break
            if got:
                print(f"inner: {got[0]} -> shutting down", file=sys.stderr)
                exit_code = 143
                break
            time.sleep(0.5)
        terminate(loc, 30)
        if chaos is not None:
            terminate(chaos, 30)
        time.sleep(1.5)
        terminate(rec, 30)   # recorder merges timeseries.csv on SIGTERM
        rec = None
        if loc.returncode not in (0, None, -15):
            exit_code = exit_code or loc.returncode
    finally:
        for p in (loc, chaos, rec):
            terminate(p, 10)
        from stress import recorder
        recorder.merge(rd)
        meta["ended"] = time.time()
        meta["exit"] = exit_code
        (rd / "run_meta.json").write_text(json.dumps(meta, indent=2, default=str))
        (rd / "summary.json").write_text(json.dumps(summarize(rd, exp), indent=2))
    return exit_code


def summarize(rd: Path, exp: str) -> dict:
    s: dict = {"experiment": exp, "run_dir": str(rd)}
    acks = rd / "acks.jsonl"
    rows = []
    if acks.exists():
        for line in open(acks):
            try:
                rows.append(json.loads(line))
            except Exception:
                pass
    s["acks_total"] = len(rows)
    s["acks_by_kind"] = {k: sum(1 for r in rows if r["kind"] == k) for k in {r["kind"] for r in rows}}
    bl = rd / "blocked_workers.jsonl"
    s["blocked_workers"] = len({json.loads(x)["worker_id"] for x in open(bl) if x.strip()}) if bl.exists() else 0
    ll = rd / "locust.log"
    if ll.exists():
        s["locust_cpu_warnings"] = sum("CPU usage" in x for x in open(ll, errors="replace"))
    sl = rd / "shape_log.csv"
    if sl.exists():
        lines = sl.read_text().strip().splitlines()[1:]
        s["stop_note"] = next((ln for ln in reversed(lines) if ",STOP," in ln), None)
    ts = rd / "timeseries.csv"
    if ts.exists():
        import pandas as pd
        df = pd.read_csv(ts)
        if len(df):
            s["seconds"] = int(len(df))
            s["peak_req_s"] = float(df["req_s"].max())
            s["peak_ok_s"] = float(df["ok_s"].max())
            s["total_errors"] = int(df["err_s"].sum())
            s["max_p99_ms"] = float(df["p99_ms"].max()) if df["p99_ms"].notna().any() else None
    if exp == "F":
        first = {}
        for r in rows:  # first non-replay 2xx submit per task_ref of kind label
            if r["kind"] == "submit" and r.get("task_kind") == "label" and not r.get("is_retry") \
                    and r["task_ref"] not in first:
                first[r["task_ref"]] = r.get("next_state")
        n = len(first)
        dbl = sum(1 for v in first.values() if v == "in_consensus")
        if n:
            p = dbl / n
            s["double_label"] = {"label_submits": n, "in_consensus": dbl, "rate": p,
                                 "expected_rate": 0.10, "three_sigma": 3 * (0.1 * 0.9 / n) ** 0.5}
    return s


# ----------------------------------------------------------------------------- outer
def build_parser():
    ap = argparse.ArgumentParser(prog="stress.run_experiment")
    ap.add_argument("exp", choices=list("ABCDEFG"))
    ap.add_argument("--base-url", default=C.base_url())
    ap.add_argument("--project", default=C.project_id())
    ap.add_argument("--run-dir", default="")
    ap.add_argument("--inner", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--skip-hooks", action="store_true")
    ap.add_argument("--no-prepare", action="store_true", help="do not create workers")
    ap.add_argument("--seed-cmd", default="", help="TODO hook: seeder command (project/assets) run first")
    ap.add_argument("--api-pids", default="", help="comma list of uvicorn PIDs (pod count fallback)")
    ap.add_argument("--processes", type=int, default=1)
    ap.add_argument("--pool-labelers", type=int, default=200)
    ap.add_argument("--pool-reviewers", type=int, default=50)
    ap.add_argument("--pool-admins", type=int, default=2)
    ap.add_argument("--weights", default="", help="labeler,reviewer,admin user weights e.g. 90,9,1")
    # shapes
    ap.add_argument("--start-users", type=int, default=10)
    ap.add_argument("--step-users", type=int, default=10)
    ap.add_argument("--step-s", type=float, default=20)
    ap.add_argument("--max-steps", type=int, default=40)
    ap.add_argument("--stop-p99-ms", type=float, default=300)
    ap.add_argument("--no-stop-on-error", action="store_true")
    ap.add_argument("--ramp-steps", type=int, default=5)
    ap.add_argument("--hold-s", type=float, default=30)
    ap.add_argument("--peak-hold-s", type=float, default=120)
    ap.add_argument("--cool-s", type=float, default=180)
    ap.add_argument("--users", type=int, default=50)
    ap.add_argument("--duration", type=float, default=300)
    # behaviour
    ap.add_argument("--think-ms", type=float, default=100)
    ap.add_argument("--disagree", type=float, default=0.0)
    ap.add_argument("--reject-rate", type=float, default=0.0,
                    help="P(reviewer rejects). Default 0: rejects feed the ladder (probation/cut-off) and would "
                         "change the population under test")
    ap.add_argument("--admin-reject", type=float, default=0.0, help="P(admin rejects a dispute)")
    ap.add_argument("--p-replay", type=float)
    ap.add_argument("--p-late", type=float)
    ap.add_argument("--p-double", type=float)
    ap.add_argument("--p-release", type=float)
    ap.add_argument("--chaos-cmd", default="", help="E: command run mid-load (stress/chaos builder)")
    ap.add_argument("--chaos-offset-s", type=float, default=30)
    return ap


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    a = build_parser().parse_args(argv)
    if a.inner:
        return inner(a)
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    rd = DG.results_dir() / a.exp / ts
    rd.mkdir(parents=True, exist_ok=True)
    print(f"run dir: {rd}", flush=True)
    cmd = [PY, "-m", "stress.diskguard", "run", "--phase", f"exp-{a.exp}", "--", PY, "-m", "stress.run_experiment",
           *argv, "--inner", "--run-dir", str(rd)]
    env = dict(os.environ, PYTHONPATH=str(C.REPO_ROOT) + os.pathsep + os.environ.get("PYTHONPATH", ""))
    return subprocess.call(cmd, env=env, cwd=C.REPO_ROOT)


if __name__ == "__main__":
    sys.exit(main())
