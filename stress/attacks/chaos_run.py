"""Chaos wrapper for experiment E (breaker; reconciles the two file formats).

    CORPUS_STRESS_CHAOS_CMD=".venv/bin/python -m stress.attacks.chaos_run <plan.yaml>"

`run_experiment E` starts the chaos command with env CORPUS_RUN_DIR set. This wrapper runs
`python -m stress.chaos --log $CORPUS_RUN_DIR/faults.jsonl schedule <plan>` (the chaos builder's
format: two lines per fault_id, last wins) and, on exit (also on SIGTERM), converts it to
`$CORPUS_RUN_DIR/chaos_events.jsonl` (the load harness's expectation: one line per fault with
epoch timestamps: fault_id, fault, target, injected_at, recovered_at, recovery_s, ok, error) and
`chaos_summary.json` (`python -m stress.chaos summarize`).
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from datetime import datetime
from pathlib import Path


def epoch(iso):
    if not iso:
        return None
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def convert(rd: Path) -> None:
    src = rd / "faults.jsonl"
    if not src.exists():
        return
    last = {}
    for ln in src.read_text().splitlines():
        try:
            d = json.loads(ln)
        except Exception:
            continue
        last[d["fault_id"]] = d
    with open(rd / "chaos_events.jsonl", "w") as fh:
        for d in sorted(last.values(), key=lambda x: x.get("ts_epoch") or 0):
            fh.write(json.dumps({"fault_id": d["fault_id"], "fault": d.get("fault"), "target": d.get("target"),
                                 "injected_at": d.get("ts_epoch") or epoch(d.get("ts")),
                                 "recovered_at": epoch(d.get("recovered_at")), "recovery_s": d.get("recovery_s"),
                                 "duration_s": d.get("duration_s"), "ok": d.get("ok"), "error": d.get("error"),
                                 "params": d.get("params")}) + "\n")
    out = subprocess.run([sys.executable, "-m", "stress.chaos", "summarize", str(src)], capture_output=True, text=True)
    (rd / "chaos_summary.json").write_text(out.stdout)


def main() -> int:
    rd = Path(os.environ.get("CORPUS_RUN_DIR", "."))
    plan = sys.argv[1]
    p = subprocess.Popen([sys.executable, "-m", "stress.chaos", "--log", str(rd / "faults.jsonl"), "schedule", plan])

    def fwd(sig, _f):
        p.send_signal(sig)
    signal.signal(signal.SIGTERM, fwd)
    signal.signal(signal.SIGINT, fwd)
    rc = p.wait()
    convert(rd)
    return rc


if __name__ == "__main__":
    sys.exit(main())
