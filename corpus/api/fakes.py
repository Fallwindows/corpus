"""In-memory fakes of the service protocols, for HTTP-layer tests (and local demos without Postgres)."""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from corpus.api.app import Services
from corpus.common.errors import (ClassInUse, IdempotencyConflict, InvalidPayload, InvalidState,
                                  LeaseExpired, LeaseMismatch, NotFound, TooManyLeases,
                                  WorkerNotAllowed)
from corpus.common.ids import dispute_ref, parse_task_ref, task_ref
from corpus.contracts.interfaces import (FeedbackDetail, FeedbackItem, FeedbackLabel, FeedbackPage,
                                         FeedbackReason, FeedbackSeenResult, HistoryEntry,
                                         HistoryPage, RecentLabel, ReviewerCallItem, ReviewerCalls,
                                         ReviewerSummary, SagaSummary, TimezoneResult,
                                         WorkerAction, WorkerActionResult, WorkerDetail,
                                         WorkerListItem, WorkerMe, WorkerPage,
                                         WorkerStatusAction,
                                         ExportJob, ExportList, ExportRequest, ProgressReport,
                                         ProjectProgress, VendorProgress, TASK_STATES, ProgressDay,
                                         AssetView, AuditDisagreement, BulkItemResult, BulkRequest,
                                         BulkResult, CardResolution, CardType, ClaimRequest,
                                         ClassExamples, DecisionCard, DecisionHoldResult,
                                         DecisionList, DecisionResolveRequest, DecisionResolveResult,
                                         DisputeDetail, DisputePage, ResolveStats, ReviewerStat,
                                         Suggestion,
                                         ClassExampleTicket, ClassExampleUploadRequest,
                                         CreateWorker, DisputeKind, DisputeView, GoldUploadRequest,
                                         Lease, PreviewFixRequest, PreviewFixResult, ProjectBrief,
                                         ProjectClass, ProjectConfig, ProjectCreate, ProjectPatch,
                                         Resolution, ResolveRequest, ResolveResult, ReviewDecision,
                                         ReviewRequest, ReviewResult, SubmitRequest, SubmitResult,
                                         TaskKind, TaskState, UploadTicket, WorkerStatus,
                                         WorkerStatusView)
from corpus.core.tasks.schemas import (DEFAULT_COMPARER, SCHEMAS, check_project_config,
                                       payload_classes, validate_for_project, validate_payload)


def demo_brief(schema_id: str = "bbox", schema_version: int = 1) -> ProjectBrief:
    """The project brief the fakes put on leases (mirrors the web fake APIs' demo projects)."""
    if schema_id == "classify":
        classes = [ProjectClass(id="healthy", label_en="Healthy", label_es="Sano", color="#2e9e5b"),
                   ProjectClass(id="lame", label_en="Lame", label_es="Cojo", color="#d1495b"),
                   ProjectClass(id="thin", label_en="Thin", label_es="Flaco", color="#edae49"),
                   ProjectClass(id="injured", label_en="Injured", label_es="Herido", color="#8e44ad")]
        return ProjectBrief(name="Herd health tags", classes=classes, multi_label=schema_version == 2,
                            instructions_md="Tag **every** condition you can see on the animal.",
                            fix_allowed=(schema_id, schema_version) != ("classify", 1))
    classes = [ProjectClass(id="cow", label_en="Cow", label_es="Vaca", color="#1f6feb"),
               ProjectClass(id="calf", label_en="Calf", label_es="Becerro", color="#e4572e")]
    return ProjectBrief(name="Pasture counts", classes=classes,
                        instructions_md="Draw one box around **each** animal. Calves are under a year.")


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
        self.excluded: dict[str, set[UUID]] = {}            # task_ref -> workers who skipped it
        self.skips: list[tuple[UUID, str, str]] = []        # (worker, task_ref, reason)
        self.ended: dict[str, tuple[UUID, Lease, datetime]] = {}   # expired, untaken leases (late submit)

    def add_task(self, bucket: int = 5, kind: TaskKind = TaskKind.LABEL, project_id: UUID | None = None,
                 thumb: str | None = None, media: str | None = None,
                 label_under_review: dict | None = None, schema_id: str = "bbox",
                 schema_version: int = 1, project: ProjectBrief | None = None) -> Lease:
        lease = Lease(
            task_ref=task_ref(bucket, uuid.uuid4()), kind=kind, project_id=project_id or uuid.UUID(int=1),
            lease_token=1, expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            asset=AssetView(asset_id=uuid.uuid4(), media_type="image", thumb_url=thumb, media_url=media,
                            work_url=media, width=640, height=480),
            schema_id=schema_id, schema_version=schema_version, label_under_review=label_under_review,
            project=project or demo_brief(schema_id, schema_version))
        self.queue.append(lease)
        return lease

    async def claim(self, worker_id: UUID, req: ClaimRequest) -> Lease | None:
        self._maybe_fail()
        self.last_claim = (worker_id, req)
        if worker_id in self.banned:
            raise WorkerNotAllowed("status does not allow claiming")
        if sum(1 for w, _ in self.leased.values() if w == worker_id) >= 3:
            raise TooManyLeases("max 3 active leases")
        i = next((i for i, l in enumerate(self.queue)
                  if worker_id not in self.excluded.get(l.task_ref, ())), None)
        if i is None:
            return None
        lease = self.queue.pop(i)
        self.ended.pop(lease.task_ref, None)
        self.leased[lease.task_ref] = (worker_id, lease)
        return lease

    def _check_lease(self, worker_id: UUID, ref: str, token: int, late_ok: bool = False) -> tuple[Lease, bool]:
        """(lease, late). Late submit (decisions.md #72): an expired lease of this worker that nobody
        else took, at most 30 minutes old."""
        if ref in self.ended and late_ok:
            owner, lease, ended_at = self.ended[ref]
            if owner == worker_id and lease.lease_token == token:
                if datetime.now(timezone.utc) - ended_at > timedelta(minutes=30):
                    raise LeaseExpired("lease expired")
                if worker_id in self.excluded.get(ref, ()):
                    raise WorkerNotAllowed("worker is excluded from this task")
                return lease, True
        if ref not in self.leased:
            raise NotFound(f"task {ref}")
        owner, lease = self.leased[ref]
        if owner != worker_id or lease.lease_token != token:
            raise LeaseMismatch("lease mismatch")
        if lease.expires_at < datetime.now(timezone.utc):
            ended_at = lease.expires_at
            if late_ok and datetime.now(timezone.utc) - ended_at <= timedelta(minutes=30):
                return lease, True
            raise LeaseExpired("lease expired")
        return lease, False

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
        lease, late = self._check_lease(worker_id, ref, req.lease_token, late_ok=True)
        if req.payload.get("invalid"):
            raise InvalidPayload("payload does not match schema")
        _check_classes(lease, req.payload)
        self.leased.pop(ref, None)
        self.ended.pop(ref, None)
        self.queue = [l for l in self.queue if l.task_ref != ref]
        res = SubmitResult(label_id=uuid.uuid4(), task_ref=lease.task_ref, next_state=TaskState.APPROVED,
                           late=late)
        self.idem[(worker_id, idempotency_key)] = (rh, res)
        self.submitted.append((worker_id, ref, req))
        return res, False

    async def release(self, worker_id: UUID, ref: str, idempotency_key: str, lease_token: int, *,
                      skip: bool = False, reason: str | None = None) -> bool:
        self._maybe_fail()
        body: dict[str, Any] = {"lease_token": lease_token}
        if skip:
            body.update(skip=True, reason=reason or "other")
        rh = _h("release", ref, body)
        hit = self.idem.get((worker_id, idempotency_key))
        if hit:
            if hit[0] != rh:
                raise IdempotencyConflict("key reused with a different request")
            return True
        lease, _ = self._owned(worker_id, ref, lease_token)
        if skip and lease.kind == TaskKind.GOLD:
            raise InvalidState("a trial (gold) item cannot be skipped")
        self.leased.pop(ref)
        if skip:
            self.excluded.setdefault(ref, set()).add(worker_id)
            self.skips.append((worker_id, ref, reason or "other"))
        self.queue.append(lease)
        self.released.append((worker_id, ref, lease_token))
        self.idem[(worker_id, idempotency_key)] = (rh, None)
        return False

    def _owned(self, worker_id: UUID, ref: str, token: int) -> tuple[Lease, bool]:
        if ref not in self.leased:
            raise NotFound(f"task {ref}")
        owner, lease = self.leased[ref]
        if owner != worker_id or lease.lease_token != token:
            raise LeaseMismatch("lease mismatch")
        return lease, False

    def expire_lease(self, ref: str, ago: timedelta = timedelta(seconds=5), swept: bool = True) -> None:
        """Test hook: the lease ran out `ago` ago; swept = the sweeper already returned it to the queue."""
        owner, lease = self.leased[ref]
        lease.expires_at = datetime.now(timezone.utc) - ago
        if swept:
            self.leased.pop(ref)
            self.queue.append(lease)
            self.ended[ref] = (owner, lease, lease.expires_at)

    async def sweep_expired(self, shard_id: str, limit: int = 1000) -> int:
        return 0


