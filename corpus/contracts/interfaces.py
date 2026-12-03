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

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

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


class ReviewDecision(StrEnum):
    """A reviewer's call (decisions.md #52). `fix` carries a corrected payload; the comparer
    decides whether it is minor (approve path) or major (reject path)."""
    APPROVE = "approve"
    REJECT = "reject"
    FIX = "fix"


class Resolution(StrEnum):
    """An admin's resolution of a dispute (decisions.md #53). `accept_correction` approves the
    task with the reviewer's correction (only on disputes that carry one)."""
    APPROVE = "approve"
    REJECT = "reject"
    ACCEPT_CORRECTION = "accept_correction"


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
    # Phone-sized image (`work/{sha}.webp`, 1280 px long side); the original when an asset has no
    # work rendition (decisions.md #55). Same pixel space as the original: boxes stay in original
    # pixels (width/height below).
    work_url: str | None = None
    width: int | None = None
    height: int | None = None
    duration_ms: int | None = None


class ProjectClass(BaseModel):
    """One class of a project (decisions.md #42). `id` is what payloads carry (bbox/classify `cls`,
    classify@2 `tags`, segment `label`); the labels are display names; color is "#rrggbb"."""
    id: str = Field(min_length=1, max_length=200)
    label_en: str = Field(min_length=1, max_length=200)
    label_es: str = Field(min_length=1, max_length=200)
    color: str = Field(pattern=r"^#[0-9a-fA-F]{6}$")


class ClassExamples(BaseModel):
    """Per-class example crops: S3 keys in `projects.class_examples`, presigned URLs in a lease."""
    positive: list[str] = Field(default_factory=list, max_length=3)
    negative: list[str] = Field(default_factory=list, max_length=3)


class ProjectBrief(BaseModel):
    """What a labeler/reviewer screen needs about the project, sent with every lease."""
    name: str = ""
    classes: list[ProjectClass] = Field(default_factory=list)
    instructions_md: str = ""
    multi_label: bool = False
    config_version: int = 1
    class_examples: dict[str, ClassExamples] = Field(default_factory=dict)
    # False for single-choice classification (classify@1): the reviewer screen offers approve and
    # reject only, and a reject names the correct class (decisions.md #47).
    fix_allowed: bool = True


class Lease(BaseModel):
    task_ref: str
    kind: TaskKind
    project_id: UUID
    lease_token: int
    expires_at: datetime
    asset: AssetView
    schema_id: str
    schema_version: int
    # Only for review/recheck: the label under review (labeler identity NOT revealed). Always a JSON
    # object (decoded if a driver handed back the jsonb text).
    label_under_review: dict[str, Any] | None = None
    # Always filled by the task engine (decisions.md #46); the default only keeps older
    # constructors (dev fakes) valid.
    project: ProjectBrief = Field(default_factory=ProjectBrief)

    @field_validator("label_under_review", mode="before")
    @classmethod
    def _decode_label(cls, v: Any) -> Any:
        if isinstance(v, (str, bytes)):
            import json
            v = json.loads(v)
        return v


SkipReason = Literal["cant_see", "not_sure", "image_broken", "other"]


class ReleaseRequest(BaseModel):
    """POST /v1/tasks/{ref}/release. `skip: true` also excludes the worker from the task for good
    (decisions.md #74); `reason` is only meaningful with skip (default `other`)."""
    lease_token: int
    skip: bool = False
    reason: SkipReason | None = None


class SubmitRequest(BaseModel):
    lease_token: int
    schema_id: str
    schema_version: int
    payload: dict[str, Any]


class SubmitResult(BaseModel):
    label_id: UUID
    task_ref: str
    next_state: TaskState  # state of the submitted task after the transaction
    # true: the lease had expired but nobody else took the task, so the work still counted
    # (late submit, decisions.md #72). Always present; false for a normal submit.
    late: bool = False


class ReviewRequest(BaseModel):
    lease_token: int
    decision: ReviewDecision
    reason: str | None = Field(default=None, max_length=2000)
    # Required for `fix`; on a single-choice classification project (fix_allowed false) a `reject`
    # carries the correct class here instead (decisions.md #47, #52). Never sent with `approve`.
    corrected_payload: dict[str, Any] | None = None


class PreviewFixRequest(BaseModel):
    lease_token: int
    corrected_payload: dict[str, Any]


class PreviewFixResult(BaseModel):
    severity: Literal["minor", "major"]
    score: float


class ReviewResult(BaseModel):
    review_id: UUID
    task_ref: str              # the review task
    reviewed_task_ref: str
    reviewed_task_state: TaskState
    dispute_ref: str | None = None
    # For a fix (or a classify@1 reject naming the correct class): the stored correction and,
    # for a fix, how it was scored. None otherwise.
    correction_id: UUID | None = None
    severity: Literal["minor", "major"] | None = None
    score: float | None = None


