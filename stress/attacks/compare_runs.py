"""Compare two load runs (e.g. C vs the empty baseline) per route and per task kind.

    python -m stress.attacks.compare_runs <baseline_run_dir> <run_dir> [--min-users N]

Prints, per run: seconds at >= N users, acks/s mean, request p50/p95/p99 (locust aggregate), per-route
p50/p99 from locust_stats.csv, and acks by (kind, task_kind). Writes <run_dir>/compare.json.
"""
from __future__ import annotations

import argparse
import collections
import csv
import json
from pathlib import Path

import pandas as pd


def one(rd: Path, min_users: int) -> dict:
    df = pd.read_csv(rd / "timeseries.csv")
    d = df[df.users >= min_users]
    out = {"run": str(rd), "seconds": int(len(d)), "acks_s_mean": round(float(d.acks_s.mean()), 1),
           "req_s_mean": round(float(d.req_s.mean()), 1), "errors": int(d.err_s.sum()),
           "p99_per_s_median": float(d.p99_ms.median()), "loadavg_1m_mean": round(float(d.loadavg_1m.mean()), 1)}
    routes = {}
    for r in csv.DictReader(open(rd / "locust_stats.csv")):
        routes[r["Name"]] = {"n": int(r["Request Count"]), "p50": r["50%"], "p95": r["95%"], "p99": r["99%"],
                             "max": round(float(r["Max Response Time"]))}
    out["routes"] = routes
    kinds = collections.Counter()
    for ln in open(rd / "acks.jsonl"):
        try:
            a = json.loads(ln)
        except Exception:
            continue
        kinds[f"{a.get('kind')}/{a.get('task_kind')}"] += 1
    out["acks_by_kind"] = dict(kinds.most_common())
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("baseline")
    ap.add_argument("run")
    ap.add_argument("--min-users", type=int, default=1)
    a = ap.parse_args()
    res = {"baseline": one(Path(a.baseline), a.min_users), "run": one(Path(a.run), a.min_users)}
    (Path(a.run) / "compare.json").write_text(json.dumps(res, indent=1))
    for k in ("baseline", "run"):
        r = res[k]
        print(k, {x: r[x] for x in ("seconds", "acks_s_mean", "req_s_mean", "errors", "p99_per_s_median", "loadavg_1m_mean")})
        for name in ("claim", "submit", "decide", "dispute_resolve", "disputes_list", "Aggregated"):
            if name in r["routes"]:
                print("   ", name, r["routes"][name])
        print("    acks:", r["acks_by_kind"])


if __name__ == "__main__":
    main()
