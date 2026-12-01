"""Dev-only fake Corpus API for the labeler web app (in-memory, no Postgres/Redis/S3).

    PYTHONPATH=<repo> <repo>/.venv/bin/python web/labeler/dev/fake_api.py   # 127.0.0.1:16810

Wraps corpus.api.app.create_app with the in-memory fakes from corpus/api/fakes.py, subclassed here
(corpus/ is not edited) so claims behave like the real engine for the UI:
  * claim pool by status/role (behavior.md §2/§3): trial -> gold, reviewer+role=reviewer -> review,
    trial_failed/cut_off -> 403, otherwise label; project_id must match.
  * the lease's expires_at / lease_token are stamped at claim time (the stock fake stamps at seed time).
  * unknown worker ids are auto-enrolled as `trial` (the real API has no self-enrolment route).
  * submit/decide take effect on the fake ladder (trial_passes / checks_passed) so the home screen moves.

Dev-only routes (NOT part of the contract, used by the e2e test):
  POST /dev/reset                 re-seed everything
  POST /dev/fail-next?op=submit&n=1   make the next n submit|decide|claim calls return 503 UNAVAILABLE
  GET  /dev/submissions           every submit/decide received: worker, key, task_ref, replay flag
  POST /dev/lease-ttl?seconds=30  lease length for subsequent claims (default 600)
  GET  /dev/media/{name}.svg      generated placeholder media (stands in for signed CloudFront URLs)
  GET  /dev/media/sample.webm     3 s test video (dev/sample.webm, generated with ffmpeg testsrc2)

Never point this at, or run it on, the real stack's ports (coexistence.md): it binds 127.0.0.1:16810.
"""
from __future__ import annotations

import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import Request, Response  # noqa: E402

from corpus.api.app import Services, create_app  # noqa: E402
from corpus.api.fakes import (FakeAdminService, FakeLadder, FakeReviewService,  # noqa: E402
                              FakeRouter, FakeTaskEngine)
from corpus.common.config import Settings  # noqa: E402
from corpus.common.errors import Unavailable, WorkerNotAllowed  # noqa: E402
from corpus.common.ids import task_ref  # noqa: E402
from corpus.contracts.interfaces import (AssetView, ClaimRequest, CreateWorker, Decision,  # noqa: E402
                                         Lease, ReviewRequest, Role, SubmitRequest, TaskKind,
                                         WorkerStatus, WorkerStatusView)

HOST, PORT = "127.0.0.1", int(os.environ.get("FAKE_API_PORT", "16810"))
PROJECT = UUID("00000000-0000-4000-8000-000000000001")

# Fixed dev workers (shown on the dev sign-in screen).
WORKERS: dict[str, tuple[WorkerStatus, dict]] = {
    "11111111-1111-4111-8111-111111111111": (WorkerStatus.TRIAL, {"trial_passes": 37}),
    "22222222-2222-4222-8222-222222222222": (WorkerStatus.STANDARD, {"checks_passed": 54, "checks_failed": 1}),
    "33333333-3333-4333-8333-333333333333": (WorkerStatus.REVIEWER, {"checks_passed": 412, "checks_failed": 2}),
    "44444444-4444-4444-8444-444444444444": (WorkerStatus.PROBATION, {"checks_passed": 80, "checks_failed": 1}),
    "55555555-5555-4555-8555-555555555555": (WorkerStatus.FLAGGED, {"checks_passed": 90, "checks_failed": 1}),
    "66666666-6666-4666-8666-666666666666": (WorkerStatus.CUT_OFF, {"checks_passed": 40, "checks_failed": 3}),
    "77777777-7777-4777-8777-777777777777": (WorkerStatus.TRIAL_FAILED, {"trial_passes": 12}),
}

POOL_KINDS = {
    "gold": {TaskKind.GOLD},
    "label": {TaskKind.LABEL, TaskKind.DOUBLE_LABEL},
    "review": {TaskKind.REVIEW, TaskKind.RECHECK},
}


def _pool(status: WorkerStatus, role: Role) -> str:
    if status in (WorkerStatus.TRIAL_FAILED, WorkerStatus.CUT_OFF):
        raise WorkerNotAllowed(f"worker status {status} may not claim")
    if role == Role.REVIEWER:
        if status != WorkerStatus.REVIEWER:
            raise WorkerNotAllowed("only reviewers may claim review/recheck tasks")
        return "review"
    return "gold" if status == WorkerStatus.TRIAL else "label"