class ResolveRequest(BaseModel):
    resolution: Resolution
    note: str | None = Field(default=None, max_length=4000)
    # Correction 3 (decisions.md #54): only with resolution `approve` on a `gold_failed` dispute.
    # The worker's gold fail is voided (counted as a pass) and the gold asset is flagged.
    gold_wrong: bool = False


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
    # Added by the Rapid Resolve step (decisions.md #57): filled by the open list (card_ref,
    # project_id) and by the resolved list / dispute detail (the rest); None otherwise.
    project_id: UUID | None = None
    card_ref: str | None = None
    resolution: Resolution | None = None
    resolved_by: UUID | None = None
    resolved_at: datetime | None = None
    resolution_note: str | None = None
    choice: str | None = None
    mode: Literal["rapid", "detail", "bulk"] | None = None


# --------------------------------------------------------------------------- Rapid Resolve models
# decisions.md #57-#66; docs/contracts/openapi.yaml; examples: docs/contracts/decisions-examples.json


class CardType(StrEnum):
    DISAGREEMENT = "disagreement"
    REVIEW_REJECT = "review_reject"
    MAJOR_FIX = "major_fix"
    RECHECK_FAIL = "recheck_fail"
    GOLD_FAIL = "gold_fail"


class DecisionChoice(StrEnum):
    A_RIGHT = "a_right"
    B_RIGHT = "b_right"
    BOTH_FINE = "both_fine"
    BOTH_WRONG = "both_wrong"          # disagreement, major_fix
    UPHOLD = "uphold"                  # review_reject, recheck_fail
    OVERTURN = "overturn"              # review_reject, recheck_fail
    USE_CORRECTION = "use_correction"  # major_fix (= resolution accept_correction)
    KEEP_ORIGINAL = "keep_original"    # major_fix (= approve)
    FAIL_STANDS = "fail_stands"        # gold_fail
    PASS_THEM = "pass_them"            # gold_fail
    GOLD_WRONG = "gold_wrong"          # gold_fail (approve + gold_wrong)


class MatchPair(BaseModel):
    a: int                 # index into side A's item list, in the ORDER THE PAYLOAD GAVE IT
    b: int
    score: float           # IoU / overlap of the pair
    ok: bool               # score >= the comparer's threshold (the pair counts as agreed)


class ClassMismatch(BaseModel):
    a: int
    b: int
    a_cls: str
    b_cls: str
    score: float           # IoU / overlap of the two items (they overlap but name different classes)


class TagDiff(BaseModel):
    common: list[str] = []
    only_a: list[str] = []
    only_b: list[str] = []


class MatchDetail(BaseModel):
    """`Comparer.explain(a, b, params)`: the picture behind `compare()`; computed by the same
    matching code, so `score` and `agreed` are exactly what `compare()` returns (decisions.md #58)."""
    comparer: str
    version: int
    kind: Literal["boxes", "segments", "tags", "class", "text"]
    score: float
    agreed: bool
    threshold: float | None = None
    threshold_name: str | None = None
    matched: list[MatchPair] = []           # same-class pairs, best first
    class_mismatches: list[ClassMismatch] = []
    unmatched_a: list[int] = []
    unmatched_b: list[int] = []
    tags: TagDiff | None = None             # tags_jaccard only


class CardChoice(BaseModel):
    id: DecisionChoice
    key: str               # the keyboard key printed on the button (1 2 3 4 / R A C G)
    label: str
    requires_note: bool = False


class LabelerCard(BaseModel):
    """Who made a label. Identity: admin-only (every decisions route is admin-only)."""
    worker_id: UUID
    display_name: str
    status: WorkerStatus
    flagged: bool = False
    agreement_rate: float | None = None     # checks_passed / (checks_passed + checks_failed)
    checks_passed: int = 0
    checks_failed: int = 0
    open_disputes: int = 0
    fails_this_week: int = 0                # check_fail + recheck_fail + gold_fail, last 7 days


class ReviewerCard(BaseModel):
    worker_id: UUID
    display_name: str
    calls: int = 0
    upheld: int = 0
    overturned: int = 0
    upheld_rate: float | None = None
    last100_calls: int = 0
    last100_upheld_rate: float | None = None
    below_threshold: bool = False           # last100_upheld_rate < 0.85 over >= 20 calls (see #63)


