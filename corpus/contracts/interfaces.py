"""Corpus code contract (FROZEN — changes only through the orchestrator).

Every module imports its shared types from here. Behaviour is specified in
docs/contracts/behavior.md; the data model in docs/contracts/schema.sql.
"""
from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Awaitable, Callable, Literal, Protocol, TypeVar, runtime_checkable

import asyncpg

T = TypeVar("T")
from uuid import UUID

from pydantic import BaseModel, Field

# --------------------------------------------------------------------------- enums


class TaskKind(StrEnum):
    LABEL = "label"
    DOUBLE_LABEL = "double_label"
    GOLD = "gold"
    REVIEW = "review"
    RECHECK = "recheck"


class TaskState(StrEnum):
    QUEUED = "queued"
    LEASED = "leased"
    SUBMITTED = "submitted"
    IN_REVIEW = "in_review"
    IN_CONSENSUS = "in_consensus"
    DISPUTED = "disputed"
    APPROVED = "approved"
    REJECTED = "rejected"
    RECHECK_PENDING = "recheck_pending"
    CANCELLED = "cancelled"


class WorkerStatus(StrEnum):
    TRIAL = "trial"
    TRIAL_FAILED = "trial_failed"
    STANDARD = "standard"
    PROBATION = "probation"
    FLAGGED = "flagged"
    REVIEWER = "reviewer"
    CUT_OFF = "cut_off"


class Role(StrEnum):
    LABELER = "labeler"
    REVIEWER = "reviewer"


