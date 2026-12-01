"""Shared helpers for the load harness. One clock everywhere: epoch seconds (UTC, time.time())."""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import time
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BASE_URL = "http://127.0.0.1:16800"
NS = uuid.UUID("c0c0c0c0-5eed-4c0d-8a8a-000000000001")

# default stress project (the seeder may override with CORPUS_STRESS_PROJECT)
DEFAULT_PROJECT_ID = str(uuid.uuid5(NS, "project/stress-default"))


def env_str(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def env_f(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def env_i(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def base_url() -> str:
    return env_str("CORPUS_STRESS_BASE", DEFAULT_BASE_URL)


def project_id() -> str:
    return env_str("CORPUS_STRESS_PROJECT", DEFAULT_PROJECT_ID)


def worker_uuid(kind: str, index: int) -> str:
    """Deterministic worker ids so the seed/prepare step and the users agree without a shared file."""
    return str(uuid.uuid5(NS, f"worker/{kind}/{index}"))


def admin_uuid(index: int = 0) -> str:
    return worker_uuid("admin", index)


def run_dir() -> Path:
    d = os.environ.get("CORPUS_RUN_DIR")
    if not d:
        d = str(REPO_ROOT / "stress" / "results" / "_adhoc" / time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()))
    p = Path(d)
    p.mkdir(parents=True, exist_ok=True)
    return p


# ---------------------------------------------------------------- canonical hashing
def canonical_hash(body) -> str:
    """sha256 of the canonical JSON (parsed, sorted keys) so re-serialised replays compare equal."""
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:32]


# ---------------------------------------------------------------- acks.jsonl (invariant I1)
class AckLog:
    """Append-only; one os.write per line on an O_APPEND fd => safe across locust processes."""

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else run_dir() / "acks.jsonl"
        self.fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)

    def write(self, **fields) -> None:
        fields.setdefault("ts", time.time())
        os.write(self.fd, (json.dumps(fields, separators=(",", ":")) + "\n").encode())


ACK_FIELDS = [
    "ts", "kind", "task_ref", "task_kind", "worker_id", "idem_key", "lease_token", "http_status",
    "label_id", "review_id", "dispute_ref", "next_state", "response_hash",
    "replay_header", "is_retry", "attempt", "deliberate", "group", "pid",
]


# ---------------------------------------------------------------- payload generators
# Deterministic from (asset_id, schema): blind double labels by two different workers on the same
# asset agree unless the "disagree" knob flips them (experiment F needs a controlled agreement rate).
def _rng(asset_id: str, salt: str) -> random.Random:
    return random.Random(int(hashlib.sha256(f"{asset_id}/{salt}".encode()).hexdigest()[:16], 16))


CLASSES = ["cattle", "horse", "sheep", "fence", "tractor", "crop", "person"]
LABELS = ["grazing", "walking", "resting", "eating", "drinking"]


def make_payload(schema_id: str, asset_id: str, disagree: bool = False) -> dict:
    r = _rng(asset_id, schema_id)
    flip = _rng(asset_id, "disagree")
    if schema_id == "bbox":
        n = r.randint(1, 4)
        boxes = [{"x": r.randint(0, 600), "y": r.randint(0, 400), "w": r.randint(40, 200),
                  "h": r.randint(40, 200), "cls": r.choice(CLASSES)} for _ in range(n)]
        if disagree:
            boxes = [dict(b, x=b["x"] + b["w"] + 20) for b in boxes]  # IoU 0 against the original
        return {"boxes": boxes}
    if schema_id == "classify":
        cls = r.choice(CLASSES)
        if disagree:
            cls = CLASSES[(CLASSES.index(cls) + 1 + flip.randint(0, 3)) % len(CLASSES)]
        return {"cls": cls}
    if schema_id == "segment":
        t, segs = 0, []
        for _ in range(r.randint(1, 4)):
            start = t + r.randint(0, 500)
            end = start + r.randint(500, 3000)
            segs.append({"start_ms": start, "end_ms": end, "label": r.choice(LABELS)})
            t = end
        if disagree:
            segs = [dict(s, start_ms=s["end_ms"] + 100, end_ms=s["end_ms"] + 100 + (s["end_ms"] - s["start_ms"]))
                    for s in segs]
        return {"segments": segs}
    if schema_id == "freeform":
        txt = f"note-{r.randint(0, 10**9)}"
        return {"text": txt + ("-different" if disagree else "")}
    raise ValueError(f"unknown schema_id {schema_id!r}")


# ---------------------------------------------------------------- latency histogram
_G = 1.05
_LOG_G = math.log(_G)


def hist_bucket(ms: float) -> int:
    return int(round(math.log(max(ms, 0.01)) / _LOG_G))


def hist_value(bucket: int) -> float:
    return _G ** bucket


def hist_percentile(hist: dict[int, int], q: float) -> float | None:
    total = sum(hist.values())
    if not total:
        return None
    target = q * total
    run = 0
    for b in sorted(hist):
        run += hist[b]
        if run >= target:
            return hist_value(b)
    return hist_value(max(hist))