def _check_classes(lease: Lease, payload: dict) -> None:
    """The class-membership half of validate_for_project, on the lease's brief (the fake does not
    validate payload shapes, so a malformed payload is skipped here)."""
    allowed = {c.id for c in lease.project.classes}
    if not allowed:
        return
    try:
        named = payload_classes(lease.schema_id, payload)
    except (KeyError, TypeError, IndexError, AttributeError):
        return
    for path, cls in named:
        if not isinstance(cls, str) or cls not in allowed:
            raise InvalidPayload(f"payload invalid at {path}: {cls!r} is not a class of this project")


def _lease_project(lease: Lease) -> ProjectConfig:
    """The project a fake lease stands for (for fix scoring with the real comparers)."""
    key = (lease.schema_id, lease.schema_version)
    return ProjectConfig(project_id=lease.project_id, name=lease.project.name or "demo",
                         schema_id=lease.schema_id, schema_version=lease.schema_version,
                         comparer=DEFAULT_COMPARER.get(key, "freeform_exact"),
                         classes=lease.project.classes, multi_label=lease.project.multi_label)


class FakeReviewService(_Faulty):
    def __init__(self, engine: FakeTaskEngine) -> None:
        self.engine = engine
        self.idem: dict[tuple[UUID, str], tuple[str, ReviewResult]] = {}

    def _review_lease(self, reviewer_id: UUID, ref: str, token: int) -> Lease:
        lease, _ = self.engine._check_lease(reviewer_id, ref, token)
        if lease.kind not in (TaskKind.REVIEW, TaskKind.RECHECK):
            raise InvalidState("not a review task")
        return lease

    async def preview_fix(self, reviewer_id: UUID, ref: str,
                          req: PreviewFixRequest) -> PreviewFixResult:
        self._maybe_fail()
        from corpus.core.review.fix import score_fix
        lease = self._review_lease(reviewer_id, ref, req.lease_token)
        severity, score = score_fix(_lease_project(lease), lease.label_under_review or {},
                                    req.corrected_payload)
        return PreviewFixResult(severity=severity, score=score)

    async def decide(self, reviewer_id: UUID, ref: str, idempotency_key: str,
                     req: ReviewRequest) -> tuple[ReviewResult, bool]:
        self._maybe_fail()
        from corpus.core.review.fix import score_correction, score_fix
        rh = _h("decide", ref, req.model_dump(mode="json"))
        hit = self.idem.get((reviewer_id, idempotency_key))
        if hit:
            if hit[0] != rh:
                raise IdempotencyConflict("key reused with a different request")
            return hit[1], True
        lease = self._review_lease(reviewer_id, ref, req.lease_token)
        decision = ReviewDecision(req.decision)
        project = _lease_project(lease)
        original = lease.label_under_review or {}
        severity: str | None = None
        score: float | None = None
        if decision == ReviewDecision.FIX:
            if req.corrected_payload is None:
                raise InvalidPayload("decision 'fix' needs corrected_payload")
            severity, score = score_fix(project, original, req.corrected_payload)
            rejected = severity == "major"
        elif decision == ReviewDecision.REJECT and not lease.project.fix_allowed:
            if req.corrected_payload is None:
                if project.classes:
                    raise InvalidPayload("a reject on a single-choice classification project "
                                         "must name the correct class")
            else:
                score, agreed = score_correction(project, original, req.corrected_payload)
                if agreed:
                    raise InvalidPayload("the corrected class is the label's own class")
            rejected = True
        else:
            if req.corrected_payload is not None:
                raise InvalidPayload("corrected_payload is only sent with decision 'fix'")
            rejected = decision == ReviewDecision.REJECT
        self.engine.leased.pop(ref)
        bucket, _ = parse_task_ref(ref)
        parent = task_ref(bucket, uuid.uuid4())
        res = ReviewResult(
            review_id=uuid.uuid4(), task_ref=ref, reviewed_task_ref=parent,
            reviewed_task_state=TaskState.DISPUTED if rejected else TaskState.APPROVED,
            dispute_ref=dispute_ref(bucket, uuid.uuid4()) if rejected else None,
            correction_id=uuid.uuid4() if req.corrected_payload is not None else None,
            severity=severity, score=score)
        self.idem[(reviewer_id, idempotency_key)] = (rh, res)
        return res, False


class FakeAdminService(_Faulty):
    def __init__(self) -> None:
        self.disputes: dict[str, DisputeView] = {}
        self.with_correction: set[str] = set()       # disputes carrying a reviewer's correction
        self.flagged_gold: set[UUID] = set()          # assets whose gold answer was ruled wrong
        self.idem: dict[tuple[UUID, str], tuple[str, ResolveResult]] = {}
        self.last_list: tuple[int, DisputeKind | None] | None = None

    def add_dispute(self, kind: DisputeKind = DisputeKind.REVIEW_REJECTED, bucket: int = 7,
                    correction: bool = False) -> DisputeView:
        d = DisputeView(dispute_ref=dispute_ref(bucket, uuid.uuid4()), task_ref=task_ref(bucket, uuid.uuid4()),
                        kind=kind, asset_id=uuid.uuid4(), labeler_id=uuid.uuid4(),
                        created_at=datetime.now(timezone.utc), state="open")
        self.disputes[d.dispute_ref] = d
        if correction:
            self.with_correction.add(d.dispute_ref)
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
        res_ = Resolution(req.resolution)
        if req.gold_wrong and (res_ != Resolution.APPROVE or d.kind != DisputeKind.GOLD_FAILED):
            raise InvalidPayload("gold_wrong is only valid with resolution 'approve' on a "
                                 "gold_failed dispute")
        if res_ == Resolution.ACCEPT_CORRECTION and ref not in self.with_correction:
            raise InvalidPayload("accept_correction needs a dispute that carries a correction")
        if req.gold_wrong:
            self.flagged_gold.add(d.asset_id)
        self.disputes[ref] = d.model_copy(update={"state": "resolved"})
        state = TaskState.REJECTED if res_ == Resolution.REJECT else TaskState.APPROVED
        res = ResolveResult(dispute_ref=ref, task_ref=d.task_ref, task_state=state)
        self.idem[(admin_id, idempotency_key)] = (rh, res)
        return res, False

    async def list_open_disputes(self, limit: int = 50, kind: DisputeKind | None = None) -> list[DisputeView]:
        self._maybe_fail()
        self.last_list = (limit, kind)
        out = [d for d in self.disputes.values() if d.state == "open" and (kind is None or d.kind == kind)]
        return out[:limit]


