"""Per-second metrics recorder.

    python -m stress.recorder run --run-dir D [--api-url URL] [--api-pids 1,2] [--interval 1]
    python -m stress.recorder merge --run-dir D        # rebuild timeseries.csv (crash recovery)

While running it appends one row per second of INFRA metrics to `timeseries_infra.csv`.
On SIGTERM/SIGINT (or `merge`) it joins them with the per-second request bins that the locust
processes wrote to `request_bins/bins-*.jsonl` and the stage log `shape_log.csv` into
`timeseries.csv` (columns TS_COLUMNS). Clock: epoch seconds UTC everywhere.

Sources (each optional; a missing source leaves its columns blank, it never crashes the recorder):
  api pods        kubectl --context k3d-cpx get deploy cpx-api -o json (every 5 s, 3 s timeout, in a
                  thread) else the count of live --api-pids else blank
  shards/buckets  GET {api}/v1/admin/routing (X-Admin: 1); parsed liberally, see _parse_routing;
                  fallback identity DB bucket_shard_map
  outbox lag      sum(count(*) WHERE published_at IS NULL) over active shards (identity `shards.dsn`)
  machine load    os.getloadavg(), top-3 non-corpus processes by CPU (psutil)
  SSD             bytes written since disk_baseline.json (diskguard's reader)

Env: CORPUS_RECORDER_KUBECTL=0 disables kubectl; CORPUS_RECORDER_DB=0 disables DB access;
     CORPUS_KUBE_CONTEXT (k3d-cpx), CORPUS_KUBE_DEPLOY (cpx-api), CORPUS_IDENTITY_DSN via Settings.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from stress import common as C
from stress import diskguard as DG

TS_COLUMNS = [
    "ts", "stage", "users_target", "users", "req_s", "ok_s", "neg_s", "err_s", "err_by_code", "acks_s", "claim_empty_s",
    "p50_ms", "p95_ms", "p99_ms",
    "api_pods", "api_pods_desired", "shards", "buckets_per_shard", "migrations_in_flight", "outbox_lag",
    "loadavg_1m", "loadavg_5m", "top_procs", "ssd_bytes_since_baseline", "free_bytes",
]
INFRA_COLUMNS = ["ts", "api_pods", "api_pods_desired", "shards", "buckets_per_shard", "migrations_in_flight",
                 "outbox_lag", "loadavg_1m", "loadavg_5m", "top_procs", "ssd_bytes_since_baseline", "free_bytes"]

FORBIDDEN_PORTS = {55432}
OURS = re.compile(r"corpus-platform|corpusplat|cpx-|stress\.|locust|uvicorn|com\.docker|Docker|Virtualization|VirtualMachine|qemu|vfkit|k3d|kubectl",
                  re.I)


# ----------------------------------------------------------------------------- samplers
class Shared:
    """Slow sources refreshed by background threads; the 1 s loop only reads."""

    def __init__(self):
        self.lock = threading.Lock()
        self.d: dict = {}

    def set(self, **kw):
        with self.lock:
            self.d.update(kw)

    def get(self) -> dict:
        with self.lock:
            return dict(self.d)


def _parse_routing(j) -> dict:
    """Liberal: {"shards":[{"shard_id","buckets":int|[..]|"bucket_count"}], "migrations_in_flight": int|list,
    "migrations":[...]}. Unknown shape => blanks."""
    out = {}
    if not isinstance(j, dict):
        return out
    shards = j.get("shards")
    if isinstance(shards, list) and shards and all(isinstance(x, dict) and "shard_id" in x for x in shards):
        per = {}
        for s in shards:
            if not isinstance(s, dict):
                continue
            if s.get("state") not in (None, "active", "draining"):
                continue
            b = s.get("buckets", s.get("bucket_count", s.get("n_buckets")))
            per[s.get("shard_id", "?")] = len(b) if isinstance(b, list) else b
        out["shards"] = len(per)
        out["buckets_per_shard"] = json.dumps(per, sort_keys=True)
    elif isinstance(shards, dict) and shards:
        out["shards"] = len(shards)
        out["buckets_per_shard"] = json.dumps({k: (len(v) if isinstance(v, list) else v) for k, v in shards.items()},
                                              sort_keys=True)
    m = j.get("migrations_in_flight", j.get("migrations"))
    if isinstance(m, list):
        m = len([x for x in m if not isinstance(x, dict) or x.get("phase") not in ("cleaned", "aborted")])
    if isinstance(m, int):
        out["migrations_in_flight"] = m
    return out


def _routing_thread(sh: Shared, api_url: str, stop: threading.Event):
    while not stop.is_set():
        try:
            req = urllib.request.Request(api_url.rstrip("/") + "/v1/admin/routing",
                                         headers={"X-Admin": "1", "X-Worker-Id": C.admin_uuid()})
            with urllib.request.urlopen(req, timeout=2) as r:
                sh.set(**_parse_routing(json.load(r)))
        except Exception:
            pass  # API down during chaos is expected: keep the last known value
        stop.wait(2.0)


def _kube_thread(sh: Shared, stop: threading.Event):
    ctx = os.environ.get("CORPUS_KUBE_CONTEXT", "k3d-cpx")
    dep = os.environ.get("CORPUS_KUBE_DEPLOY", "cpx-api")
    kubectl = shutil.which("kubectl")
    if os.environ.get("CORPUS_RECORDER_KUBECTL") == "0" or not kubectl:
        return
    while not stop.is_set():
        try:
            p = subprocess.run([kubectl, "--context", ctx, "get", "deploy", dep, "-o", "json"],
                               capture_output=True, text=True, timeout=3)
            if p.returncode == 0:
                j = json.loads(p.stdout)
                sh.set(api_pods=j.get("status", {}).get("readyReplicas", 0) or 0,
                       api_pods_desired=j.get("spec", {}).get("replicas"), _kube_ok=True)
        except Exception:
            pass
        stop.wait(5.0)


def _db_thread(sh: Shared, stop: threading.Event):
    if os.environ.get("CORPUS_RECORDER_DB") == "0":
        return
    try:
        import asyncpg
        from corpus.common.config import settings
        dsn = settings().identity_dsn
    except Exception:
        return
    if any(f":{p}/" in dsn or f":{p}?" in dsn for p in FORBIDDEN_PORTS):
        return

    async def run():
        conns: dict[str, "asyncpg.Connection"] = {}
        idc = None
        while not stop.is_set():
            try:
                if idc is None or idc.is_closed():
                    idc = await asyncpg.connect(dsn, timeout=2)
                shards = await idc.fetch("SELECT shard_id, dsn FROM shards WHERE state IN ('active','draining')")
                mapc = await idc.fetch("SELECT shard_id, count(*) AS n FROM bucket_shard_map GROUP BY 1")
                mig = await idc.fetchval("SELECT count(*) FROM bucket_migrations WHERE phase NOT IN ('cleaned','aborted')")
                upd = {"db_shards": len(shards), "db_buckets": json.dumps({r["shard_id"]: r["n"] for r in mapc}, sort_keys=True),
                       "db_migrations": mig}
                lag, ok = 0, False
                for r in shards:
                    if any(f":{p}/" in r["dsn"] for p in FORBIDDEN_PORTS):
                        continue
                    try:
                        c = conns.get(r["shard_id"])
                        if c is None or c.is_closed():
                            c = conns[r["shard_id"]] = await asyncpg.connect(r["dsn"], timeout=2)
                        lag += await c.fetchval("SELECT count(*) FROM outbox WHERE published_at IS NULL")
                        ok = True
                    except Exception:
                        conns.pop(r["shard_id"], None)
                if ok:
                    upd["outbox_lag"] = lag
                sh.set(**upd)
            except Exception:
                idc = None
                sh.set(db_shards=None, db_buckets=None, db_migrations=None, outbox_lag=None)
            await asyncio.sleep(2.0)

    try:
        asyncio.run(run())
    except Exception:
        pass


class ProcWatcher:
    def __init__(self):
        import psutil
        self.ps = psutil
        self.procs: dict[int, tuple] = {}   # pid -> (Process, ours: bool, name)
        self.me = os.getpid()

    def top3(self) -> str:
        ps, rows, seen = self.ps, [], set()
        for p in ps.process_iter(["pid", "name"]):
            pid = p.info["pid"]
            seen.add(pid)
            ent = self.procs.get(pid)
            if ent is None:
                try:
                    cmd = " ".join(p.cmdline())
                except Exception:
                    cmd = ""
                name = p.info["name"] or ""
                ent = self.procs[pid] = (p, bool(OURS.search(cmd) or OURS.search(name)), name)
                try:
                    p.cpu_percent(None)
                except Exception:
                    pass
                continue
            if ent[1]:
                continue
            try:
                cpu = ent[0].cpu_percent(None)
            except Exception:
                continue
            if cpu > 0:
                rows.append((cpu, ent[2], pid))
        for pid in set(self.procs) - seen:
            self.procs.pop(pid, None)
        rows.sort(reverse=True)
        return json.dumps([f"{n}:{c:.0f}%" for c, n, _ in rows[:3]])


# ----------------------------------------------------------------------------- run loop
def run(args) -> int:
    rd = Path(args.run_dir)
    rd.mkdir(parents=True, exist_ok=True)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    sh = Shared()
    threads = []
    if args.api_url:
        threads.append(threading.Thread(target=_routing_thread, args=(sh, args.api_url, stop), daemon=True))
    threads.append(threading.Thread(target=_kube_thread, args=(sh, stop), daemon=True))
    threads.append(threading.Thread(target=_db_thread, args=(sh, stop), daemon=True))
    for t in threads:
        t.start()
    pids = [int(x) for x in (args.api_pids or "").split(",") if x.strip()]
    base = DG.load_baseline()
    try:
        watcher = ProcWatcher()
    except Exception:
        watcher = None
    ssd = {"v": None, "t": 0.0}
    out = rd / "timeseries_infra.csv"
    fresh = not out.exists()
    fh = open(out, "a", newline="", buffering=1)
    w = csv.writer(fh)
    if fresh:
        w.writerow(INFRA_COLUMNS)
    interval = max(0.2, args.interval)
    next_t = (int(time.time() / interval) + 1) * interval
    while not stop.is_set():
        stop.wait(max(0.0, next_t - time.time()))
        if stop.is_set():
            break
        now = time.time()
        next_t += interval
        if next_t < now:  # fell behind: skip, do not burst
            next_t = (int(now / interval) + 1) * interval
        d = sh.get()
        pods = d.get("api_pods")
        if pods is None and pids:
            pods = sum(1 for p in pids if _alive(p))
        if now - ssd["t"] >= 5 and base:
            ssd["t"] = now
            try:
                ssd["v"] = DG.delta_since_baseline(DG.read_bytes_written(), base)
            except Exception:
                pass
        try:
            free = DG.read_free_bytes()
        except Exception:
            free = ""
        la = os.getloadavg()
        w.writerow([int(now), _b(pods), _b(d.get("api_pods_desired")),
                    _b(_first(d, "db_shards", "shards")),
                    _b(_first(d, "db_buckets", "buckets_per_shard")),
                    _b(_first(d, "db_migrations", "migrations_in_flight")), _b(d.get("outbox_lag")),
                    f"{la[0]:.2f}", f"{la[1]:.2f}", watcher.top3() if watcher else "",
                    _b(ssd["v"]), free])
    fh.close()
    merge(rd)
    return 0


def _b(v):
    return "" if v is None else v


def _first(d: dict, *keys):
    """First key with a non-None value (identity DB first, API routing as fallback)."""
    for k in keys:
        if d.get(k) is not None:
            return d[k]
    return None


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


# ----------------------------------------------------------------------------- merge
def _load_bins(rd: Path):
    sec: dict[int, dict] = {}
    users_pid: dict[int, dict[int, int]] = {}   # pid -> {sec: users}
    for f in sorted(glob.glob(str(rd / "request_bins" / "bins-*.jsonl"))):
        for line in open(f):
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue  # torn last line of a killed process
            s = r["sec"]
            a = sec.setdefault(s, {"n": 0, "ok": 0, "neg": 0, "err": 0, "empty": 0, "codes": {}, "hist": {}})
            for k in ("n", "ok", "neg", "err", "empty"):
                a[k] += r.get(k, 0)
            for k, v in r["codes"].items():
                a["codes"][k] = a["codes"].get(k, 0) + v
            for k, v in r["hist"].items():
                a["hist"][int(k)] = a["hist"].get(int(k), 0) + v
            users_pid.setdefault(r["pid"], {})[s] = r["users"]
    return sec, users_pid


def _load_stages(rd: Path):
    f = rd / "shape_log.csv"
    if not f.exists():
        return []
    rows = []
    for r in csv.DictReader(open(f)):
        try:
            rows.append((float(r["ts"]), r["stage"], r["users_target"]))
        except Exception:
            pass
    return rows


def merge(rd: Path) -> Path:
    rd = Path(rd)
    bins, users_pid = _load_bins(rd)
    infra = {}
    f = rd / "timeseries_infra.csv"
    if f.exists():
        for r in csv.DictReader(open(f)):
            try:
                infra[int(r["ts"])] = r
            except Exception:
                pass
    stages = _load_stages(rd)
    acks_by_sec: dict[int, int] = {}
    af = rd / "acks.jsonl"
    if af.exists():
        for line in open(af):
            try:
                t = int(json.loads(line)["ts"])
            except Exception:
                continue
            acks_by_sec[t] = acks_by_sec.get(t, 0) + 1
    secs = sorted(set(bins) | set(infra))
    out = rd / "timeseries.csv"
    last_users = {pid: 0 for pid in users_pid}
    with open(out, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(TS_COLUMNS)
        if not secs:
            return out
        si = -1
        for s in range(secs[0], secs[-1] + 1):
            while si + 1 < len(stages) and stages[si + 1][0] <= s + 1:
                si += 1
            stage, tgt = (stages[si][1], stages[si][2]) if si >= 0 else ("", "")
            for pid, m in users_pid.items():
                if s in m:
                    last_users[pid] = m[s]
            users = sum(last_users.values()) if bins else ""
            b = bins.get(s)
            ir = infra.get(s, {})
            if b:
                row = [b["n"], b["ok"], b["neg"], b["err"], json.dumps(b["codes"], sort_keys=True), acks_by_sec.get(s, 0), b["empty"],
                       *(_r(C.hist_percentile(b["hist"], q)) for q in (0.5, 0.95, 0.99))]
            else:
                row = [0, 0, 0, 0, "{}", acks_by_sec.get(s, 0), 0, "", "", ""]
            w.writerow([s, stage, tgt, users, *row] + [ir.get(c, "") for c in INFRA_COLUMNS[1:]])
    return out


def _r(v):
    return "" if v is None else round(v, 2)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="stress.recorder")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--run-dir", required=True)
    r.add_argument("--api-url", default="")
    r.add_argument("--api-pids", default="")
    r.add_argument("--interval", type=float, default=1.0)
    m = sub.add_parser("merge")
    m.add_argument("--run-dir", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "merge":
        print(merge(Path(a.run_dir)))
        return 0
    return run(a)


if __name__ == "__main__":
    sys.exit(main())
