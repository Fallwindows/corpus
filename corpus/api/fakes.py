"""In-memory fakes of the service protocols, for HTTP-layer tests (and local demos without Postgres)."""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from corpus.api.app import Services
from corpus.common.errors import (IdempotencyConflict, InvalidPayload, InvalidState, LeaseExpired,
                                  LeaseMismatch, NotFound, TooManyLeases, WorkerNotAllowed)
from corpus.common.ids import dispute_ref, parse_task_ref, task_ref
from corpus.contracts.interfaces import (AssetView, ClaimRequest, CreateWorker, Decision,
                                         DisputeKind, DisputeView, Lease, ReviewRequest, ReviewResult,
                                         ResolveRequest, ResolveResult, SubmitRequest, SubmitResult,
                                         TaskKind, TaskState, WorkerStatus, WorkerStatusView)


def _h(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()


class _Faulty:
    """`fail_next = exc` makes the next service call raise it (any exception type)."""
    fail_next: BaseException | None = None

    def _maybe_fail(self) -> None:
        if self.fail_next is not None:
            e, self.fail_next = self.fail_next, None
            raise e


class FakeTaskEngine(_Faulty):
    def __init__(self) -> None:
        self.queue: list[Lease] = []
        self.leased: dict[str, tuple[UUID, Lease]] = {}
        self.idem: dict[tuple[UUID, str], tuple[str, Any]] = {}
        self.banned: set[UUID] = set()
        self.submitted: list[tuple[UUID, str, SubmitRequest]] = []
        self.released: list[tuple[UUID, str, int]] = []
        self.last_claim: tuple[UUID, ClaimRequest] | None = None

    def add_task(self, bucket: int = 5, kind: TaskKind = TaskKind.LABEL, project_id: UUID | None = None,
                 thumb: str | None = None, media: str | None = None,
                 label_under_review: dict | None = None) -> Lease:
        lease = Lease(
            task_ref=task_ref(bucket, uuid.uuid4()), kind=kind, project_id=project_id or uuid.UUID(int=1),
            lease_token=1, expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            asset=AssetView(asset_id=uuid.uuid4(), media_type="image", thumb_url=thumb, media_url=media,
                            width=640, height=480),
            schema_id="bbox", schema_version=1, label_under_review=label_under_review)
        self.queue.append(lease)
        return lease

    async def claim(self, worker_id: UUID, req: ClaimRequest) -> Lease | None:
        self._maybe_fail()
        self.last_claim = (worker_id, req)
        if worker_id in self.banned:
            raise WorkerNotAllowed("status does not allow claiming")
        if sum(1 for w, _ in self.leased.values() if w == worker_id) >= 3:
            raise TooManyLeases("max 3 active leases")
        if not self.queue:
            return None
        lease = self.queue.pop(0)
        self.leased[lease.task_ref] = (worker_id, lease)
        return lease

    def _check_lease(self, worker_id: UUID, ref: str, token: int) -> Lease:
        if ref not in self.leased:
            raise NotFound(f"task {ref}")
        owner, lease = self.leased[ref]
        if owner != worker_id or lease.lease_token != token:
            raise LeaseMismatch("lease mismatch")
        if lease.expires_at < datetime.now(timezone.utc):
            raise LeaseExpired("lease expired")
        return lease

    async def submit(self, worker_id: UUID, ref: str, idempotency_key: str,
                     req: SubmitRequest) -> tuple[SubmitResult, bool]:
        self._maybe_fail()
        rh = _h("submit", ref, req.model_dump(mode="json"))
        hit = self.idem.get((worker_id, idempotency_key))
        if hit:
            if hit[0] != rh:
                raise IdempotencyConflict("key reused with a different request")
            return hit[1], True
        if ref in self.leased and self.leased[ref][1].kind == TaskKind.REVIEW:
            raise InvalidState("not a label task")
        lease = self._check_lease(worker_id, ref, req.lease_token)
        if req.payload.get("invalid"):
            raise InvalidPayload("payload does not match schema")
        self.leased.pop(ref)
        res = SubmitResult(label_id=uuid.uuid4(), task_ref=lease.task_ref, next_state=TaskState.APPROVED)
        self.idem[(worker_id, idempotency_key)] = (rh, res)
        self.submitted.append((worker_id, ref, req))
        return res, False

    async def release(self, worker_id: UUID, ref: str, idempotency_key: str, lease_token: int) -> bool:
        self._maybe_fail()
        rh = _h("release", ref, {"lease_token": lease_token})
        hit = self.idem.get((worker_id, idempotency_key))
        if hit:
            if hit[0] != rh:
                raise IdempotencyConflict("key reused with a different request")
            return True
        lease = self._check_lease(worker_id, ref, lease_token)
        self.leased.pop(ref)
        self.queue.append(lease)
        self.released.append((worker_id, ref, lease_token))
        self.idem[(worker_id, idempotency_key)] = (rh, None)
        return False

    async def sweep_expired(self, shard_id: str, limit: int = 1000) -> int:
        return 0


class FakeReviewService(_Faulty):
    def __init__(self, engine: FakeTaskEngine) -> None:
        self.engine = engine
        self.idem: dict[tuple[UUID, str], tuple[str, ReviewResult]] = {}

    async def decide(self, reviewer_id: UUID, ref: str, idempotency_key: str,
                     req: ReviewRequest) -> tuple[ReviewResult, bool]:
        self._maybe_fail()
        rh = _h("decide", ref, req.model_dump(mode="json"))
        hit = self.idem.get((reviewer_id, idempotency_key))
        if hit:
            if hit[0] != rh:
                raise IdempotencyConflict("key reused with a different request")
            return hit[1], True
        lease = self.engine._check_lease(reviewer_id, ref, req.lease_token)
        if lease.kind not in (TaskKind.REVIEW, TaskKind.RECHECK):
            raise InvalidState("not a review task")
        self.engine.leased.pop(ref)
        bucket, _ = parse_task_ref(ref)
        parent = task_ref(bucket, uuid.uuid4())
        rejected = req.decision == Decision.REJECT
        res = ReviewResult(
            review_id=uuid.uuid4(), task_ref=ref, reviewed_task_ref=parent,
            reviewed_task_state=TaskState.DISPUTED if rejected else TaskState.APPROVED,
            dispute_ref=dispute_ref(bucket, uuid.uuid4()) if rejected else None)
        self.idem[(reviewer_id, idempotency_key)] = (rh, res)
        return res, False


class FakeAdminService(_Faulty):
    def __init__(self) -> None:
        self.disputes: dict[str, DisputeView] = {}
        self.idem: dict[tuple[UUID, str], tuple[str, ResolveResult]] = {}
        self.last_list: tuple[int, DisputeKind | None] | None = None

    def add_dispute(self, kind: DisputeKind = DisputeKind.REVIEW_REJECTED, bucket: int = 7) -> DisputeView:
        d = DisputeView(dispute_ref=dispute_ref(bucket, uuid.uuid4()), task_ref=task_ref(bucket, uuid.uuid4()),
                        kind=kind, asset_id=uuid.uuid4(), labeler_id=uuid.uuid4(),
                        created_at=datetime.now(timezone.utc), state="open")
        self.disputes[d.dispute_ref] = d
        return d

    async def resolve(self, admin_id: UUID, ref: str, idempotency_key: str,
                      req: ResolveRequest) -> tuple[ResolveResult, bool]:
        self._maybe_fail()
        rh = _h("resolve", ref, req.model_dump(mode="json"))
        hit = self.idem.get((admin_id, idempotency_key))
        if hit:
            if hit[0] != rh:
                raise IdempotencyConflict("key reused with a different request")
            return hit[1], True
        d = self.disputes.get(ref)
        if d is None:
            raise NotFound(f"dispute {ref}")
        if d.state != "open":
            raise InvalidState("dispute already resolved")
        self.disputes[ref] = d.model_copy(update={"state": "resolved"})
        state = TaskState.APPROVED if req.resolution == Decision.APPROVE else TaskState.REJECTED
        res = ResolveResult(dispute_ref=ref, task_ref=d.task_ref, task_state=state)
        self.idem[(admin_id, idempotency_key)] = (rh, res)
        return res, False

    async def list_open_disputes(self, limit: int = 50, kind: DisputeKind | None = None) -> list[DisputeView]:
        self._maybe_fail()
        self.last_list = (limit, kind)
        out = [d for d in self.disputes.values() if d.state == "open" and (kind is None or d.kind == kind)]
        return out[:limit]


class FakeLadder(_Faulty):
    def __init__(self) -> None:
        self.workers: dict[UUID, WorkerStatusView] = {}
        self.events: list[Any] = []

    async def handle_event(self, event) -> None:
        self.events.append(event)

    async def create_worker(self, req: CreateWorker) -> WorkerStatusView:
        self._maybe_fail()
        w = self.workers.get(req.worker_id)
        if w is None:
            w = WorkerStatusView(worker_id=req.worker_id, status=req.status, status_version=1,
                                 flagged=False, trial_passes=0, checks_passed=0, checks_failed=0)
            self.workers[req.worker_id] = w
        return w

    async def get_worker(self, worker_id: UUID) -> WorkerStatusView:
        self._maybe_fail()
        if worker_id not in self.workers:
            raise NotFound(f"worker {worker_id}")
        return self.workers[worker_id]

    async def run_sagas_once(self) -> int:
        return 0


class FakeRouter:
    async def shard_for_bucket(self, bucket: int) -> str:
        return f"shard-{bucket % 2}"


def make_fake_services() -> Services:
    engine = FakeTaskEngine()
    svc = Services(engine=engine, reviews=FakeReviewService(engine), admin=FakeAdminService(),
                   ladder=FakeLadder(), router=FakeRouter())

    async def routing_info() -> dict:
        return {"routing_version": 1, "shards": [{"shard_id": "shard-0", "state": "active", "buckets": 4096}],
                "migrations_in_flight": []}

    async def ready() -> bool:
        return True

    svc.routing_info = routing_info
    svc.ready = ready
    return svc