class FakeDecisionService(_Faulty):
    """In-memory `DecisionService` with the rules of PgDecisionService (decisions.md #57-#66): card
    types, choice table, 403 on own work, 409 on a second resolve, idempotency, holds, audits, bulk.
    `add_card` clones an example from docs/contracts/decisions-examples.json."""

    def __init__(self, admin: "FakeAdminService") -> None:
        self.admin = admin
        self.cards: dict[str, DecisionCard] = {}
        self.resolved: dict[str, dict[str, Any]] = {}      # card_ref -> {admin, choice, at, mode, ...}
        self.holds: dict[str, tuple[UUID, float]] = {}
        self.audits: dict[str, dict[str, Any]] = {}        # card_ref -> {first_admin, first_choice, second_*}
        self.idem: dict[tuple[UUID, str], tuple[str, Any]] = {}
        self.bulk_done: dict[UUID, list[str]] = {}
        self.redis_down = False
        self.reviewer_stats: list[ReviewerStat] = []
        self.suggested: dict[str, str] = {}      # card_ref -> the choice the server would suggest (test hook)
        self._seq = 0

    def add_card(self, card_type: str = "review_reject", bucket: int = 7, labeler: UUID | None = None,
                 reviewer: UUID | None = None, project_id: UUID | None = None,
                 created_at: datetime | None = None, class_pair: str | None = None) -> DecisionCard:
        import copy
        import json
        from pathlib import Path
        from corpus.common.ids import card_ref as mk_card_ref
        ex = json.loads((Path(__file__).resolve().parents[2] / "docs/contracts/decisions-examples.json")
                        .read_text())["cards"][card_type]
        c = copy.deepcopy(ex)
        self._seq += 1
        key = uuid.uuid4()
        crefs = [dispute_ref(bucket, uuid.uuid4()) for _ in c["dispute_refs"]]
        c["card_ref"] = mk_card_ref(bucket, key)
        c["dispute_refs"] = crefs
        c["created_at"] = (created_at or datetime.now(timezone.utc) + timedelta(microseconds=self._seq)).isoformat()
        if project_id is not None:
            c["project"]["project_id"] = str(project_id)
        di = 0
        for lb in c["labels"]:
            if lb.get("dispute_ref"):
                lb["dispute_ref"] = crefs[min(di, len(crefs) - 1)]
                lb["task_ref"] = task_ref(bucket, uuid.uuid4())
                di += 1
            if lb.get("worker"):
                lb["worker"]["worker_id"] = str(labeler if (labeler and di == 1) else uuid.uuid4())
        if c.get("review") and c["review"].get("reviewer"):
            c["review"]["reviewer"]["worker_id"] = str(reviewer or uuid.uuid4())
        for lb in c["labels"]:
            if lb.get("reviewer"):
                lb["reviewer"]["worker_id"] = c["review"]["reviewer"]["worker_id"]
        if class_pair and c.get("comparison"):
            a_cls, b_cls = class_pair.split(":")
            for m in c["comparison"]["detail"]["class_mismatches"]:
                m["a_cls"], m["b_cls"] = a_cls, b_cls
            c["class_pairs"] = [class_pair]
        card = DecisionCard.model_validate(c)
        self.cards[card.card_ref] = card
        for i, r in enumerate(card.dispute_refs):
            self.admin.disputes[r] = DisputeView(
                dispute_ref=r, task_ref=task_ref(bucket, uuid.uuid4()),
                kind={"disagreement": DisputeKind.CONSENSUS_DISAGREEMENT, "review_reject": DisputeKind.REVIEW_REJECTED,
                      "major_fix": DisputeKind.REVIEW_REJECTED, "recheck_fail": DisputeKind.RECHECK_FAILED,
                      "gold_fail": DisputeKind.GOLD_FAILED}[card_type], asset_id=card.asset.asset_id,
                labeler_id=None, created_at=card.created_at, state="open", card_ref=card.card_ref,
                project_id=card.project.project_id)
        return card

    # -- helpers
    @staticmethod
    def _people(card: DecisionCard) -> set[UUID]:
        out = {lb.worker.worker_id for lb in card.labels if lb.worker}
        if card.review and card.review.reviewer:
            out.add(card.review.reviewer.worker_id)
        return out

    def _is_open(self, ref: str) -> bool:
        return ref not in self.resolved

    def _match(self, c: DecisionCard, admin_id: UUID | None, project_id, labeler_id, kind) -> bool:
        if not self._is_open(c.card_ref):
            return False
        who = self._people(c)
        if admin_id in who:
            return False
        if kind is not None and c.card_type != kind:
            return False
        if project_id is not None and c.project.project_id != project_id:
            return False
        return labeler_id is None or labeler_id in {lb.worker.worker_id for lb in c.labels if lb.worker}

    def _public(self, c: DecisionCard, *, audit: bool = False) -> DecisionCard:
        from corpus.core.review.decisions import is_audit_sampled, suggest
        sug = None
        if not audit and self._is_open(c.card_ref) and not is_audit_sampled(c.card_ref):
            s_ = suggest(c)
            sug = Suggestion(choice=s_[0], reason=s_[1]) if s_ else None
        return c.model_copy(update={"suggestion": sug, "audit": audit,
                                    "state": "resolved" if audit else ("open" if self._is_open(c.card_ref) else "resolved"),
                                    "resolution": None})

    async def list_cards(self, admin_id: UUID, *, order: str = "oldest", project_id: UUID | None = None,
                         labeler_id: UUID | None = None, kind: CardType | None = None,
                         class_pair: str | None = None, limit: int = 20,
                         exclude: list[str] | None = None) -> DecisionList:
        self._maybe_fail()
        import time
        if order not in ("oldest", "labeler", "class_pair"):
            raise InvalidPayload("order must be one of oldest, labeler, class_pair")
        if class_pair is not None:
            parts = class_pair.split(":")
            if len(parts) != 2 or not all(parts) or parts != sorted(parts):
                raise InvalidPayload("class_pair must be two class ids sorted, joined by ':'")
        limit = max(1, min(limit, 50))
        cards = [c for c in self.cards.values() if self._match(c, admin_id, project_id, labeler_id, kind)]
        size = len(cards)
        cards.sort(key=lambda c: c.created_at)
        now = time.monotonic()
        cards = [c for c in cards if c.card_ref not in (exclude or [])
                 and not (c.card_ref in self.holds and self.holds[c.card_ref][0] != admin_id
                          and self.holds[c.card_ref][1] > now)]
        if class_pair is not None:
            cards = [c for c in cards if class_pair in c.class_pairs]
        if order == "labeler":
            cards.sort(key=lambda c: (str(next((lb.worker.worker_id for lb in c.labels if lb.worker), "")), c.created_at))
        elif order == "class_pair":
            cards.sort(key=lambda c: (",".join(c.class_pairs) or "~", c.created_at))
        out = [self._public(c) for c in cards[:limit]]
        if project_id is None and labeler_id is None and kind is None and class_pair is None:
            aud = [self._public(self.cards[r], audit=True) for r, a in self.audits.items()
                   if a.get("second_admin") is None and a["first_admin"] != admin_id
                   and admin_id not in self._people(self.cards[r])][:2]
            out = (aud + out)[:limit]
        return DecisionList(cards=out, queue_size=size)

    async def hold(self, admin_id: UUID, card_ref: str) -> DecisionHoldResult:
        self._maybe_fail()
        import time
        if self.redis_down:
            return DecisionHoldResult(card_ref=card_ref, held=False, skipped=True)
        cur = self.holds.get(card_ref)
        if cur and cur[1] > time.monotonic() and cur[0] != admin_id:
            return DecisionHoldResult(card_ref=card_ref, held=False, held_by=cur[0])
        self.holds[card_ref] = (admin_id, time.monotonic() + 60)
        return DecisionHoldResult(card_ref=card_ref, held=True, held_by=admin_id)

    async def resolve(self, admin_id: UUID, card_ref: str, idempotency_key: str,
                      req: DecisionResolveRequest, *, bulk_id: UUID | None = None
                      ) -> tuple[DecisionResolveResult, bool]:
        self._maybe_fail()
        from corpus.core.review.decisions import check_choice, resolution_for
        rh = _h("decision_resolve", card_ref, req.model_dump(mode="json"))
        hit = self.idem.get((admin_id, idempotency_key))
        if hit:
            if hit[0] != rh:
                raise IdempotencyConflict("key reused with a different request")
            return hit[1], True
        card = self.cards.get(card_ref)
        if card is None:
            raise NotFound(f"card {card_ref}")
        check_choice_note = req.note
        if req.audit:
            a = self.audits.get(card_ref)
            if self._is_open(card_ref):
                raise InvalidState("card is still open: it is not an audit card")
            check_choice(card.card_type, req.choice, check_choice_note)
            if admin_id in self._people(card):
                raise WorkerNotAllowed("an admin may not answer an audit of their own work or review")
            if a is None:
                raise InvalidState(f"card {card_ref} has no open audit")
            if a["first_admin"] == admin_id:
                raise WorkerNotAllowed("an admin may not audit their own decision")
            if a.get("second_admin") is not None:
                if a["second_admin"] == admin_id and a["second_choice"] == req.choice.value:
                    return DecisionResolveResult(card_ref=card_ref, choice=req.choice, audit_recorded=True), True
                raise InvalidState("the audit is already settled")
            a.update(second_admin=admin_id, second_choice=req.choice.value,
                     agreed=a["first_choice"] == req.choice.value, settled_at=datetime.now(timezone.utc))
            return DecisionResolveResult(card_ref=card_ref, choice=req.choice, audit_recorded=True), False
        if not self._is_open(card_ref):
            raise InvalidState(f"card {card_ref} is already resolved")
        check_choice(card.card_type, req.choice, req.note)
        if admin_id in self._people(card):
            raise WorkerNotAllowed("an admin may not resolve a dispute about their own work or their own review")
        results = []
        sides = {r: ("A" if i == 0 else "B") for i, r in enumerate(card.dispute_refs)}
        for r in card.dispute_refs:
            res, gw = resolution_for(card.card_type, req.choice, sides[r])
            d = self.admin.disputes[r]
            self.admin.disputes[r] = d.model_copy(update={
                "state": "resolved", "resolution": res, "resolved_by": admin_id, "choice": req.choice.value,
                "resolved_at": datetime.now(timezone.utc), "resolution_note": req.note, "mode": req.mode})
            if gw:
                self.admin.flagged_gold.add(d.asset_id)
            results.append(ResolveResult(dispute_ref=r, task_ref=d.task_ref,
                                         task_state=TaskState.REJECTED if res == Resolution.REJECT else TaskState.APPROVED))
        from corpus.core.review.decisions import is_audit_sampled
        self.resolved[card_ref] = {"admin": admin_id, "choice": req.choice.value, "mode": req.mode,
                                   "decision_ms": req.decision_ms, "at": datetime.now(timezone.utc),
                                   "note": req.note, "reasons": req.reasons, "bulk_id": bulk_id,
                                   "suggestion_shown": req.suggestion_shown,
                                   "suggestion_accepted": req.suggestion_accepted,
                                   "suggested": self.suggested.get(card_ref)}
        if req.mode == "rapid" and is_audit_sampled(card_ref):
            self.audits[card_ref] = {"first_admin": admin_id, "first_choice": req.choice.value}
        out = DecisionResolveResult(card_ref=card_ref, choice=req.choice, results=results)
        self.idem[(admin_id, idempotency_key)] = (rh, out)
        return out, False

    async def bulk(self, admin_id: UUID, idempotency_key: str | None, req: BulkRequest) -> BulkResult:
        self._maybe_fail()
        from corpus.core.review.decisions import BULK_DISAGREEMENT_CHOICES, BULK_MAX, check_choice
        if not req.dry_run and (idempotency_key is None or not 1 <= len(idempotency_key) <= 128):
            raise InvalidPayload("Idempotency-Key must be 1..128 characters")
        check_choice(req.filter.kind, req.choice, req.note or ("dry run" if req.dry_run else ""))
        if req.filter.kind == CardType.DISAGREEMENT and req.choice not in BULK_DISAGREEMENT_CHOICES:
            raise InvalidPayload("a bulk action on disagreement cards accepts only both_fine or both_wrong")
        ns = uuid.uuid5(uuid.NAMESPACE_URL, idempotency_key or "dry-run")
        bulk_id = uuid.uuid5(ns, _h("bulk", req.model_dump(mode="json", exclude={"dry_run"})))
        todo = sorted((c for c in self.cards.values() if self._match(
            c, admin_id, req.filter.project_id, req.filter.labeler_id, req.filter.kind)
            and (req.filter.class_pair is None or req.filter.class_pair in c.class_pairs)),
            key=lambda c: c.created_at)
        if req.dry_run:
            todo = todo[:BULK_MAX + 1]
            return BulkResult(count=len(todo), resolved=0, replayed=0, failed=0, items=[], dry_run=True,
                              capped=len(todo) > BULK_MAX, preview=[self._public(c) for c in todo[:6]])
        done = [r for r, v in self.resolved.items() if v.get("bulk_id") == bulk_id]
        count = len(todo) + len(done)
        if count != req.expected_count:
            raise InvalidState(f"bulk count is {count}, expected {req.expected_count}")
        items = [BulkItemResult(card_ref=r, status="replayed") for r in sorted(done)]
        for c in todo:
            try:
                out, rep = await self.resolve(admin_id, c.card_ref, str(uuid.uuid5(ns, c.card_ref)),
                                              DecisionResolveRequest(choice=req.choice, note=req.note, mode="bulk"),
                                              bulk_id=bulk_id)
                items.append(BulkItemResult(card_ref=c.card_ref, status="replayed" if rep else "resolved",
                                            results=out.results))
            except (InvalidState, WorkerNotAllowed, InvalidPayload) as e:
                items.append(BulkItemResult(card_ref=c.card_ref, status="failed", error_code=e.code.value,
                                            message=str(e)))
        return BulkResult(count=count, resolved=sum(i.status == "resolved" for i in items),
                          replayed=sum(i.status == "replayed" for i in items),
                          failed=sum(i.status == "failed" for i in items), items=items)

    async def get_dispute(self, dispute_ref_: str) -> DisputeDetail:
        self._maybe_fail()
        for c in self.cards.values():
            if dispute_ref_ in c.dispute_refs:
                d = self.admin.disputes[dispute_ref_]
                res = self.resolved.get(c.card_ref)
                card = self._public(c)
                if res is not None:
                    card = card.model_copy(update={"resolution": CardResolution(
                        choice=res["choice"], resolved_by=res["admin"], note=res["note"], reasons=res["reasons"],
                        mode=res["mode"], resolved_at=res["at"],
                        resolutions={r: self.admin.disputes[r].resolution for r in c.dispute_refs})})
                return DisputeDetail(dispute=d, card=card)
        raise NotFound(f"dispute {dispute_ref_}")

    async def list_resolved_disputes(self, limit: int = 50, cursor: str | None = None,
                                     kind: DisputeKind | None = None) -> DisputePage:
        self._maybe_fail()
        rows = sorted((d for d in self.admin.disputes.values() if d.state == "resolved"
                       and (kind is None or d.kind == kind)),
                      key=lambda d: (d.resolved_at, d.dispute_ref), reverse=True)
        if cursor:
            try:
                ts, ref = cursor.split("|", 1)
                rows = [d for d in rows if (d.resolved_at.isoformat(), d.dispute_ref) < (ts, ref)]
            except ValueError:
                raise InvalidPayload("bad cursor") from None
        page = rows[:limit]
        nxt = f"{page[-1].resolved_at.isoformat()}|{page[-1].dispute_ref}" if len(rows) > limit and page else None
        counts = None
        if not cursor:
            counts = {k.value: 0 for k in DisputeKind}
            for d in self.admin.disputes.values():
                if d.state == "resolved":
                    counts[d.kind.value] += 1
        return DisputePage(items=page, next_cursor=nxt, counts_by_kind=counts)

    async def stats(self) -> ResolveStats:
        self._maybe_fail()
        import statistics
        queue = {t.value: 0 for t in CardType}
        for c in self.cards.values():
            if self._is_open(c.card_ref):
                queue[c.card_type.value] += 1
        queue["total"] = sum(queue.values())
        times = [v["decision_ms"] for v in self.resolved.values() if v["decision_ms"] is not None]
        shown = [v for v in self.resolved.values() if v["suggestion_shown"] is not None]
        acc = sum(bool(v["suggestion_accepted"]) for v in shown)
        made = [v for v in self.resolved.values() if v.get("suggested")]
        settled = [a for a in self.audits.values() if a.get("second_admin") is not None]
        agreed = sum(bool(a["agreed"]) for a in settled)
        return ResolveStats(
            resolved_cards=len(self.resolved), median_decision_ms=int(statistics.median(times)) if times else None,
            queue=queue, suggestions_shown=len(shown), suggestions_accepted=acc,
            suggestion_acceptance=acc / len(shown) if shown else None,
            suggestions_made=len(made), suggestions_matched=sum(v["suggested"] == v["choice"] for v in made),
            suggestion_accuracy=(sum(v["suggested"] == v["choice"] for v in made) / len(made)) if made else None,
            audits_settled=len(settled),
            audits_agreed=agreed, admin_agreement_rate=agreed / len(settled) if settled else None,
            audits_open=len(self.audits) - len(settled),
            recent_audit_disagreements=[
                AuditDisagreement(card_ref=r, first_admin=a["first_admin"], first_choice=a["first_choice"],
                                  second_admin=a["second_admin"], second_choice=a["second_choice"],
                                  settled_at=a["settled_at"]) for r, a in self.audits.items()
                if a.get("second_admin") is not None and not a["agreed"]],
            reviewers=self.reviewer_stats)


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