class DevLadder(FakeLadder):
    async def get_worker(self, worker_id: UUID) -> WorkerStatusView:
        if worker_id not in self.workers:   # dev auto-enrol (API gap: no self-enrolment route)
            await self.create_worker(CreateWorker(worker_id=worker_id, display_name="dev"))
        return await super().get_worker(worker_id)

    def bump(self, worker_id: UUID, field: str) -> None:
        w = self.workers.get(worker_id)
        if w is not None:
            self.workers[worker_id] = w.model_copy(update={field: getattr(w, field) + 1})


class DevEngine(FakeTaskEngine):
    def __init__(self, ladder: DevLadder, state: "DevState") -> None:
        super().__init__()
        self.ladder = ladder
        self.state = state
        self.version = 0

    async def claim(self, worker_id: UUID, req: ClaimRequest) -> Lease | None:
        self.state.maybe_fail("claim")
        status = (await self.ladder.get_worker(worker_id)).status
        kinds = POOL_KINDS[_pool(status, req.role)]
        mine = [r for r, (w, _) in self.leased.items() if w == worker_id]
        if len(mine) >= 3:
            from corpus.common.errors import TooManyLeases
            raise TooManyLeases("max 3 active leases")
        for i, lease in enumerate(self.queue):
            if lease.kind in kinds and lease.project_id == req.project_id:
                self.queue.pop(i)
                self.version += 1
                lease = lease.model_copy(update={
                    "lease_token": self.version,
                    "expires_at": datetime.now(timezone.utc) + timedelta(seconds=self.state.lease_ttl)})
                self.leased[lease.task_ref] = (worker_id, lease)
                return lease
        return None

    async def submit(self, worker_id, ref, idempotency_key, req: SubmitRequest):
        self.state.maybe_fail("submit")
        kind = self.leased[ref][1].kind if ref in self.leased else None
        res, replayed = await super().submit(worker_id, ref, idempotency_key, req)
        self.state.log.append({"op": "submit", "worker_id": str(worker_id), "key": idempotency_key,
                               "task_ref": ref, "replayed": replayed, "payload": req.payload})
        if not replayed:
            self.ladder.bump(worker_id, "trial_passes" if kind == TaskKind.GOLD else "checks_passed")
        return res, replayed


class DevReviews(FakeReviewService):
    def __init__(self, engine: DevEngine) -> None:
        super().__init__(engine)

    async def decide(self, reviewer_id, ref, idempotency_key, req: ReviewRequest):
        self.engine.state.maybe_fail("decide")
        res, replayed = await super().decide(reviewer_id, ref, idempotency_key, req)
        self.engine.state.log.append({"op": "decide", "worker_id": str(reviewer_id), "key": idempotency_key,
                                      "task_ref": ref, "replayed": replayed,
                                      "decision": req.decision.value, "reason": req.reason})
        return res, replayed


class DevState:
    def __init__(self) -> None:
        self.fail: dict[str, int] = {}
        self.log: list[dict] = []
        self.lease_ttl = 600

    def maybe_fail(self, op: str) -> None:
        if self.fail.get(op, 0) > 0:
            self.fail[op] -= 1
            raise Unavailable(f"dev: injected 503 on {op}")


def _asset(media_type: str = "image", n: int = 0, with_media: bool = True) -> AssetView:
    w, h = (1280, 720) if media_type == "video" else ((1024, 768) if n % 2 else (800, 600))
    base = f"http://{HOST}:{PORT}/dev/media"
    url = None
    if with_media:
        url = f"{base}/sample.webm" if media_type == "video" else f"{base}/{media_type}-{n}.svg"
    return AssetView(asset_id=uuid.uuid4(), media_type=media_type, thumb_url=url, media_url=url,
                     width=w, height=h, duration_ms=12_000 if media_type == "video" else None)


