"""Fault-plan runner.

Plan (YAML or JSON):
  name: experiment-e
  faults:
    - {at: 20,  fault: kill_container,   target: cpx-shard-1, down_s: 0}
    - {at: 60,  fault: toxic_latency,    target: shard-2, duration: 30, latency_ms: 800}
    - {at: 100, fault: pause_container,  target: cpx-shard-0, duration: 10}
    - {at: 140, fault: redpanda_restart, duration: 15}
    - {at: 180, fault: api_pods,         count: 1}
`at` = seconds after the runner starts. Faults may overlap (each runs in its own thread). Every
fault is recorded in faults.jsonl (see faultlog.py for the format).
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from stress.chaos.faults import Injector
from stress.chaos.faultlog import FaultLog

FAULTS = {"kill_container", "pause_container", "stop_container", "redpanda_restart", "api_pods",
          "toxic", "toxic_latency", "toxic_timeout", "toxic_reset_peer", "toxic_bandwidth", "toxic_down"}
NEEDS_TARGET = FAULTS - {"redpanda_restart", "api_pods"}


def load_plan(path: str | Path) -> dict:
    text = Path(path).read_text()
    if str(path).endswith((".yaml", ".yml")):
        import yaml
        plan = yaml.safe_load(text)
    else:
        plan = json.loads(text)
    return validate(plan)


def validate(plan: dict) -> dict:
    if not isinstance(plan, dict) or not isinstance(plan.get("faults"), list) or not plan["faults"]:
        raise ValueError("plan needs a non-empty `faults` list")
    for i, f in enumerate(plan["faults"]):
        if f.get("fault") not in FAULTS:
            raise ValueError(f"fault #{i}: unknown fault {f.get('fault')!r}; one of {sorted(FAULTS)}")
        if "at" not in f or float(f["at"]) < 0:
            raise ValueError(f"fault #{i}: `at` (seconds >= 0) required")
        if f["fault"] in NEEDS_TARGET and not f.get("target"):
            raise ValueError(f"fault #{i}: `target` required for {f['fault']}")
        if f["fault"] == "toxic" and f.get("kind") not in ("latency", "timeout", "reset_peer", "bandwidth", "down"):
            raise ValueError(f"fault #{i}: toxic needs kind")
    plan["faults"] = sorted(plan["faults"], key=lambda x: float(x["at"]))
    return plan


def run_plan(plan: dict, inj: Injector, *, time_scale: float = 1.0, log=print) -> list[dict]:
    """Execute the plan. time_scale < 1 compresses time (tests). Returns final records."""
    plan = validate(plan)
    stop = inj.stop
    results: list[dict] = []
    lock = threading.Lock()
    threads: list[threading.Thread] = []
    t0 = time.monotonic()

    def go(spec):
        r = inj.run(spec)
        with lock:
            results.append(r)
        log(f"[{time.monotonic() - t0:6.1f}s] {r['fault']} {r['target']}: "
            f"{'recovered in %.1fs' % r['recovery_s'] if r['ok'] else 'FAILED ' + str(r['error'])}")

    for spec in plan["faults"]:
        wait = float(spec["at"]) * time_scale - (time.monotonic() - t0)
        if wait > 0 and stop.wait(wait):
            log("stop requested: remaining faults skipped")
            break
        th = threading.Thread(target=go, args=(spec,), daemon=True)
        th.start()
        threads.append(th)
    for th in threads:
        th.join()
    return results


def run_plan_file(path: str, log_path: str, *, time_scale: float = 1.0, **inj_kw) -> list[dict]:
    plan = load_plan(path)
    stop = threading.Event()
    import signal
    old = {s: signal.signal(s, lambda *_: stop.set()) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        inj = Injector(FaultLog(log_path), stop_event=stop, **inj_kw)
        return run_plan(plan, inj, time_scale=time_scale)
    finally:
        for s, h in old.items():
            signal.signal(s, h)
