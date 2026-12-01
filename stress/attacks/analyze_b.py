"""Summarise an experiment-B run dir: scaling timeline + errors split by cause window.

    python -m stress.attacks.analyze_b <run_dir> [--rebal-events path] [--k8s-events path]

Writes <run_dir>/b_summary.json and <run_dir>/b_chart.csv (ts_rel, stage, users, acks_s, req_s, err_s,
p99_ms, api_pods, shards, migrations_in_flight) for the chart/video.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir")
    ap.add_argument("--rebal-events", default="")
    a = ap.parse_args()
    rd = Path(a.run_dir)
    df = pd.read_csv(rd / "timeseries.csv")
    df = df[df.ts >= df[df.users > 0].ts.min() - 5]
    t0 = int(df.ts.min())
    df["t"] = df.ts - t0
    out = {"run_dir": str(rd), "seconds": int(len(df))}
    # scaling timeline
    pods = df.api_pods.ffill()
    shards = df.shards.ffill()
    out["api_pods_min_max"] = [int(pods.min()), int(pods.max())]
    out["api_pods_changes"] = [(int(r.t), int(r.api_pods)) for _, r in df[pods.diff().fillna(0) != 0].iterrows()]
    out["shards_changes"] = [(int(r.t), int(r.shards)) for _, r in df[shards.diff().fillna(0) != 0].iterrows()]
    out["peak_acks_s"] = float(df.acks_s.max())
    out["acks_s_by_stage"] = {k: round(float(v), 1) for k, v in df.groupby("stage").acks_s.mean().items()}
    out["p99_by_stage"] = {k: round(float(v), 1) for k, v in df.groupby("stage").p99_ms.median().items()}
    out["total_errors"] = int(df.err_s.sum())
    errs = df[df.err_s > 0]
    mig = df.migrations_in_flight.fillna(0) > 0
    out["errors_during_migrations"] = int(df[mig].err_s.sum())
    out["seconds_with_migrations"] = int(mig.sum())
    pod_change = pods.diff().fillna(0) != 0
    near_pod_change = pod_change.rolling(11, center=True, min_periods=1).max().astype(bool)
    out["errors_within_5s_of_pod_count_change"] = int(df[near_pod_change].err_s.sum())
    codes = {}
    for _, r in errs.iterrows():
        for k, v in json.loads(r.err_by_code).items():
            codes[k] = codes.get(k, 0) + v
    out["errors_by_code"] = codes
    out["error_seconds"] = [(int(r.t), r.stage, r.err_by_code, int(r.api_pods) if r.api_pods == r.api_pods else None,
                             bool(mig.loc[i])) for i, r in errs.iterrows()]
    out["loadavg_1m_mean_max"] = [round(float(df.loadavg_1m.mean()), 1), round(float(df.loadavg_1m.max()), 1)]
    if a.rebal_events and Path(a.rebal_events).exists():
        ev = [json.loads(x) for x in open(a.rebal_events) if x.strip()]
        moved = [e for e in ev if e.get("event_type") == "BucketMoved" or e.get("type") == "BucketMoved"]
        prov = [e for e in ev if "ShardProvisioned" in json.dumps(e)]
        fence = [((e.get("payload") or e).get("fence_ms")) for e in moved]
        fence = [f for f in fence if isinstance(f, (int, float)) and f >= 0]
        out["bucket_moves"] = len(moved)
        out["shards_provisioned"] = len(prov)
        if fence:
            s = pd.Series(fence)
            out["fence_ms_p50_p95_p99_max"] = [float(s.quantile(q)) for q in (.5, .95, .99)] + [float(s.max())]
    cols = ["t", "stage", "users", "acks_s", "req_s", "err_s", "p50_ms", "p99_ms", "api_pods", "api_pods_desired",
            "shards", "buckets_per_shard", "migrations_in_flight", "loadavg_1m"]
    df[cols].to_csv(rd / "b_chart.csv", index=False)
    (rd / "b_summary.json").write_text(json.dumps(out, indent=2, default=str))
    print(json.dumps({k: v for k, v in out.items() if k != "error_seconds"}, indent=1, default=str))
    print("error seconds:", out["error_seconds"][:40])


if __name__ == "__main__":
    main()