class Decision(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"


class DisputeKind(StrEnum):
    CONSENSUS_DISAGREEMENT = "consensus_disagreement"
    REVIEW_REJECTED = "review_rejected"
    RECHECK_FAILED = "recheck_failed"
    GOLD_FAILED = "gold_failed"


# --------------------------------------------------------------------------- API models


class ClaimRequest(BaseModel):
    project_id: UUID
    role: Role = Role.LABELER


class AssetView(BaseModel):
    asset_id: UUID
    media_type: str
    # Short-lived signed URLs (LocalStack presigned locally; CloudFront signed in AWS).
    thumb_url: str | None = None
    media_url: str | None = None
    width: int | None = None
    height: int | None = None
    duration_ms: int | None = None


class Lease(BaseModel):
    task_ref: str
    kind: TaskKind
    project_id: UUID
    lease_token: int
    expires_at: datetime
    asset: AssetView
    schema_id: str
    schema_version: int
    # Only for review/recheck: the label under review (labeler identity NOT revealed).
    label_under_review: dict[str, Any] | None = None


class SubmitRequest(BaseModel):
    lease_token: int
    schema_id: str
    schema_version: int
    payload: dict[str, Any]


class SubmitResult(BaseModel):
    label_id: UUID
    task_ref: str
    next_state: TaskState  # state of the submitted task after the transaction


class ReviewRequest(BaseModel):
    lease_token: int
    decision: Decision
    reason: str | None = Field(default=None, max_length=2000)


class ReviewResult(BaseModel):
    review_id: UUID
    task_ref: str              # the review task
    reviewed_task_ref: str
    reviewed_task_state: TaskState
    dispute_ref: str | None = None


class ResolveRequest(BaseModel):
    resolution: Decision
    note: str | None = Field(default=None, max_length=4000)


class ResolveResult(BaseModel):
    dispute_ref: str
    task_ref: str
    task_state: TaskState


class DisputeView(BaseModel):
    dispute_ref: str
    task_ref: str
    kind: DisputeKind
    asset_id: UUID
    labeler_id: UUID | None = None
    created_at: datetime
    state: Literal["open", "resolved"]


class WorkerStatusView(BaseModel):
    worker_id: UUID
    status: WorkerStatus
    status_version: int
    flagged: bool
    trial_passes: int
    checks_passed: int
    checks_failed: int


class CreateWorker(BaseModel):
    worker_id: UUID
    display_name: str
    country: Literal["US", "MX", "CO", "OTHER"] = "US"
    status: WorkerStatus = WorkerStatus.TRIAL  # tests/stress may seed other statuses


class EventEnvelope(BaseModel):
    event_id: UUID
    event_type: str
    occurred_at: datetime
    shard_id: str
    bucket: int
    aggregate_id: UUID
    schema_version: int = 1
    payload: dict[str, Any]


class ProjectConfig(BaseModel):
    project_id: UUID
    name: str
    schema_id: str
    schema_version: int
    double_label_rate: float = 0.10
    spot_check_rate: float = 0.10
    trial_size: int = 100
    comparer: str = "bbox_iou"
    comparer_params: dict[str, Any] = Field(default_factory=dict)
    lease_seconds: int = 600


class CachedStatus(BaseModel):
    status: WorkerStatus
    status_version: int
    flagged: bool = False


# --------------------------------------------------------------------------- protocols


@runtime_checkable
class Router(Protocol):
    """corpus/core/routing — bucket → shard, claim ordering, WRONG_SHARD retry."""

    async def shard_for_bucket(self, bucket: int) -> str: ...
    async def claim_order(self) -> list[str]:
        """Active shard ids, least loaded first."""
    async def refresh(self, force: bool = False) -> int:
        """Reload the map if routing_version changed; returns the version."""
    def record_latency(self, shard_id: str, seconds: float, ok: bool) -> None: ...
    async def with_bucket(self, bucket: int, fn: "Callable[[asyncpg.Pool, str], Awaitable[T]]") -> "T":
        """Resolve bucket → (pool, shard_id), call fn(pool, shard_id); on WrongShard refresh the
        map and retry (WRONG_SHARD_MAX_RETRIES, 20–200 ms jitter). The ONLY way modules run
        bucket-scoped work. Shard unreachable → Unavailable."""


@runtime_checkable
class StatusCache(Protocol):
    async def get(self, worker_id: UUID) -> CachedStatus: ...
    async def invalidate(self, worker_id: UUID) -> None: ...


@runtime_checkable
class Comparer(Protocol):
    """corpus/core/consensus — pure, deterministic. Returns (score in [0,1], agreed)."""

    name: str

    def compare(self, a: dict[str, Any], b: dict[str, Any], params: dict[str, Any]) -> tuple[float, bool]: ...


@runtime_checkable
class TaskEngine(Protocol):
    """corpus/core/tasks — claim / submit / release (behavior.md §3, §4)."""

    async def claim(self, worker_id: UUID, req: ClaimRequest) -> Lease | None: ...
    async def submit(self, worker_id: UUID, task_ref: str, idempotency_key: str,
                     req: SubmitRequest) -> tuple[SubmitResult, bool]:
        """Returns (result, replayed)."""
    async def release(self, worker_id: UUID, task_ref: str, idempotency_key: str,
                      lease_token: int) -> bool:
        """Returns True if this was an idempotent replay (API sets Idempotent-Replay: true)."""
    async def sweep_expired(self, shard_id: str, limit: int = 1000) -> int:
        """Return expired leases to queued (emits LeaseExpired). Returns count."""


@runtime_checkable
class ReviewService(Protocol):
    """corpus/core/review — behavior.md §5."""

    async def decide(self, reviewer_id: UUID, task_ref: str, idempotency_key: str,
                     req: ReviewRequest) -> tuple[ReviewResult, bool]: ...


@runtime_checkable
class AdminService(Protocol):
    """corpus/core/review (admin part) — behavior.md §6."""

    async def resolve(self, admin_id: UUID, dispute_ref: str, idempotency_key: str,
                      req: ResolveRequest) -> tuple[ResolveResult, bool]: ...
    async def list_open_disputes(self, limit: int = 50, kind: DisputeKind | None = None) -> list[DisputeView]: ...


@runtime_checkable
class Ladder(Protocol):
    """corpus/identity — behavior.md §2, §7. Consumes events; owns worker status."""

    async def handle_event(self, event: EventEnvelope) -> None: ...
    async def create_worker(self, req: CreateWorker) -> WorkerStatusView: ...
    async def get_worker(self, worker_id: UUID) -> WorkerStatusView: ...
    async def run_sagas_once(self) -> int:
        """Advance every runnable saga one step; returns steps taken."""


@runtime_checkable
class EventPublisher(Protocol):
    async def publish(self, event: EventEnvelope) -> None: ...


@runtime_checkable
class Provisioner(Protocol):
    """corpus/rebalancer — creates a new empty shard with the schema applied."""

    async def provision(self, shard_id: str) -> str:
        """Returns the DSN of the new, schema-applied, empty shard."""


@runtime_checkable
class Rebalancer(Protocol):
    async def tick(self) -> None:
        """One policy evaluation + progress on in-flight migrations."""
    async def move_bucket(self, bucket: int, target_shard: str) -> None:
        """Run (or resume) the full migration saga for one bucket."""