class CardLabel(BaseModel):
    slot: Literal["A", "B", "original", "correction", "answer", "gold"]
    payload: dict[str, Any]                 # bbox {boxes}, classify {cls}|{tags}, ...
    schema_id: str
    schema_version: int
    label_id: UUID | None = None            # None for the gold answer
    task_ref: str | None = None
    dispute_ref: str | None = None          # the dispute behind this label (A/B/original/answer)
    created_at: datetime | None = None
    worker: LabelerCard | None = None       # the labeler (A, B, original, answer); None otherwise
    reviewer: ReviewerCard | None = None    # on the correction: who proposed it


class CardAsset(BaseModel):
    asset_id: UUID
    media_type: str
    width: int | None = None
    height: int | None = None
    image_url: str | None = None            # presigned GET, TTL 15 min (work rendition, else original)
    image_expires_at: datetime | None = None


class CardProject(BaseModel):
    project_id: UUID
    name: str
    schema_id: str
    schema_version: int
    classes: list[ProjectClass] = []
    instructions_md: str = ""
    multi_label: bool = False
    comparer: str = ""


class CardReview(BaseModel):
    review_id: UUID
    reviewer: ReviewerCard | None = None
    decision: ReviewDecision
    outcome: Literal["approve", "reject"] | None = None
    reason: str | None = None               # the reviewer's reason (chips joined + note)
    correction_id: UUID | None = None
    is_recheck: bool = False
    created_at: datetime


class CardComparison(BaseModel):
    between: tuple[str, str]                # the two label slots, e.g. ["A", "B"] or ["original", "correction"]
    detail: MatchDetail


class Suggestion(BaseModel):
    choice: DecisionChoice
    reason: str


class CardResolution(BaseModel):
    """Present on a resolved card (dispute detail page); never on audit cards."""
    choice: str | None = None
    resolved_by: UUID | None = None
    resolutions: dict[str, Resolution]      # dispute_ref -> resolution
    note: str | None = None
    reasons: list[str] = []
    mode: Literal["rapid", "detail", "bulk"] | None = None
    resolved_at: datetime | None = None


class DecisionCard(BaseModel):
    card_ref: str                           # "c" + bucket(3 hex) + 32 hex; the same card keeps one ref
    card_type: CardType
    state: Literal["open", "resolved"] = "open"
    project: CardProject
    created_at: datetime
    dispute_refs: list[str]
    asset: CardAsset
    labels: list[CardLabel]
    comparison: CardComparison | None = None
    score: float | None = None              # comparer score (pair score / gold score / correction score)
    review: CardReview | None = None
    suggestion: Suggestion | None = None
    choices: list[CardChoice]
    class_pairs: list[str] = []             # sorted "calf:cow" pairs of the class mismatches
    audit: bool = False                     # true: a blind second look at an already resolved card
    resolution: CardResolution | None = None


class DecisionList(BaseModel):
    cards: list[DecisionCard]
    queue_size: int                         # open cards matching project/labeler/kind (class_pair ignored)


class DecisionResolveRequest(BaseModel):
    choice: DecisionChoice
    reasons: list[str] = Field(default_factory=list, max_length=9)
    note: str | None = Field(default=None, max_length=4000)
    decision_ms: int | None = Field(default=None, ge=0, le=86_400_000)
    mode: Literal["rapid", "detail", "bulk"] = "rapid"
    suggestion_shown: DecisionChoice | None = None
    suggestion_accepted: bool | None = None
    # the client's speed check fired (10 decisions under 1.5 s each); stored in disputes.features
    speed_nudge: bool = False
    # true ONLY when answering a card that was served with `audit: true` (a blind second look at a
    # card another admin already resolved). With audit=false a resolved card is always 409.
    audit: bool = False


class DecisionResolveResult(BaseModel):
    card_ref: str
    choice: DecisionChoice
    results: list[ResolveResult] = []       # one per dispute behind the card; [] for an audit answer
    audit_recorded: bool = False            # true: this was an audit card; only the choice was recorded


class DecisionHoldResult(BaseModel):
    card_ref: str
    held: bool                              # true: this admin holds the card now
    held_by: UUID | None = None
    ttl_s: int = 60
    best_effort: bool = True                # false never: a hold is advisory
    skipped: bool = False                   # true: Redis is down, nothing was held


class BulkFilter(BaseModel):
    kind: CardType
    project_id: UUID | None = None
    labeler_id: UUID | None = None
    class_pair: str | None = None           # "calf:cow" (sorted); looks at the oldest open cards (#62)


