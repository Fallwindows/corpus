"""In-memory Corpus API for developing/testing the admin dashboard. NEVER touches the real stack.

    <repo>/.venv/bin/python web/admin/dev/fake_api.py --port 16814

Uses corpus.api.app.create_app with corpus.api.fakes (same HTTP layer, in-memory services).
Seeds disputes of every kind and workers in every status. Dev-only routes (not in openapi.yaml):
  POST /__dev/reset                 reseed
  POST /__dev/fail_next {"n": 2}    next n resolve calls answer 503 + Retry-After: 1
"""
from __future__ import annotations

import argparse
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))

import uvicorn  # noqa: E402
from fastapi import Request  # noqa: E402

from corpus.api.app import create_app  # noqa: E402
from corpus.api.fakes import make_fake_services  # noqa: E402
from corpus.common.config import Settings  # noqa: E402
from corpus.common.errors import Unavailable  # noqa: E402
from corpus.common.ids import dispute_ref, task_ref  # noqa: E402
from corpus.contracts.interfaces import DisputeKind, DisputeView, WorkerStatus, WorkerStatusView  # noqa: E402

K = DisputeKind
S = WorkerStatus

# (status, flagged, trial_passes, passed, failed)
WORKERS = [
    (S.TRIAL, False, 37, 0, 0),
    (S.TRIAL_FAILED, False, 12, 0, 1),
    (S.STANDARD, False, 100, 143, 2),
    (S.STANDARD, False, 100, 96, 1),
    (S.PROBATION, False, 100, 58, 3),
    (S.FLAGGED, True, 100, 211, 6),
    (S.REVIEWER, False, 100, 912, 4),
    (S.CUT_OFF, True, 100, 74, 9),
]

# (kind, labeler index, age in minutes)
DISPUTES = [
    (K.CONSENSUS_DISAGREEMENT, 2, 60 * 52), (K.REVIEW_REJECTED, 4, 60 * 30), (K.RECHECK_FAILED, 7, 60 * 27),
    (K.GOLD_FAILED, 1, 60 * 20), (K.REVIEW_REJECTED, 5, 60 * 9 + 14), (K.CONSENSUS_DISAGREEMENT, 3, 60 * 6),
    (K.RECHECK_FAILED, 7, 60 * 4 + 40), (K.REVIEW_REJECTED, 4, 190), (K.GOLD_FAILED, 0, 95),
    (K.CONSENSUS_DISAGREEMENT, 6, 44), (K.REVIEW_REJECTED, 5, 21), (K.RECHECK_FAILED, 7, 8),
    (K.CONSENSUS_DISAGREEMENT, 2, 3), (K.GOLD_FAILED, 1, 1),
]


def seed(svc) -> None:
    now = datetime.now(timezone.utc)
    ladder, admin = svc.ladder, svc.admin
    ladder.workers.clear()
    admin.disputes.clear()
    admin.idem.clear()
    ids = []
    for i, (st, flagged, tp, ok, bad) in enumerate(WORKERS):
        wid = uuid.UUID(int=0xA11CE000 + i)
        ids.append(wid)
        ladder.workers[wid] = WorkerStatusView(worker_id=wid, status=st, status_version=1 + i, flagged=flagged,
                                               trial_passes=tp, checks_passed=ok, checks_failed=bad)
    for n, (kind, who, mins) in enumerate(DISPUTES):
        bucket = (n * 37) % 4096
        d = DisputeView(dispute_ref=dispute_ref(bucket, uuid.UUID(int=0xD15 + n)),
                        task_ref=task_ref(bucket, uuid.UUID(int=0x7A5 + n)), kind=kind,
                        asset_id=uuid.UUID(int=0xA55E7 + n), labeler_id=ids[who],
                        created_at=now - timedelta(minutes=mins), state="open")
        admin.disputes[d.dispute_ref] = d


def build():
    svc = make_fake_services()
    seed(svc)
    state = {"fail": 0}

    async def routing_info() -> dict:
        counts = [1100, 1024, 1024, 948]
        return {
            "routing_version": 7,
            "shards": [{"shard_id": f"shard-{i}", "state": "active" if i < 3 else "draining", "buckets": c}
                       for i, c in enumerate(counts)],
            "migrations_in_flight": [{"migration_id": str(uuid.UUID(int=0xBEEF)), "bucket": 3071,
                                      "source_shard": "shard-3", "target_shard": "shard-0", "phase": "copying"}],
        }

    svc.routing_info = routing_info

    real_resolve = svc.admin.resolve

    async def flaky_resolve(*a, **kw):
        if state["fail"] > 0:
            state["fail"] -= 1
            raise Unavailable("shard down (injected)")
        return await real_resolve(*a, **kw)

    svc.admin.resolve = flaky_resolve  # type: ignore[method-assign]

    app = create_app(Settings(resource_prefix="adminfake"), services=svc)

    @app.post("/__dev/reset")
    async def reset():
        seed(svc)
        state["fail"] = 0
        return {"ok": True}

    @app.post("/__dev/fail_next")
    async def fail_next(request: Request):
        body = await request.json()
        state["fail"] = int(body.get("n", 1))
        return {"fail": state["fail"]}

    return app


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=16814)
    a = p.parse_args()
    if a.port not in (16814,):
        raise SystemExit("fake API must use port 16814 (coexistence.md / task allocation)")
    uvicorn.run(build(), host="127.0.0.1", port=a.port, log_level="warning")
