"""Bottleneck sidecar: which tier saturated? (breaker tool)

    python -m stress.attacks.sidecar --out <run_dir>/sidecar.csv [--interval 1]

Per second: per-shard xact/s (pg_stat_database commits+rollbacks delta), active/total backends,
waiting-on-lock backends; every ~3 s: `docker stats` CPU% of every cpx-* container (shards, redis,
redpanda, identity, k3d node = all API/relay pods) and `kubectl top pods` CPU of cpx-api pods.
Runs until SIGTERM.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import signal
import subprocess
import threading
import time

import asyncpg

IDENTITY = os.environ.get("CORPUS_IDENTITY_DSN", "postgresql://corpus:corpus@127.0.0.1:16530/corpus_identity")
KCFG = os.environ.get("KUBECONFIG", "/tmp/cpx-kubeconfig")

_docker: dict = {}
_pods: dict = {}
_stop = threading.Event()


def docker_loop():
    while not _stop.is_set():
        try:
            out = subprocess.run(["docker", "stats", "--no-stream", "--format", "{{.Name}} {{.CPUPerc}}"],
                                 capture_output=True, text=True, timeout=10).stdout
            d = {}
            for ln in out.splitlines():
                p = ln.split()
                if len(p) == 2 and (p[0].startswith("cpx-") or p[0].startswith("k3d-cpx")):
                    d[p[0]] = float(p[1].rstrip("%") or 0)
            _docker.clear()
            _docker.update(d)
        except Exception:
            pass
        try:
            out = subprocess.run(["kubectl", "--kubeconfig", KCFG, "top", "pods", "--no-headers"],
                                 capture_output=True, text=True, timeout=10).stdout
            d = {}
            for ln in out.splitlines():
                p = ln.split()
                if len(p) >= 3:
                    d[p[0]] = p[1]
            _pods.clear()
            _pods.update(d)
        except Exception:
            pass
        _stop.wait(2)


async def main_async(a):
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(s, stop.set)
    threading.Thread(target=docker_loop, daemon=True).start()
    conns: dict[str, asyncpg.Connection] = {}
    prev: dict[str, tuple[float, int]] = {}
    new = not os.path.exists(a.out)
    fh = open(a.out, "a", newline="")
    w = csv.writer(fh)
    if new:
        w.writerow(["ts", "shard", "xact_s", "active", "total_backends", "lock_wait", "docker_cpu", "pods_cpu"])
    while not stop.is_set():
        t = time.time()
        try:
            idc = await asyncpg.connect(IDENTITY, timeout=3)
            shards = {r["shard_id"]: r["dsn"] for r in await idc.fetch(
                "SELECT shard_id,dsn FROM shards WHERE state IN ('active','draining')")}
            await idc.close()
        except Exception:
            shards = {}
        for sid, dsn in shards.items():
            try:
                c = conns.get(sid)
                if c is None or c.is_closed():
                    c = conns[sid] = await asyncpg.connect(dsn, timeout=3)
                r = await c.fetchrow(
                    "SELECT (SELECT xact_commit+xact_rollback FROM pg_stat_database WHERE datname=current_database()) x,"
                    " (SELECT count(*) FROM pg_stat_activity WHERE state='active' AND backend_type='client backend') act,"
                    " (SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend') tot,"
                    " (SELECT count(*) FROM pg_stat_activity WHERE wait_event_type='Lock') lw")
                x = int(r["x"])
                rate = ""
                if sid in prev:
                    pt, px = prev[sid]
                    rate = round((x - px) / max(1e-3, t - pt), 1)
                prev[sid] = (t, x)
                w.writerow([round(t, 2), sid, rate, r["act"], r["tot"], r["lw"], json.dumps(_docker), json.dumps(_pods)])
            except Exception as e:
                conns.pop(sid, None)
                w.writerow([round(t, 2), sid, "", "", "", "", json.dumps(_docker), f"err:{type(e).__name__}"])
        fh.flush()
        try:
            await asyncio.wait_for(stop.wait(), max(0.05, a.interval - (time.time() - t)))
        except asyncio.TimeoutError:
            pass
    _stop.set()
    fh.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--interval", type=float, default=1.0)
    asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    main()