class BulkRequest(BaseModel):
    """`dry_run` (decisions.md #84) counts and previews, writes nothing, needs no Idempotency-Key,
    note or expected_count. A real run needs a note (1..4000) and `expected_count` (1..200)."""
    filter: BulkFilter
    choice: DecisionChoice
    note: str = Field(default="", max_length=4000)
    expected_count: int | None = Field(default=None, ge=1, le=200)
    dry_run: bool = False

    @model_validator(mode="after")
    def _real_run_needs_note_and_count(self) -> "BulkRequest":
        if not self.dry_run and (not self.note or self.expected_count is None):
            raise ValueError("a bulk action needs a note and expected_count (1..200)")
        return self


class BulkItemResult(BaseModel):
    card_ref: str
    status: Literal["resolved", "replayed", "failed"]
    error_code: str | None = None
    message: str | None = None
    results: list[ResolveResult] = []


class BulkResult(BaseModel):
    count: int                              # dry run: matching cards, at most 201 (see `capped`)
    resolved: int
    replayed: int
    failed: int
    items: list[BulkItemResult]
    dry_run: bool = False
    capped: bool = False                    # dry run only: more than 200 cards match, so a real run is refused
    preview: list[DecisionCard] = Field(default_factory=list)   # dry run only: the first 6 cards


class DisputePage(BaseModel):
    items: list[DisputeView]
    next_cursor: str | None = None
    counts_by_kind: dict[str, int] | None = None    # resolved disputes per kind; first page only


class DisputeDetail(BaseModel):
    dispute: DisputeView
    card: DecisionCard


class ReviewerStat(BaseModel):
    worker_id: UUID
    display_name: str
    calls: int
    upheld: int
    overturned: int
    upheld_rate: float | None = None
    last100_calls: int
    last100_upheld_rate: float | None = None
    flagged: bool


class AuditDisagreement(BaseModel):
    card_ref: str
    first_admin: UUID
    first_choice: str
    second_admin: UUID
    second_choice: str
    settled_at: datetime


class ResolveStats(BaseModel):
    window_days: int = 7
    resolved_cards: int
    median_decision_ms: int | None = None
    queue: dict[str, int]                   # card_type -> open cards, plus "total"
    suggestions_shown: int
    suggestions_accepted: int
    suggestion_acceptance: float | None = None
    # decisions.md #86: what the server would have suggested on every resolved card in the window
    # (stored in disputes.features.suggestion, also on audited cards where it is hidden), against
    # what the admin chose.
    suggestions_made: int = 0
    suggestions_matched: int = 0
    suggestion_accuracy: float | None = None
    suggestion_accuracy_hidden: float | None = None   # on audited cards only (nobody saw the suggestion)
    audits_settled: int
    audits_agreed: int
    admin_agreement_rate: float | None = None
    audits_open: int
    recent_audit_disagreements: list[AuditDisagreement] = []
    reviewers: list[ReviewerStat]


# --------------------------------------------------------------------------- progress and export (step 9)

TASK_STATES = ("queued", "leased", "submitted", "in_review", "in_consensus", "disputed", "approved",
               "rejected", "recheck_pending", "cancelled")


class ProgressDay(BaseModel):
    day: str                                # UTC date, YYYY-MM-DD
    labels: int


class ClassDisagreement(BaseModel):
    class_id: str
    count: int                              # disagreements that involve the class (sampled pairs)
    with_classes: dict[str, int] = Field(default_factory=dict)   # the other class in each mismatch


class ProjectProgress(BaseModel):
    """Counts cover work tasks only (kind label or double_label); gold, review and recheck tasks are
    not work. All counts are read bucket by bucket from the shard that owns each bucket."""
    project_id: UUID
    name: str
    vendor: str | None = None
    status: str
    assets: int                             # non-gold assets
    tasks: dict[str, int]                   # every state of TASK_STATES, zero when none
    tasks_total: int
    approval_rate: float | None = None      # approved / (approved + rejected); null when nothing decided
    agreement_rate: float | None = None     # agreed pairs / compared pairs; null when no pair
    pairs_compared: int = 0
    labels_per_day: list[ProgressDay]       # last `window_days` UTC days, oldest first, zero-filled
    top_disagreements: list[ClassDisagreement] = Field(default_factory=list)
    disagreement_sample: int = 0            # pairs the class numbers were computed from


class VendorProgress(BaseModel):
    vendor: str | None = None               # null = projects with no vendor
    assets: int
    tasks: dict[str, int]
    tasks_total: int
    approval_rate: float | None = None
    agreement_rate: float | None = None
    pairs_compared: int = 0
    labels_per_day: list[ProgressDay]
    projects: list[ProjectProgress]


class ProgressReport(BaseModel):
    generated_at: datetime
    window_days: int
    cached: bool = False                    # served from the 30 s cache
    buckets_read: int = 0
    vendors: list[VendorProgress]


ExportStatus = Literal["queued", "running", "done", "failed"]
EXPORT_VERSION = 1


class ExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: UUID


class ExportJob(BaseModel):
    """One export of one project's approved work (docs/contracts/export.md). `download_url` is a
    presigned GET (15 minutes), made on every read of a `done` job; it is never stored."""
    job_id: UUID
    project_id: UUID
    status: ExportStatus
    export_version: int = EXPORT_VERSION
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    buckets_total: int = 0
    buckets_done: int = 0
    rows: int = 0
    bytes: int = 0
    error: str | None = None
    file_name: str | None = None
    download_url: str | None = None
    download_expires_at: datetime | None = None


class ExportList(BaseModel):
    jobs: list[ExportJob]


class WorkerStatusView(BaseModel):
    worker_id: UUID
    status: WorkerStatus
    status_version: int
    flagged: bool
    trial_passes: int
    checks_passed: int
    checks_failed: int


# --------------------------------------------------------------------------- workers and feedback
# UI stage steps 7 and 8 (decisions.md #68-#80); docs/contracts/workers-feedback-examples.json


class WorkerAction(StrEnum):
    PROBATION = "probation"
    CUT_OFF = "cut_off"
    REINSTATE = "reinstate"
    PROMOTE = "promote"
    DEMOTE = "demote"


class ReviewerSummary(BaseModel):
    """A reviewer's grading by admin decisions (reviewer_stats + the last 100 calls, decisions.md #63)."""
    calls: int = 0
    upheld: int = 0
    overturned: int = 0
    upheld_rate: float | None = None
    last100_calls: int = 0
    last100_upheld_rate: float | None = None
    below_threshold: bool = False          # last-100 upheld rate < 0.85 over >= 20 calls


class SagaSummary(BaseModel):
    saga_id: UUID
    kind: Literal["probation_recheck", "cutoff_recheck"]
    state: Literal["running", "waiting_results", "done", "failed"]
    queued: int
    passed: int
    failed: int
    created_at: datetime
    updated_at: datetime


class WorkerListItem(BaseModel):
    worker_id: UUID
    display_name: str
    country: Literal["US", "MX", "CO", "OTHER"]
    status: WorkerStatus
    status_version: int
    flagged: bool
    trial_passes: int
    checks_passed: int
    checks_failed: int
    fail_rate: float | None = None         # checks_failed / (checks_passed + checks_failed)
    created_at: datetime
    reviewer: ReviewerSummary | None = None   # present for reviewers and anyone with graded calls
    saga: SagaSummary | None = None           # the active recheck saga, if any


class WorkerPage(BaseModel):
    items: list[WorkerListItem]
    next_cursor: str | None = None


class RecentLabel(BaseModel):
    task_ref: str
    label_id: UUID
    created_at: datetime
    outcome: Literal["submitted", "approved", "corrected", "rejected"]   # last known (read model)


class HistoryEntry(BaseModel):
    """One line of a worker's timeline: a score_events fact or a saga milestone."""
    entry_id: str
    at: datetime
    kind: str                              # gold_pass | gold_fail | gold_overturned | check_pass | check_fail |
                                           # recheck_pass | recheck_fail | status_change | admin_override |
                                           # reviewer_upheld | reviewer_overturned | saga_started | saga_done
    task_ref: str | None = None
    from_status: WorkerStatus | None = None
    to_status: WorkerStatus | None = None
    reason: str | None = None              # status_change reason, or the dispute kind
    action: WorkerAction | None = None     # admin_override
    admin_id: UUID | None = None           # admin_override
    note: str | None = None                # admin_override: the admin's note
    saga_id: UUID | None = None
    saga_kind: str | None = None
    saga_state: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict)


class HistoryPage(BaseModel):
    items: list[HistoryEntry]
    next_cursor: str | None = None


class WorkerDetail(WorkerListItem):
    timezone: str | None = None
    updated_at: datetime
    trial_size: int | None = None          # of the project the worker's trial runs on (None: no trial yet)
    gold_project_id: UUID | None = None
    checks_total: int = 0
    labels_total: int = 0
    labels_7d: int = 0
    open_disputes: int = 0                 # open disputes on this worker's labels (cached ~20 s)
    sagas: list[SagaSummary] = Field(default_factory=list)      # latest 5, newest first
    recent_labels: list[RecentLabel] = Field(default_factory=list)   # latest 20
    recent_facts: list[HistoryEntry] = Field(default_factory=list)   # latest 10, no saga rows
    allowed_actions: list[WorkerAction] = Field(default_factory=list)   # what the status allows now