def seed(engine: DevEngine, ladder: DevLadder) -> None:
    engine.queue.clear()
    engine.leased.clear()
    engine.idem.clear()
    ladder.workers.clear()
    for wid, (status, counts) in WORKERS.items():
        ladder.workers[UUID(wid)] = WorkerStatusView(
            worker_id=UUID(wid), status=status, status_version=1, flagged=status == WorkerStatus.FLAGGED,
            trial_passes=counts.get("trial_passes", 0), checks_passed=counts.get("checks_passed", 0),
            checks_failed=counts.get("checks_failed", 0))

    def add(kind: TaskKind, n: int, media: str = "image", with_media: bool = True,
            review: dict | None = None) -> None:
        engine.queue.append(Lease(
            task_ref=task_ref(n % 4096, uuid.uuid4()), kind=kind, project_id=PROJECT, lease_token=0,
            expires_at=datetime.now(timezone.utc), asset=_asset(media, n, with_media),
            schema_id="bbox", schema_version=1, label_under_review=review))

    for i in range(40):
        add(TaskKind.LABEL, i, with_media=i % 3 != 2)       # every third: media missing (placeholder)
        if i % 10 == 5:
            add(TaskKind.LABEL, 100 + i, media="video", with_media=i in (5, 25))   # 2 playable, 2 missing
    for i in range(40):
        add(TaskKind.GOLD, 200 + i, with_media=i % 2 == 0)
    for i in range(20):
        add(TaskKind.REVIEW if i % 4 else TaskKind.RECHECK, 300 + i, with_media=i % 3 != 2, review={
            "boxes": [{"x": 120 + 10 * i, "y": 90, "w": 220, "h": 160, "cls": "cow"},
                      {"x": 430, "y": 260 + 5 * i, "w": 140, "h": 120, "cls": "calf"}]})


PALETTE = ["#6b8f4e", "#a3884f", "#4f7a8f", "#8f6b4f", "#5d8f6b"]


def media_svg(name: str) -> str:
    n = sum(map(ord, name))
    w, h = (1024, 768) if name.endswith(("1", "3", "5", "7", "9")) else (800, 600)
    sky, ground = PALETTE[n % 5], PALETTE[(n + 2) % 5]
    blobs = "".join(
        f'<ellipse cx="{(n * (k + 3) * 37) % (w - 120) + 60}" cy="{h * 0.55 + (n * (k + 1) * 13) % (h * 0.35)}" '
        f'rx="{40 + (n * k) % 50}" ry="{25 + (n * k) % 30}" fill="#2f2a24" opacity="0.8"/>'
        for k in range(1, 5))
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">'
            f'<rect width="{w}" height="{h * 0.5}" fill="{sky}"/><rect y="{h * 0.5}" width="{w}" '
            f'height="{h * 0.5}" fill="{ground}"/>{blobs}<text x="16" y="36" font-family="sans-serif" '
            f'font-size="24" fill="#fff">dev media {name}</text></svg>')


def build():
    state = DevState()
    ladder = DevLadder()
    engine = DevEngine(ladder, state)
    svc = Services(engine=engine, reviews=DevReviews(engine), admin=FakeAdminService(), ladder=ladder,
                   router=FakeRouter())

    async def ready() -> bool:
        return True
    svc.ready = ready
    seed(engine, ladder)
    app = create_app(Settings(resource_prefix="dev"), services=svc)

    @app.post("/dev/reset")
    async def reset():
        state.fail.clear()
        state.log.clear()
        state.lease_ttl = 600
        seed(engine, ladder)
        return {"ok": True}

    @app.post("/dev/fail-next")
    async def fail_next(op: str = "submit", n: int = 1):
        state.fail[op] = n
        return {"op": op, "n": n}

    @app.post("/dev/lease-ttl")
    async def lease_ttl(seconds: int = 600):
        state.lease_ttl = seconds
        return {"seconds": seconds}

    @app.get("/dev/submissions")
    async def submissions():
        return state.log

    @app.get("/dev/media/sample.webm")
    async def sample_video():
        return Response((Path(__file__).parent / "sample.webm").read_bytes(), media_type="video/webm",
                        headers={"Cache-Control": "private, max-age=300"})

    @app.get("/dev/media/{name}.svg")
    async def media(name: str, request: Request):
        return Response(media_svg(name), media_type="image/svg+xml",
                        headers={"Cache-Control": "private, max-age=300"})

    return app


app = build()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")