class FakeProjectService(_Faulty):
    """In-memory `ProjectService` with the same rules as PgProjectService (decisions.md #51).
    `used_classes[project_id]` stands in for the shard scan of labels naming a class."""

    def __init__(self) -> None:
        self.projects: dict[UUID, ProjectConfig] = {}
        self.used_classes: dict[UUID, set[str]] = {}
        self.sidecars: dict[str, dict] = {}

    async def create(self, admin_id: UUID, idempotency_key: str,
                     req: ProjectCreate) -> tuple[ProjectConfig, bool]:
        self._maybe_fail()
        from corpus.core.projects import PROJECT_NS
        key = (req.schema_id, req.schema_version)
        if key not in SCHEMAS:
            raise InvalidPayload(f"unknown task schema {key[0]}@{key[1]}")
        if req.comparer is not None and req.comparer != DEFAULT_COMPARER[key]:
            raise InvalidPayload(f"{key[0]}@{key[1]} projects are scored with {DEFAULT_COMPARER[key]}")
        pid = req.project_id or uuid.uuid5(PROJECT_NS, f"{admin_id}:{idempotency_key}")
        cfg = ProjectConfig(
            project_id=pid, name=req.name, schema_id=req.schema_id,
            schema_version=req.schema_version, double_label_rate=req.double_label_rate,
            spot_check_rate=req.spot_check_rate, trial_size=req.trial_size,
            comparer=DEFAULT_COMPARER[key], comparer_params=req.comparer_params,
            lease_seconds=req.lease_seconds, classes=req.classes,
            instructions_md=req.instructions_md,
            multi_label=req.multi_label if req.multi_label is not None else key == ("classify", 2),
            status=req.status, vendor=req.vendor, updated_at=datetime.now(timezone.utc))
        check_project_config(cfg)
        if pid in self.projects:
            old = self.projects[pid]
            if (old.name, old.schema_id, old.schema_version) != (cfg.name, cfg.schema_id,
                                                                 cfg.schema_version):
                raise IdempotencyConflict(f"project {pid} already exists")
            return old, True
        self.projects[pid] = cfg
        return cfg, False

    async def list(self, status: str | None = None) -> list[ProjectConfig]:
        self._maybe_fail()
        return [p for p in self.projects.values() if status is None or p.status == status]

    async def get(self, project_id: UUID) -> ProjectConfig:
        self._maybe_fail()
        if project_id not in self.projects:
            raise NotFound(f"project {project_id}")
        return self.projects[project_id]

    async def patch(self, admin_id: UUID, project_id: UUID, req: ProjectPatch) -> ProjectConfig:
        self._maybe_fail()
        cur = await self.get(project_id)
        sent = req.model_fields_set
        for f in ("schema_id", "schema_version", "comparer", "multi_label"):
            if f in sent and getattr(req, f) is not None and getattr(req, f) != getattr(cur, f):
                raise InvalidPayload(f"{f} cannot change after a project is created")
        upd = {}
        for f in ("name", "instructions_md", "classes", "class_examples", "double_label_rate",
                  "spot_check_rate", "trial_size", "lease_seconds", "comparer_params", "status",
                  "vendor"):
            if f in sent:
                if getattr(req, f) is None and f != "vendor":
                    raise InvalidPayload(f"{f} may not be null")
                upd[f] = getattr(req, f)
        new = ProjectConfig.model_validate(cur.model_copy(update=upd).model_dump())
        skip = {"config_version", "updated_at"}
        if new.model_dump(mode="json", exclude=skip) == cur.model_dump(mode="json", exclude=skip):
            return cur
        if req.expected_config_version is not None and req.expected_config_version != cur.config_version:
            raise InvalidState(f"project config_version is {cur.config_version}")
        if new.status == "draft" and cur.status != "draft":
            raise InvalidState("a project cannot go back to draft")
        if new.trial_size != cur.trial_size and cur.status != "draft":
            raise InvalidState("trial_size can change only while the project is a draft")
        if "class_examples" in upd:
            for cid, ex in new.class_examples.items():
                old = cur.class_examples.get(cid, ClassExamples())
                if not set(ex.positive) <= set(old.positive) or not set(ex.negative) <= set(old.negative):
                    raise InvalidPayload("class example images are added through the upload route")
        kept = {c.id for c in new.classes}
        for c in cur.classes:
            if c.id not in kept and c.id in self.used_classes.get(project_id, set()):
                raise ClassInUse(f"class {c.id!r} is used by labels of this project")
        new = new.model_copy(update={
            "class_examples": {c: e for c, e in new.class_examples.items() if c in kept},
            "config_version": cur.config_version + 1, "updated_at": datetime.now(timezone.utc)})
        check_project_config(new)
        self.projects[project_id] = new
        return new

    async def gold_upload(self, project_id: UUID, req: GoldUploadRequest) -> UploadTicket:
        self._maybe_fail()
        p = await self.get(project_id)
        validate_payload(p.schema_id, p.schema_version, req.gold_answer)
        validate_for_project(p, req.gold_answer)
        key = f"gold/{project_id}/{req.sha256}"
        self.sidecars[key + ".gold.json"] = req.gold_answer
        return UploadTicket(
            key=key, upload_url=f"https://fake-s3.local/drop/{key}?sig=fake",
            headers={"Content-Type": req.content_type, "x-amz-meta-sha256": req.sha256,
                     "x-amz-meta-project_id": str(project_id)},
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=15))

    async def class_example_upload(self, project_id: UUID,
                                   req: ClassExampleUploadRequest) -> ClassExampleTicket:
        self._maybe_fail()
        p = await self.get(project_id)
        if req.class_id not in {c.id for c in p.classes}:
            raise InvalidPayload(f"{req.class_id!r} is not a class of this project")
        ex = p.class_examples.get(req.class_id, ClassExamples())
        keys = list(getattr(ex, req.kind))
        if len(keys) >= 3:
            raise InvalidState(f"class {req.class_id!r} already has 3 {req.kind} examples")
        key = f"class-examples/{project_id}/{uuid.uuid4().hex}.{req.content_type.split('/')[1]}"
        ex = ex.model_copy(update={req.kind: [*keys, key]})
        p = p.model_copy(update={"class_examples": {**p.class_examples, req.class_id: ex},
                                 "config_version": p.config_version + 1})
        self.projects[project_id] = p
        return ClassExampleTicket(
            key=key, upload_url=f"https://fake-s3.local/media/{key}?sig=fake",
            headers={"Content-Type": req.content_type}, class_id=req.class_id, kind=req.kind,
            config_version=p.config_version,
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=15))