class WorkerStatusAction(BaseModel):
    action: WorkerAction
    expected_status_version: int
    note: str = Field(min_length=1, max_length=2000)
    clear_flag: bool = False
    # reinstate of a trial_failed worker: the project whose gold the new trial runs on; default =
    # the project of the worker's latest gold fact (decisions.md #70)
    project_id: UUID | None = None


class WorkerActionResult(BaseModel):
    action: WorkerAction
    from_status: WorkerStatus
    to_status: WorkerStatus
    saga: SagaSummary | None = None        # the recheck saga this action started (probation, cut_off)
    message: str                           # what happened and what did not (e.g. cut_off -> standard keeps exclusions)
    worker: WorkerListItem


class WorkerMe(WorkerStatusView):
    """GET /v1/workers/me. Counts are for 'today' in the worker's own time zone."""
    timezone: str | None = None
    trial_size: int | None = None          # with ?project_id= (that project's trial size)
    today: str | None = None               # the local date the three counters are for, YYYY-MM-DD
    labels_today: int = 0
    approved_today: int = 0
    corrected_today: int = 0
    feedback_unseen: int = 0               # feedback rows newer than the last mark-seen
    corrections_unseen: int = 0            # of those, how many are corrections ("2 of your labels were corrected")


class TimezoneRequest(BaseModel):
    tz: str = Field(min_length=1, max_length=64)


class TimezoneResult(BaseModel):
    timezone: str


class FeedbackItem(BaseModel):
    """One row per (worker, task); a later, stronger source (an admin) replaces an earlier one.
    NEVER carries the reviewer's id, and never the gold answer (decisions.md #77)."""
    feedback_id: UUID
    task_ref: str
    created_at: datetime
    updated_at: datetime
    source: Literal["review", "correction", "admin", "gold"]
    outcome: Literal["approved", "corrected", "rejected", "pending", "passed", "failed"]
    severity: Literal["minor", "major"] | None = None
    is_recheck: bool = False
    seen: bool
    has_detail: bool                       # false for gold (trial) items


class FeedbackPage(BaseModel):
    items: list[FeedbackItem]
    next_cursor: str | None = None
    unseen: int = 0
    corrections_unseen: int = 0


class FeedbackLabel(BaseModel):
    payload: dict[str, Any]
    created_at: datetime
    severity: Literal["minor", "major"] | None = None   # corrected only
    score: float | None = None                          # corrected only: comparer(original, corrected)


class FeedbackReason(BaseModel):
    chips: list[str] = Field(default_factory=list)      # ids like wrong_class, box_too_loose
    note: str | None = None


class FeedbackDetail(BaseModel):
    feedback: FeedbackItem
    asset: AssetView                       # presigned like a lease (15 min)
    project: ProjectBrief
    schema_id: str
    schema_version: int
    original: FeedbackLabel
    corrected: FeedbackLabel | None = None
    reason: FeedbackReason | None = None   # the reviewer's reason; never who wrote it
    admin_note: str | None = None          # an admin's resolution note, when one decided it


class ReviewerCallItem(BaseModel):
    task_ref: str
    decided_at: datetime
    call: Literal["reject", "fix"]         # what the reviewer did
    admin_choice: str | None = None        # overturn | keep_original | both_wrong (Rapid Resolve) or null (plain resolve)
    admin_note: str | None = None


class ReviewerCalls(BaseModel):
    summary: ReviewerSummary
    items: list[ReviewerCallItem]          # calls an admin changed, newest first
    next_cursor: str | None = None


class FeedbackSeenRequest(BaseModel):
    up_to: datetime | None = None          # default: now


class FeedbackSeenResult(BaseModel):
    seen_at: datetime
    unseen: int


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
    spot_check_rate: float = 0.10     # the review rate (decisions.md #42: no separate review_rate)
    trial_size: int = 100
    comparer: str = "bbox_iou"
    comparer_params: dict[str, Any] = Field(default_factory=dict)
    lease_seconds: int = 600
    # UI stage (schema.sql `projects`, decisions.md #42). Defaults = what existing rows get.
    classes: list[ProjectClass] = Field(default_factory=list)
    instructions_md: str = ""
    multi_label: bool = False
    status: Literal["draft", "active", "archived"] = "active"
    config_version: int = Field(default=1, ge=1)
    updated_at: datetime | None = None
    class_examples: dict[str, ClassExamples] = Field(default_factory=dict)
    vendor: str | None = None

    @model_validator(mode="after")
    def _unique_class_ids(self) -> "ProjectConfig":
        ids = [c.id for c in self.classes]
        if len(ids) != len(set(ids)):
            raise ValueError("project class ids must be unique")
        return self


