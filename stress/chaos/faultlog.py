"""faults.jsonl writer / reader.

One JSON object per line. Every fault gets a `fault_id`; it is written TWICE with the same schema:
once at injection (recovered_at = null) and once when recovery is observed (the LAST line per
fault_id wins). So a crash mid-fault still leaves the injection on record.

  fault_id      "f0001"                       unique within the file
  ts            "2026-11-30T12:00:00.123+00:00"  injection time (UTC, ISO-8601)
  ts_epoch      1764504000.123
  fault         kill_container | pause_container | stop_container | redpanda_restart | api_pods |
                toxic_latency | toxic_timeout | toxic_reset_peer | toxic_bandwidth | toxic_down
  target        container name / proxy name / "api-pods"
  duration_s    planned time the fault is held (down / paused / toxic installed)
  params        fault-specific dict (e.g. {"latency_ms": 500})
  recovered_at  ISO time the target was observed healthy again (null until then / never)
  recovery_s    recovered_at - ts  (includes the held duration; the "recovered in T seconds" number)
  ok            true when recovery was observed within the timeout, false otherwise, null in-flight
  error         string or null
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="milliseconds")


class FaultLog:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._n = 0
        if self.path.exists():
            self._n = len({json.loads(l)["fault_id"] for l in self.path.read_text().splitlines() if l.strip()})

    def _write(self, rec: dict) -> None:
        with self._lock:
            with self.path.open("a") as f:
                f.write(json.dumps(rec) + "\n")
                f.flush()

    def begin(self, fault: str, target: str, duration_s: float = 0.0, params: dict | None = None) -> dict:
        with self._lock:
            self._n += 1
            fid = f"f{self._n:04d}"
        now = time.time()
        rec = {"fault_id": fid, "ts": iso(now), "ts_epoch": now, "fault": fault, "target": target,
               "duration_s": duration_s, "params": params or {}, "recovered_at": None,
               "recovery_s": None, "ok": None, "error": None}
        self._write(rec)
        return rec

    def end(self, rec: dict, ok: bool, error: str | None = None, recovered_epoch: float | None = None) -> dict:
        now = recovered_epoch if recovered_epoch is not None else time.time()
        out = dict(rec)
        out["ok"] = ok
        out["error"] = error
        if ok:
            out["recovered_at"] = iso(now)
            out["recovery_s"] = round(now - rec["ts_epoch"], 3)
        self._write(out)
        return out


def read(path: str | Path) -> list[dict]:
    """Final state of every fault (last line per fault_id), in injection order."""
    final: dict[str, dict] = {}
    for line in Path(path).read_text().splitlines():
        if line.strip():
            r = json.loads(line)
            final[r["fault_id"]] = r
    return list(final.values())


def summarize(path: str | Path) -> dict:
    rows = read(path)
    done = [r for r in rows if r["ok"]]
    rec = sorted(r["recovery_s"] for r in done)
    return {
        "injected": len(rows), "recovered": len(done), "failed_to_recover": sum(1 for r in rows if r["ok"] is False),
        "in_flight": sum(1 for r in rows if r["ok"] is None),
        "recovery_s_max": rec[-1] if rec else None,
        "recovery_s_median": rec[len(rec) // 2] if rec else None,
        "by_fault": {k: sum(1 for r in rows if r["fault"] == k) for k in sorted({r["fault"] for r in rows})},
        "sentence": (f"{len(rows)} failures injected, {len(done)} recovered"
                     + (f", slowest recovery {rec[-1]:.1f}s" if rec else "")),
    }