class FakeWorkerService(_Faulty):
    """In-memory `WorkerService` with the same rules as PgWorkerService / PgLadder.admin_set_status
    (decisions.md #68-#80): the transition table, notes, expected version, saga-already-active,
    reinstate needing fresh gold, idempotent replay, 403 on self, timezone once, feedback that never
    shows a reviewer or a gold answer. Status lives in the FakeLadder."""

    def __init__(self, ladder: "FakeLadder") -> None:
        self.ladder = ladder
        self.meta: dict[UUID, dict[str, Any]] = {}
        self.sagas: dict[UUID, list[SagaSummary]] = {}
        self.history_rows: dict[UUID, list[HistoryEntry]] = {}
        self.feedback_rows: dict[UUID, list[FeedbackItem]] = {}
        self.feedback_details: dict[str, FeedbackDetail] = {}   # task_ref -> detail (owner = feedback_owner)
        self.feedback_owner: dict[str, UUID] = {}
        self.reviewer_items: dict[UUID, list[ReviewerCallItem]] = {}
        self.recent: dict[UUID, list[RecentLabel]] = {}
        self.today_counts: dict[UUID, tuple[int, int, int]] = {}
        self.unseen_gold = 100            # gold assets this fake's workers have not seen
        self.trial_size = 20
        self.idem: dict[tuple[UUID, str], tuple[str, UUID, WorkerActionResult]] = {}
        self.projects: set[UUID] = set()  # project ids `me(project_id=...)` knows (empty = any)

    # ---- test / demo hooks
    def add_worker(self, worker_id: UUID | None = None, name: str = "Worker", country: str = "US",
                   status: WorkerStatus = WorkerStatus.STANDARD, flagged: bool = False,
                   checks_passed: int = 0, checks_failed: int = 0, trial_passes: int = 0,
                   reviewer: ReviewerSummary | None = None, created_at: datetime | None = None) -> UUID:
        wid = worker_id or uuid.uuid4()
        self.ladder.workers[wid] = WorkerStatusView(
            worker_id=wid, status=status, status_version=1, flagged=flagged, trial_passes=trial_passes,
            checks_passed=checks_passed, checks_failed=checks_failed)
        self.meta[wid] = {"display_name": name, "country": country, "timezone": None, "reviewer": reviewer,
                          "created_at": created_at or datetime.now(timezone.utc), "seen_at": None}
        return wid

    def _w(self, worker_id: UUID) -> WorkerStatusView:
        if worker_id not in self.ladder.workers:
            raise NotFound(f"worker {worker_id}")
        return self.ladder.workers[worker_id]

    def _meta(self, worker_id: UUID) -> dict[str, Any]:
        return self.meta.setdefault(worker_id, {"display_name": "Worker", "country": "US", "timezone": None,
                                                "reviewer": None, "created_at": datetime.now(timezone.utc),
                                                "seen_at": None})

    def _item(self, w: WorkerStatusView) -> WorkerListItem:
        m = self._meta(w.worker_id)
        done = w.checks_passed + w.checks_failed
        active = [x for x in self.sagas.get(w.worker_id, []) if x.state in ("running", "waiting_results")]
        return WorkerListItem(
            worker_id=w.worker_id, display_name=m["display_name"], country=m["country"], status=w.status,
            status_version=w.status_version, flagged=w.flagged, trial_passes=w.trial_passes,
            checks_passed=w.checks_passed, checks_failed=w.checks_failed,
            fail_rate=(w.checks_failed / done) if done else None, created_at=m["created_at"],
            reviewer=m["reviewer"], saga=active[-1] if active else None)

    async def list_workers(self, *, status: WorkerStatus | None = None, country: str | None = None,
                           q: str | None = None, flagged: bool | None = None, limit: int = 50,
                           cursor: str | None = None) -> WorkerPage:
        self._maybe_fail()
        if country is not None and country not in ("US", "MX", "CO", "OTHER"):
            raise InvalidPayload("country must be US, MX, CO or OTHER")
        items = [self._item(w) for w in self.ladder.workers.values()]
        items = [i for i in items if (status is None or i.status == status)
                 and (country is None or i.country == country)
                 and (flagged is None or i.flagged == flagged)
                 and (not q or q.lower() in i.display_name.lower() or q == str(i.worker_id))]
        items.sort(key=lambda i: (i.created_at, str(i.worker_id)), reverse=True)
        start = 0
        if cursor:
            try:
                start = int(cursor)
            except ValueError:
                raise InvalidPayload("bad cursor") from None
        page = items[start:start + limit]
        return WorkerPage(items=page, next_cursor=str(start + limit) if start + limit < len(items) else None)

    async def get_worker_detail(self, worker_id: UUID) -> WorkerDetail:
        self._maybe_fail()
        w = self._w(worker_id)
        item = self._item(w)
        m = self._meta(worker_id)
        return WorkerDetail(
            **item.model_dump(), timezone=m["timezone"], updated_at=m["created_at"], trial_size=self.trial_size,
            checks_total=w.checks_passed + w.checks_failed, labels_total=len(self.recent.get(worker_id, [])),
            labels_7d=len(self.recent.get(worker_id, [])), open_disputes=0,
            sagas=list(reversed(self.sagas.get(worker_id, [])))[:5],
            recent_labels=self.recent.get(worker_id, [])[:20],
            recent_facts=[e for e in self.history_rows.get(worker_id, []) if not e.kind.startswith("saga")][:10],
            allowed_actions=_allowed_actions(w.status))

    async def history(self, worker_id: UUID, limit: int = 50, cursor: str | None = None) -> HistoryPage:
        self._maybe_fail()
        self._w(worker_id)
        rows = sorted(self.history_rows.get(worker_id, []), key=lambda e: (e.at, e.entry_id), reverse=True)
        start = int(cursor) if cursor else 0
        return HistoryPage(items=rows[start:start + limit],
                           next_cursor=str(start + limit) if start + limit < len(rows) else None)

    async def set_status(self, admin_id: UUID, worker_id: UUID, idempotency_key: str,
                         req: WorkerStatusAction) -> tuple[WorkerActionResult, bool]:
        from corpus.identity.ladder import PgLadder
        self._maybe_fail()
        if admin_id == worker_id:
            raise WorkerNotAllowed("an admin cannot change their own worker status")
        note = req.note.strip()
        if not note:
            raise InvalidPayload("a note is required")
        if req.clear_flag and req.action not in (WorkerAction.REINSTATE, WorkerAction.PROMOTE):
            raise InvalidPayload("clear_flag only goes with reinstate or promote")
        rh = _h(worker_id, req.model_dump(mode="json"))
        hit = self.idem.get((admin_id, idempotency_key))
        if hit:
            if hit[0] != rh or hit[1] != worker_id:
                raise IdempotencyConflict("this Idempotency-Key was used for a different request")
            return hit[2], True
        w = self._w(worker_id)
        if w.status_version != req.expected_status_version:
            raise InvalidState(f"the worker's status changed (version {w.status_version}, you saw "
                               f"{req.expected_status_version}): reload and try again")
        frm = w.status
        allowed = _allowed_actions(frm)
        if req.action not in allowed:
            raise InvalidState(f"{req.action.value} is not possible for a {frm.value} worker "
                               f"(allowed: {', '.join(a.value for a in allowed) or 'none'})")
        saga_kind = {WorkerAction.PROBATION: "probation_recheck", WorkerAction.CUT_OFF: "cutoff_recheck"}.get(req.action)
        if saga_kind and any(x.kind == saga_kind and x.state in ("running", "waiting_results")
                             for x in self.sagas.get(worker_id, [])):
            raise InvalidState(f"a {saga_kind.replace('_', ' ')} is already running for this worker: "
                               "wait for it to finish")
        to, flagged, reset = PgLadder._plan(req.action, frm, None, req.clear_flag)
        if reset and self.unseen_gold < self.trial_size:
            from corpus.common.errors import NotEnoughGold
            raise NotEnoughGold(f"reinstate needs {self.trial_size} unseen gold assets for this worker; "
                                f"only {self.unseen_gold} are left. Upload more gold first.")
        now = datetime.now(timezone.utc)
        msg = PgLadder._message(req.action, frm, to, self._meta(worker_id)["display_name"])
        saga = None
        if saga_kind:
            saga = SagaSummary(saga_id=uuid.uuid4(), kind=saga_kind, state="running", queued=0, passed=0,
                               failed=0, created_at=now, updated_at=now)
            self.sagas.setdefault(worker_id, []).append(saga)
        new = w.model_copy(update={"status": to, "status_version": w.status_version + 1,
                                   "flagged": w.flagged if flagged is None else flagged,
                                   "trial_passes": 0 if reset else w.trial_passes})
        self.ladder.workers[worker_id] = new
        self.history_rows.setdefault(worker_id, []).append(HistoryEntry(
            entry_id=str(uuid.uuid4()), at=now, kind="admin_override", action=req.action, admin_id=admin_id,
            note=note, from_status=frm, to_status=to, reason="admin_override",
            saga_id=saga.saga_id if saga else None, detail={"status_version": new.status_version}))
        if reset:
            self.unseen_gold -= self.trial_size
        res = WorkerActionResult(action=req.action, from_status=frm, to_status=to, saga=saga, message=msg,
                                 worker=self._item(new))
        self.idem[(admin_id, idempotency_key)] = (rh, worker_id, res)
        return res, False

    # ---- labeler side
    async def me(self, worker_id: UUID, project_id: UUID | None = None) -> WorkerMe:
        self._maybe_fail()
        w = self._w(worker_id)
        if project_id is not None and self.projects and project_id not in self.projects:
            raise NotFound(f"project {project_id}")
        m = self._meta(worker_id)
        tz = m["timezone"] or "UTC"
        today = datetime.now(ZoneInfo(tz)).date().isoformat()
        n, ok, fixed = self.today_counts.get(worker_id, (0, 0, 0))
        un, cu = self._unseen(worker_id)
        return WorkerMe(**w.model_dump(), timezone=m["timezone"],
                        trial_size=self.trial_size if project_id else None, today=today, labels_today=n,
                        approved_today=ok, corrected_today=fixed, feedback_unseen=un, corrections_unseen=cu)

    def _unseen(self, worker_id: UUID) -> tuple[int, int]:
        seen = self._meta(worker_id)["seen_at"]
        rows = [f for f in self.feedback_rows.get(worker_id, []) if seen is None or f.updated_at > seen]
        return len(rows), len([f for f in rows if f.source == "correction" or f.outcome == "corrected"])

    async def set_timezone(self, worker_id: UUID, tz: str) -> TimezoneResult:
        self._maybe_fail()
        self._w(worker_id)
        try:
            ZoneInfo(tz.strip())
        except Exception:  # noqa: BLE001
            raise InvalidPayload(f"{tz!r} is not an IANA time zone name (e.g. America/Bogota)") from None
        m = self._meta(worker_id)
        if m["timezone"] is None:
            m["timezone"] = tz.strip()
        elif m["timezone"] != tz.strip():
            raise InvalidState(f"the time zone is already set to {m['timezone']}")
        return TimezoneResult(timezone=m["timezone"])

    def add_feedback(self, worker_id: UUID, task_ref_: str, source: str = "correction",
                     outcome: str = "corrected", severity: str | None = "minor",
                     detail: FeedbackDetail | None = None) -> FeedbackItem:
        now = datetime.now(timezone.utc)
        item = FeedbackItem(feedback_id=uuid.uuid4(), task_ref=task_ref_, created_at=now, updated_at=now,
                            source=source, outcome=outcome, severity=severity, seen=False,
                            has_detail=source != "gold")
        self.feedback_rows.setdefault(worker_id, []).append(item)
        if detail is not None:
            self.feedback_details[task_ref_] = detail
            self.feedback_owner[task_ref_] = worker_id
        return item

    async def feedback(self, worker_id: UUID, limit: int = 20, cursor: str | None = None) -> FeedbackPage:
        self._maybe_fail()
        self._w(worker_id)
        seen = self._meta(worker_id)["seen_at"]
        rows = sorted(self.feedback_rows.get(worker_id, []), key=lambda f: (f.updated_at, str(f.feedback_id)),
                      reverse=True)
        start = int(cursor) if cursor else 0
        page = [f.model_copy(update={"seen": seen is not None and f.updated_at <= seen})
                for f in rows[start:start + limit]]
        un, cu = self._unseen(worker_id)
        return FeedbackPage(items=page, next_cursor=str(start + limit) if start + limit < len(rows) else None,
                            unseen=un, corrections_unseen=cu)

    async def mark_feedback_seen(self, worker_id: UUID, up_to: datetime | None = None) -> FeedbackSeenResult:
        self._maybe_fail()
        self._w(worker_id)
        at = up_to or datetime.now(timezone.utc)
        m = self._meta(worker_id)
        m["seen_at"] = max(at, m["seen_at"]) if m["seen_at"] else at
        return FeedbackSeenResult(seen_at=m["seen_at"], unseen=self._unseen(worker_id)[0])

    async def feedback_detail(self, worker_id: UUID, task_ref_: str) -> FeedbackDetail:
        self._maybe_fail()
        d = self.feedback_details.get(task_ref_)
        if d is None or self.feedback_owner.get(task_ref_) != worker_id or d.feedback.source == "gold":
            raise NotFound(f"no feedback for task {task_ref_}")
        return d

    async def reviewer_calls(self, worker_id: UUID, limit: int = 20, cursor: str | None = None) -> ReviewerCalls:
        self._maybe_fail()
        w = self._w(worker_id)
        m = self._meta(worker_id)
        if w.status != WorkerStatus.REVIEWER and not m["reviewer"]:
            raise WorkerNotAllowed("only reviewers have calls")
        rows = self.reviewer_items.get(worker_id, [])
        start = int(cursor) if cursor else 0
        return ReviewerCalls(summary=m["reviewer"] or ReviewerSummary(), items=rows[start:start + limit],
                             next_cursor=str(start + limit) if start + limit < len(rows) else None)