class ProjectCreate(BaseModel):
    """POST /v1/admin/projects (decisions.md #51). `project_id` is optional: without it the id is
    derived from (admin, Idempotency-Key), so a retried create returns the same project."""
    model_config = ConfigDict(extra="forbid")
    project_id: UUID | None = None
    name: str = Field(min_length=1, max_length=200)
    schema_id: str
    schema_version: int
    comparer: str | None = None            # default: the schema's comparer
    comparer_params: dict[str, Any] = Field(default_factory=dict)
    double_label_rate: float = Field(default=0.10, ge=0, le=1)
    spot_check_rate: float = Field(default=0.10, ge=0, le=1)
    trial_size: int = Field(default=100, ge=1, le=100_000)
    lease_seconds: int = Field(default=600, ge=30, le=86_400)
    classes: list[ProjectClass] = Field(default_factory=list)
    instructions_md: str = Field(default="", max_length=100_000)
    multi_label: bool | None = None        # default: from the schema (classify@2 = true)
    status: Literal["draft", "active"] = "draft"
    vendor: str | None = Field(default=None, max_length=200)


class ProjectPatch(BaseModel):
    """PATCH /v1/admin/projects/{id}. Only the fields sent are changed; a patch that changes
    nothing is a no-op (config_version unchanged), so a retried PATCH is harmless.
    schema_id / schema_version / comparer / multi_label are immutable: sending them is allowed
    only with the current value. trial_size may change only while the project is a draft."""
    model_config = ConfigDict(extra="forbid")
    expected_config_version: int | None = None
    name: str | None = Field(default=None, min_length=1, max_length=200)
    instructions_md: str | None = Field(default=None, max_length=100_000)
    classes: list[ProjectClass] | None = None
    class_examples: dict[str, ClassExamples] | None = None   # removal of keys only
    double_label_rate: float | None = Field(default=None, ge=0, le=1)
    spot_check_rate: float | None = Field(default=None, ge=0, le=1)
    trial_size: int | None = Field(default=None, ge=1, le=100_000)
    lease_seconds: int | None = Field(default=None, ge=30, le=86_400)
    comparer_params: dict[str, Any] | None = None
    status: Literal["draft", "active", "archived"] | None = None
    vendor: str | None = Field(default=None, max_length=200)
    schema_id: str | None = None
    schema_version: int | None = None
    comparer: str | None = None
    multi_label: bool | None = None


class UploadTicket(BaseModel):
    """A presigned S3 PUT. The client must send exactly `headers` with the body."""
    key: str
    upload_url: str
    method: Literal["PUT"] = "PUT"
    headers: dict[str, str] = Field(default_factory=dict)
    expires_at: datetime


class GoldUploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    filename: str = Field(min_length=1, max_length=255)
    content_type: str = Field(min_length=1, max_length=100)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    gold_answer: dict[str, Any]


class ClassExampleUploadRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    class_id: str = Field(min_length=1, max_length=200)
    kind: Literal["positive", "negative"]
    content_type: Literal["image/jpeg", "image/png", "image/webp"]


class ClassExampleTicket(UploadTicket):
    class_id: str
    kind: Literal["positive", "negative"]
    config_version: int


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
    def explain(self, a: dict[str, Any], b: dict[str, Any], params: dict[str, Any]) -> MatchDetail:
        """Same matching code as compare(): score/agreed identical (decisions.md #58)."""


@runtime_checkable
class TaskEngine(Protocol):
    """corpus/core/tasks — claim / submit / release (behavior.md §3, §4)."""

    async def claim(self, worker_id: UUID, req: ClaimRequest) -> Lease | None: ...
    async def submit(self, worker_id: UUID, task_ref: str, idempotency_key: str,
                     req: SubmitRequest) -> tuple[SubmitResult, bool]:
        """Returns (result, replayed)."""
    async def release(self, worker_id: UUID, task_ref: str, idempotency_key: str,
                      lease_token: int, *, skip: bool = False, reason: str | None = None) -> bool:
        """Returns True if this was an idempotent replay (API sets Idempotent-Replay: true).
        skip: also exclude the worker from the task for good (decisions.md #74)."""
    async def sweep_expired(self, shard_id: str, limit: int = 1000) -> int:
        """Return expired leases to queued (emits LeaseExpired). Returns count."""


@runtime_checkable
class ReviewService(Protocol):
    """corpus/core/review — behavior.md §5."""

    async def decide(self, reviewer_id: UUID, task_ref: str, idempotency_key: str,
                     req: ReviewRequest) -> tuple[ReviewResult, bool]: ...
    async def preview_fix(self, reviewer_id: UUID, task_ref: str,
                          req: PreviewFixRequest) -> PreviewFixResult:
        """Read-only: how `decide(fix)` would score this correction (decisions.md #52)."""


