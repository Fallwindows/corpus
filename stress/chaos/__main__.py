"""CLI:  python -m stress.chaos <cmd> ...   (all commands append to --log, default faults.jsonl)

  kill <container> [--down-s N]            docker kill -s KILL, optional hold, docker start, wait healthy
  pause <container> --duration N           docker pause / unpause
  stop <container> --duration N            graceful stop / start
  redpanda [--duration N]                  stop/start cpx-redpanda
  api-pods [--count N]                     kubectl --context k3d-cpx delete pod -l app=cpx-api --wait=false
  toxic <latency|timeout|reset_peer|bandwidth|down> <proxy|shard-N|port> --duration N [--latency-ms ..]
  clear-toxics                             remove every chaos-created toxic
  schedule <plan.yaml|json> [--time-scale F] [--check]
  summarize <faults.jsonl>
"""
from __future__ import annotations

import argparse
import json
import sys

from stress.chaos import dockerutil as dk
from stress.chaos import faultlog, schedule
from stress.chaos.faults import Injector
from stress.chaos.toxi import Toxi


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m stress.chaos")
    ap.add_argument("--log", default="faults.jsonl")
    ap.add_argument("--health-timeout", type=float, default=180.0)
    sub = ap.add_subparsers(dest="cmd", required=True)
    k = sub.add_parser("kill"); k.add_argument("target"); k.add_argument("--down-s", type=float, default=0.0)
    p = sub.add_parser("pause"); p.add_argument("target"); p.add_argument("--duration", type=float, required=True)
    s = sub.add_parser("stop"); s.add_argument("target"); s.add_argument("--duration", type=float, required=True)
    r = sub.add_parser("redpanda"); r.add_argument("--duration", type=float, default=10.0)
    a = sub.add_parser("api-pods"); a.add_argument("--count", type=int, default=0)
    a.add_argument("--namespace", default="default")
    t = sub.add_parser("toxic")
    t.add_argument("kind", choices=["latency", "timeout", "reset_peer", "bandwidth", "down"])
    t.add_argument("target")
    t.add_argument("--duration", type=float, required=True)
    t.add_argument("--latency-ms", type=int); t.add_argument("--jitter-ms", type=int)
    t.add_argument("--timeout-ms", type=int); t.add_argument("--rate-kbps", type=int)
    t.add_argument("--stream", default="downstream", choices=["downstream", "upstream"])
    sub.add_parser("clear-toxics")
    sc = sub.add_parser("schedule"); sc.add_argument("plan")
    sc.add_argument("--time-scale", type=float, default=1.0); sc.add_argument("--check", action="store_true")
    sm = sub.add_parser("summarize"); sm.add_argument("file", nargs="?")
    ns = ap.parse_args(argv)

    if ns.cmd == "summarize":
        print(json.dumps(faultlog.summarize(ns.file or ns.log), indent=2))
        return 0
    if ns.cmd == "clear-toxics":
        print(f"removed {Toxi().clear_ours()} toxics")
        return 0
    if ns.cmd == "schedule" and ns.check:
        plan = schedule.load_plan(ns.plan)
        for f in plan["faults"]:
            print(f"t+{f['at']:>6}s  {f['fault']:<18} {f.get('target', '-')}")
        return 0
    try:
        if ns.cmd == "schedule":
            res = schedule.run_plan_file(ns.plan, ns.log, time_scale=ns.time_scale, health_timeout=ns.health_timeout)
            print(json.dumps(faultlog.summarize(ns.log), indent=2))
            return 0 if all(x["ok"] for x in res) else 1
        inj = Injector(faultlog.FaultLog(ns.log), health_timeout=ns.health_timeout,
                       **({"namespace": ns.namespace} if ns.cmd == "api-pods" else {}))
        if ns.cmd == "kill":
            rec = inj.kill_container(ns.target, ns.down_s)
        elif ns.cmd == "pause":
            rec = inj.pause_container(ns.target, ns.duration)
        elif ns.cmd == "stop":
            rec = inj.stop_container(ns.target, ns.duration)
        elif ns.cmd == "redpanda":
            rec = inj.redpanda_restart(ns.duration)
        elif ns.cmd == "api-pods":
            rec = inj.api_pods(ns.count)
        else:
            attrs = {k2: v for k2, v in dict(latency_ms=ns.latency_ms, jitter_ms=ns.jitter_ms,
                                             timeout_ms=ns.timeout_ms, rate_kbps=ns.rate_kbps,
                                             stream=ns.stream).items() if v is not None}
            rec = inj.toxic(ns.kind, ns.target, ns.duration, **attrs)
    except dk.Refused as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 3
    print(json.dumps(rec))
    return 0 if rec["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