def _allowed_actions(status: WorkerStatus) -> list[WorkerAction]:
    from corpus.identity.ladder import PgLadder
    return PgLadder.allowed_actions(status)


class FakeProgressService(_Faulty):
    """In-memory `ProgressService`: the same shape and rules as PgProgressService from `counts`
    (project_id -> {state: n}), `assets`, `pairs` (project_id -> (compared, agreed)), `days`
    (project_id -> {date: labels}) that a test sets. Projects come from the FakeProjectService."""

    def __init__(self, projects: "FakeProjectService") -> None:
        self.projects = projects
        self.counts: dict[UUID, dict[str, int]] = {}
        self.assets: dict[UUID, int] = {}
        self.pairs: dict[UUID, tuple[int, int]] = {}
        self.days: dict[UUID, dict[Any, int]] = {}
        self.calls = 0

    async def progress(self, *, project_id: UUID | None = None, days: int = 14) -> ProgressReport:
        self._maybe_fail()
        from corpus.core.progress import rate, zero_filled_days
        self.calls += 1
        now = datetime.now(timezone.utc)
        today = now.date()
        by_vendor: dict[str | None, list[ProjectProgress]] = {}
        agreed_of: dict[UUID, int] = {}
        for p in self.projects.projects.values():
            if project_id is not None and p.project_id != project_id:
                continue
            t = {s: self.counts.get(p.project_id, {}).get(s, 0) for s in TASK_STATES}
            n, ag = self.pairs.get(p.project_id, (0, 0))
            agreed_of[p.project_id] = ag
            by_vendor.setdefault(p.vendor or None, []).append(ProjectProgress(
                project_id=p.project_id, name=p.name, vendor=p.vendor or None, status=p.status,
                assets=self.assets.get(p.project_id, 0), tasks=t, tasks_total=sum(t.values()),
                approval_rate=rate(t["approved"], t["approved"] + t["rejected"]),
                agreement_rate=rate(ag, n), pairs_compared=n,
                labels_per_day=zero_filled_days(self.days.get(p.project_id, {}), today, days)))
        vendors = []
        for v in sorted(by_vendor, key=lambda x: (x is None, (x or "").lower())):
            ps = by_vendor[v]
            t = {s: sum(p.tasks[s] for p in ps) for s in TASK_STATES}
            n = sum(p.pairs_compared for p in ps)
            merged = [ProgressDay(day=d.day, labels=sum(p.labels_per_day[i].labels for p in ps))
                      for i, d in enumerate(ps[0].labels_per_day)]
            vendors.append(VendorProgress(
                vendor=v, assets=sum(p.assets for p in ps), tasks=t, tasks_total=sum(t.values()),
                approval_rate=rate(t["approved"], t["approved"] + t["rejected"]),
                agreement_rate=rate(sum(agreed_of[p.project_id] for p in ps), n), pairs_compared=n,
                labels_per_day=merged, projects=ps))
        return ProgressReport(generated_at=now, window_days=days, buckets_read=4096, vendors=vendors)