@runtime_checkable
class AdminService(Protocol):
    """corpus/core/review (admin part) — behavior.md §6."""

    async def resolve(self, admin_id: UUID, dispute_ref: str, idempotency_key: str,
                      req: ResolveRequest) -> tuple[ResolveResult, bool]: ...
    async def list_open_disputes(self, limit: int = 50, kind: DisputeKind | None = None) -> list[DisputeView]: ...


@runtime_checkable
class DecisionService(Protocol):
    """corpus/core/review/decisions.py — Rapid Resolve cards (decisions.md #57-#66)."""

    async def list_cards(self, admin_id: UUID, *, order: str = "oldest", project_id: UUID | None = None,
                         labeler_id: UUID | None = None, kind: CardType | None = None,
                         class_pair: str | None = None, limit: int = 20,
                         exclude: list[str] | None = None) -> DecisionList: ...
    async def hold(self, admin_id: UUID, card_ref: str) -> DecisionHoldResult: ...
    async def resolve(self, admin_id: UUID, card_ref: str, idempotency_key: str,
                      req: DecisionResolveRequest) -> tuple[DecisionResolveResult, bool]: ...
    async def bulk(self, admin_id: UUID, idempotency_key: str | None, req: BulkRequest) -> BulkResult: ...
    async def stats(self) -> ResolveStats: ...
    async def get_dispute(self, dispute_ref: str) -> DisputeDetail: ...
    async def list_resolved_disputes(self, limit: int = 50, cursor: str | None = None,
                                     kind: DisputeKind | None = None) -> DisputePage: ...


@runtime_checkable
class WorkerService(Protocol):
    """corpus/identity/workers.py: admin worker management (step 7) and labeler feedback (step 8)."""

    async def list_workers(self, *, status: WorkerStatus | None = None, country: str | None = None,
                           q: str | None = None, flagged: bool | None = None, limit: int = 50,
                           cursor: str | None = None) -> WorkerPage: ...
    async def get_worker_detail(self, worker_id: UUID) -> WorkerDetail: ...
    async def history(self, worker_id: UUID, limit: int = 50, cursor: str | None = None) -> HistoryPage: ...
    async def set_status(self, admin_id: UUID, worker_id: UUID, idempotency_key: str,
                         req: WorkerStatusAction) -> tuple[WorkerActionResult, bool]:
        """Returns (result, replayed)."""
    async def me(self, worker_id: UUID, project_id: UUID | None = None) -> WorkerMe: ...
    async def set_timezone(self, worker_id: UUID, tz: str) -> TimezoneResult: ...
    async def feedback(self, worker_id: UUID, limit: int = 20, cursor: str | None = None) -> FeedbackPage: ...
    async def feedback_detail(self, worker_id: UUID, task_ref: str) -> FeedbackDetail: ...
    async def mark_feedback_seen(self, worker_id: UUID, up_to: datetime | None = None) -> FeedbackSeenResult: ...
    async def reviewer_calls(self, worker_id: UUID, limit: int = 20, cursor: str | None = None) -> ReviewerCalls: ...


@runtime_checkable
class ProjectService(Protocol):
    """Admin project setup (decisions.md #51). Identity DB + S3."""

    async def create(self, admin_id: UUID, idempotency_key: str,
                     req: ProjectCreate) -> tuple[ProjectConfig, bool]: ...
    async def list(self, status: str | None = None) -> list[ProjectConfig]: ...
    async def get(self, project_id: UUID) -> ProjectConfig: ...
    async def patch(self, admin_id: UUID, project_id: UUID, req: ProjectPatch) -> ProjectConfig: ...
    async def gold_upload(self, project_id: UUID, req: GoldUploadRequest) -> UploadTicket: ...
    async def class_example_upload(self, project_id: UUID,
                                   req: ClassExampleUploadRequest) -> ClassExampleTicket: ...


@runtime_checkable
class ProgressService(Protocol):
    """corpus/core/progress.py: the admin progress page (decisions.md #81-#82)."""

    async def progress(self, *, project_id: UUID | None = None, days: int = 14) -> ProgressReport: ...


@runtime_checkable
class ExportService(Protocol):
    """corpus/core/export.py: versioned JSONL export jobs (decisions.md #83, docs/contracts/export.md)."""

    async def create(self, admin_id: UUID, idempotency_key: str,
                     req: ExportRequest) -> tuple[ExportJob, bool]:
        """Returns (job, replayed). 409 INVALID_STATE while another job of the project is active."""
    async def get(self, job_id: UUID) -> ExportJob: ...
    async def list(self, project_id: UUID | None = None, limit: int = 20) -> ExportList: ...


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