class FakeExportService(_Faulty):
    """In-memory `ExportService` with the job rules of PgExportService: one active job per project
    (409), a retried key returns the same job, `advance(job_id)` moves queued -> running -> done."""

    def __init__(self, projects: "FakeProjectService") -> None:
        self.projects = projects
        self.jobs: dict[UUID, ExportJob] = {}
        self.keys: dict[tuple[UUID, str], UUID] = {}

    async def create(self, admin_id: UUID, idempotency_key: str, req: ExportRequest) -> tuple[ExportJob, bool]:
        self._maybe_fail()
        if req.project_id not in self.projects.projects:
            raise NotFound(f"project {req.project_id}")
        jid = self.keys.get((admin_id, idempotency_key))
        if jid is not None:
            if self.jobs[jid].project_id != req.project_id:
                raise IdempotencyConflict("this Idempotency-Key was used for another project")
            return self.jobs[jid], True
        active = [j for j in self.jobs.values() if j.project_id == req.project_id and j.status in ("queued", "running")]
        if active:
            raise InvalidState(f"an export of this project is already running (job {active[0].job_id})")
        job = ExportJob(job_id=uuid.uuid4(), project_id=req.project_id, status="queued",
                        created_at=datetime.now(timezone.utc), buckets_total=4096)
        self.jobs[job.job_id] = job
        self.keys[(admin_id, idempotency_key)] = job.job_id
        return job, False

    def advance(self, job_id: UUID, *, fail: str | None = None) -> ExportJob:
        j = self.jobs[job_id]
        now = datetime.now(timezone.utc)
        if j.status == "queued":
            j = j.model_copy(update={"status": "running", "started_at": now, "buckets_done": 2048, "rows": 10, "bytes": 4000})
        elif j.status == "running":
            if fail:
                j = j.model_copy(update={"status": "failed", "finished_at": now, "error": fail})
            else:
                j = j.model_copy(update={"status": "done", "finished_at": now, "buckets_done": 4096, "rows": 20, "bytes": 8000})
        self.jobs[job_id] = j
        return j

    def _view(self, j: ExportJob) -> ExportJob:
        if j.status != "done":
            return j
        return j.model_copy(update={
            "file_name": f"corpus-export-{str(j.project_id)[:8]}-v1.jsonl",
            "download_url": f"http://127.0.0.1:16832/corpus-media/exports/{j.project_id}/{j.job_id}.jsonl?X-Amz-Expires=900",
            "download_expires_at": datetime.now(timezone.utc) + timedelta(minutes=15)})

    async def get(self, job_id: UUID) -> ExportJob:
        self._maybe_fail()
        if job_id not in self.jobs:
            raise NotFound(f"export job {job_id}")
        return self._view(self.jobs[job_id])

    async def list(self, project_id: UUID | None = None, limit: int = 20) -> ExportList:
        self._maybe_fail()
        js = [self._view(j) for j in sorted(self.jobs.values(), key=lambda j: j.created_at, reverse=True)
              if project_id is None or j.project_id == project_id]
        return ExportList(jobs=js[:max(1, min(limit, 50))])


class FakeRouter:
    async def shard_for_bucket(self, bucket: int) -> str:
        return f"shard-{bucket % 2}"


def make_fake_services() -> Services:
    engine = FakeTaskEngine()
    admin = FakeAdminService()
    ladder = FakeLadder()
    projects = FakeProjectService()
    svc = Services(engine=engine, reviews=FakeReviewService(engine), admin=admin,
                   ladder=ladder, projects=projects, router=FakeRouter(),
                   decisions=FakeDecisionService(admin), workers=FakeWorkerService(ladder),
                   progress=FakeProgressService(projects), exports=FakeExportService(projects))

    async def routing_info() -> dict:
        return {"routing_version": 1, "shards": [{"shard_id": "shard-0", "state": "active", "buckets": 4096}],
                "migrations_in_flight": []}

    async def ready() -> bool:
        return True

    svc.routing_info = routing_info
    svc.ready = ready
    return svc
