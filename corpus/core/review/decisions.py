"""Decision cards and Rapid Resolve (behavior.md §6a, decisions.md #57-#66).

A CARD is one decision over one or two disputes of ONE bucket, so reading it and resolving it are
single-shard transactions:

    GET  /v1/admin/decisions            list_cards   (shard scans merged like list_open_disputes)
    POST /v1/admin/decisions/{c}/hold   hold         (Redis, best effort)
    POST /v1/admin/decisions/{c}/resolve resolve     (bucket_tx; every dispute of the card, or none)
    POST /v1/admin/decisions/bulk       bulk         (filter re-run; one transaction per card)
    GET  /v1/admin/stats/resolve        stats
    GET  /v1/admin/disputes/{ref}       get_dispute  (the card behind one dispute, any state)
    GET  /v1/admin/disputes?state=resolved list_resolved_disputes (keyset)

`suggest(card)` is a pure function; `resolution_for` is the one choice -> resolution table.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import statistics
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator
from uuid import UUID

import asyncpg

from corpus.common import idem
from corpus.common.config import Settings, settings as default_settings
from corpus.common.db import Pools, bucket_read, bucket_tx
from corpus.common.errors import (CorpusError, InvalidPayload, InvalidState, NotFound, Unavailable,
                                  WorkerNotAllowed, WrongShard)
from corpus.common.ids import (card_ref as mk_card_ref, dispute_ref as mk_dispute_ref,
                               parse_card_ref, parse_dispute_ref, task_ref as mk_task_ref,
                               unit_hash)
from corpus.common.projects import get_project
from corpus.contracts.interfaces import (
    BulkItemResult, BulkRequest, BulkResult, CardAsset, CardChoice, CardComparison, CardLabel,
    CardProject, CardResolution, CardReview, CardType, DecisionCard, DecisionChoice,
    DecisionHoldResult, DecisionList, DecisionResolveRequest, DecisionResolveResult,
    DisputeDetail, DisputeKind, DisputePage, DisputeView, LabelerCard, ProjectConfig, Resolution,
    ResolveResult, ResolveStats, ReviewDecision, ReviewerCard, ReviewerStat, AuditDisagreement,
    Suggestion, WorkerStatus)
from corpus.core.review.service import apply_resolution

log = logging.getLogger("corpus.decisions")

AUDIT_RATE = 0.05                 # share of rapid decisions copied, blind, to a second admin (#61)
HOLD_TTL_S = 60
PRESIGN_TTL_S = 900               # card images: 15 minutes
DEFAULT_LIMIT, MAX_LIMIT = 20, 50
CANDIDATE_ROWS = 400              # open disputes read per shard per request (#62)
DEEP_CARDS = 120                  # cards hydrated to filter / sort by class pair (#62)
BULK_MAX = 200
NEAR_MISS = 0.05                  # suggestion rule 1: within 0.05 (absolute) below the threshold
UPHELD_SUGGEST_RATE, UPHELD_SUGGEST_CALLS = 0.95, 50
REVIEWER_FLAG_RATE, REVIEWER_FLAG_MIN_CALLS, REVIEWER_WINDOW = 0.85, 20, 100
STATS_WINDOW_DAYS = 7
ORDERS = ("oldest", "labeler", "class_pair")
SHARD_RELOAD_S = 5.0
OPEN_COUNT_TTL_S = 20.0

# --------------------------------------------------------------------------- choices

_C = DecisionChoice
CHOICES: dict[CardType, list[tuple[DecisionChoice, str, str, bool]]] = {
    CardType.DISAGREEMENT: [(_C.A_RIGHT, "1", "A is right", False), (_C.B_RIGHT, "2", "B is right", False),
                            (_C.BOTH_FINE, "3", "Both fine", False), (_C.BOTH_WRONG, "4", "Both wrong", True)],
    CardType.REVIEW_REJECT: [(_C.UPHOLD, "R", "Uphold reviewer", False), (_C.OVERTURN, "A", "Overturn", False)],
    CardType.MAJOR_FIX: [(_C.USE_CORRECTION, "C", "Use correction", False),
                         (_C.KEEP_ORIGINAL, "A", "Keep original", False),
                         (_C.BOTH_WRONG, "R", "Both wrong", True)],
    CardType.RECHECK_FAIL: [(_C.UPHOLD, "R", "Uphold", False), (_C.OVERTURN, "A", "Overturn", False)],
    CardType.GOLD_FAIL: [(_C.FAIL_STANDS, "R", "Fail stands", False), (_C.PASS_THEM, "A", "Pass them", False),
                         (_C.GOLD_WRONG, "G", "Gold answer is wrong", True)],
}

# choice -> (resolution, gold_wrong) for the single-dispute card types
_SIMPLE: dict[CardType, dict[DecisionChoice, tuple[Resolution, bool]]] = {
    CardType.REVIEW_REJECT: {_C.UPHOLD: (Resolution.REJECT, False), _C.OVERTURN: (Resolution.APPROVE, False)},
    CardType.MAJOR_FIX: {_C.USE_CORRECTION: (Resolution.ACCEPT_CORRECTION, False),
                         _C.KEEP_ORIGINAL: (Resolution.APPROVE, False),
                         _C.BOTH_WRONG: (Resolution.REJECT, False)},
    CardType.RECHECK_FAIL: {_C.UPHOLD: (Resolution.REJECT, False), _C.OVERTURN: (Resolution.APPROVE, False)},
    CardType.GOLD_FAIL: {_C.FAIL_STANDS: (Resolution.REJECT, False), _C.PASS_THEM: (Resolution.APPROVE, False),
                         _C.GOLD_WRONG: (Resolution.APPROVE, True)},
}
# disagreement: choice -> (resolution of A's task, resolution of B's task)
_PAIR: dict[DecisionChoice, tuple[Resolution, Resolution]] = {
    _C.A_RIGHT: (Resolution.APPROVE, Resolution.REJECT), _C.B_RIGHT: (Resolution.REJECT, Resolution.APPROVE),
    _C.BOTH_FINE: (Resolution.APPROVE, Resolution.APPROVE), _C.BOTH_WRONG: (Resolution.REJECT, Resolution.REJECT)}
BULK_DISAGREEMENT_CHOICES = (_C.BOTH_FINE, _C.BOTH_WRONG)


def choices_for(card_type: CardType) -> list[CardChoice]:
    return [CardChoice(id=i, key=k, label=lab, requires_note=n) for i, k, lab, n in CHOICES[card_type]]


def check_choice(card_type: CardType, choice: DecisionChoice, note: str | None) -> None:
    spec = {i: n for i, _, _, n in CHOICES[card_type]}
    if choice not in spec:
        raise InvalidPayload(f"choice {choice.value!r} is not a choice of a {card_type.value} card "
                             f"({', '.join(c.value for c in spec)})")
    if spec[choice] and not (note and note.strip()):
        raise InvalidPayload(f"choice {choice.value!r} needs a note")


def resolution_for(card_type: CardType, choice: DecisionChoice, side: str | None = None
                   ) -> tuple[Resolution, bool]:
    """THE choice -> resolution table (behavior.md §6a). `side` ('A' | 'B') is the dispute's side
    on a disagreement card. Returns (resolution, gold_wrong)."""
    if card_type == CardType.DISAGREEMENT:
        pair = _PAIR[choice]
        return (pair[0] if side == "A" else pair[1]), False
    return _SIMPLE[card_type][choice]


def card_type_of(kind: str, has_correction: bool) -> CardType:
    if kind == DisputeKind.CONSENSUS_DISAGREEMENT.value:
        return CardType.DISAGREEMENT
    if kind == DisputeKind.REVIEW_REJECTED.value:
        return CardType.MAJOR_FIX if has_correction else CardType.REVIEW_REJECT
    if kind == DisputeKind.RECHECK_FAILED.value:
        return CardType.RECHECK_FAIL
    return CardType.GOLD_FAIL


def reviewer_call_upheld(resolution: str, choice: str | None, correction_id: Any) -> bool:
    """Did the admin's decision confirm the reviewer? (decisions.md #63). Used by the ladder."""
    if choice in (_C.USE_CORRECTION.value, _C.UPHOLD.value):
        return True
    if choice in (_C.OVERTURN.value, _C.KEEP_ORIGINAL.value, _C.BOTH_WRONG.value):
        return False
    return resolution == "accept_correction" or (resolution == "reject" and correction_id is None)


# --------------------------------------------------------------------------- suggestions


def suggest_from(card_type: CardType, detail: Any | None, reviewer_calls: int | None,
                 reviewer_upheld_rate: float | None) -> tuple[DecisionChoice, str] | None:
    """The two suggestion rules on plain inputs (so the resolve path and the card build agree)."""
    if card_type == CardType.GOLD_FAIL and detail is not None:
        if detail.threshold is not None and not detail.agreed and 0.0 <= detail.threshold - detail.score <= NEAR_MISS + 1e-9:
            return (_C.PASS_THEM, f"Near miss: {detail.score:.2f} against {detail.threshold:.2f}")
    if card_type == CardType.REVIEW_REJECT and reviewer_upheld_rate is not None and reviewer_calls is not None:
        if reviewer_calls >= UPHELD_SUGGEST_CALLS and reviewer_upheld_rate >= UPHELD_SUGGEST_RATE:
            return (_C.UPHOLD, f"Reviewer upheld {reviewer_upheld_rate * 100:.0f}% of the time ({reviewer_calls} calls)")
    return None


def suggest(card: DecisionCard) -> tuple[DecisionChoice, str] | None:
    """Suggested choice for a card, or None. Pure; two rules, nothing clever (decisions.md #61):

    1. gold_fail whose comparer score is below the threshold by at most 0.05 (absolute, both ends
       inclusive; needs a comparer with a threshold): pass_them, "near miss".
    2. review_reject whose reviewer has >= 50 admin-graded calls and upheld >= 95 %: uphold.
    """
    r = card.review.reviewer if card.review is not None and card.review.reviewer else None
    return suggest_from(card.card_type, card.comparison.detail if card.comparison is not None else None,
                        r.calls if r else None, r.upheld_rate if r else None)


SUGGESTION_RULES = {"pass_them": "near_miss", "uphold": "reviewer_upheld"}


def is_audit_sampled(card_ref: str) -> bool:
    """Deterministic audit sample (decisions.md #61): unit_hash(card_ref + "audit") < 5 %."""
    return unit_hash((card_ref + "audit").encode()) < AUDIT_RATE


# --------------------------------------------------------------------------- SQL predicates

_JOINS = (
    "LEFT JOIN label_versions lv ON lv.task_id = d.task_id "
    "LEFT JOIN reviews rv ON rv.review_id = d.ref_id AND d.kind IN ('review_rejected','recheck_failed') "
    "LEFT JOIN label_corrections lc ON lc.review_id = rv.review_id "
    "LEFT JOIN consensus_pairs cp ON cp.pair_id = d.ref_id AND d.kind = 'consensus_disagreement' ")
_OWNED = ("EXISTS (SELECT 1 FROM owned_buckets ob WHERE ob.bucket = d.bucket AND ob.state = 'active')")
_CARD_KEY = "COALESCE(d.ref_id, d.dispute_id)"
_CARD_TYPE_SQL = (
    "CASE d.kind WHEN 'consensus_disagreement' THEN 'disagreement' "
    "WHEN 'review_rejected' THEN CASE WHEN lc.correction_id IS NULL THEN 'review_reject' ELSE 'major_fix' END "
    "WHEN 'recheck_failed' THEN 'recheck_fail' ELSE 'gold_fail' END")


def open_filter(*, admin: UUID | None, project_id: UUID | None, labeler_id: UUID | None,
                kind: CardType | None) -> tuple[str, list[Any]]:
    """The ONE predicate behind the queue, `queue_size` and the bulk count (so they agree).
    Returns (SQL conditions joined by AND, params numbered from $1)."""
    conds = ["d.state = 'open'", _OWNED]
    args: list[Any] = []
    if kind is not None:
        args.append(kind.value)
        conds.append(f"({_CARD_TYPE_SQL}) = ${len(args)}")
    if project_id is not None:
        args.append(project_id)
        conds.append(f"d.project_id = ${len(args)}")
    if labeler_id is not None:
        args.append(labeler_id)
        n = len(args)
        conds.append(f"(lv.worker_id = ${n} OR cp.first_worker_id = ${n} OR cp.second_worker_id = ${n})")
    if admin is not None:   # never a card about the caller's own work or review (I4)
        args.append(admin)
        n = len(args)
        conds.append(f"lv.worker_id IS DISTINCT FROM ${n} AND rv.reviewer_id IS DISTINCT FROM ${n} "
                     f"AND cp.first_worker_id IS DISTINCT FROM ${n} AND cp.second_worker_id IS DISTINCT FROM ${n}")
    return " AND ".join(conds), args


# --------------------------------------------------------------------------- raw card data


class _Raw:
    """Shard-side rows of one card."""
    __slots__ = ("bucket", "key", "disputes", "labels", "pair", "review", "correction", "asset")

    def __init__(self, bucket: int, key: UUID):
        self.bucket, self.key = bucket, key
        self.disputes: list[asyncpg.Record] = []
        self.labels: dict[UUID, asyncpg.Record] = {}       # task_id -> label
        self.pair: asyncpg.Record | None = None
        self.review: asyncpg.Record | None = None
        self.correction: asyncpg.Record | None = None
        self.asset: asyncpg.Record | None = None

    @property
    def ref(self) -> str:
        return mk_card_ref(self.bucket, self.key)

    @property
    def kind(self) -> str:
        return self.disputes[0]["kind"]

    @property
    def card_type(self) -> CardType:
        return card_type_of(self.kind, self.correction is not None)

    @property
    def open_disputes(self) -> list[asyncpg.Record]:
        return [d for d in self.disputes if d["state"] == "open"]

    def side_of(self, d: asyncpg.Record) -> str | None:
        if self.pair is None:
            return None
        return "A" if d["task_id"] == self.pair["first_task_id"] else "B"

    def person_ids(self) -> set[UUID]:
        ids = {lb["worker_id"] for lb in self.labels.values()}
        if self.review is not None:
            ids.add(self.review["reviewer_id"])
        if self.pair is not None:
            ids |= {self.pair["first_worker_id"], self.pair["second_worker_id"]}
        return ids


async def _load_raw(conn: asyncpg.Connection, groups: list[tuple[int, UUID]]) -> list[_Raw]:
    """Everything the cards need, in a handful of batched queries on ONE connection/snapshot."""
    if not groups:
        return []
    keys = [k for _, k in groups]
    drows = await conn.fetch(
        "SELECT * FROM disputes WHERE dispute_id = ANY($1) OR ref_id = ANY($1) ORDER BY dispute_id", keys)
    raws = {k: _Raw(b, k) for b, k in groups}
    for d in drows:
        k = d["ref_id"] if d["ref_id"] in raws else d["dispute_id"]
        if k in raws and raws[k].bucket == d["bucket"]:
            raws[k].disputes.append(d)
    raws = {k: r for k, r in raws.items() if r.disputes}
    pair_ids = [d["ref_id"] for r in raws.values() for d in r.disputes
                if d["kind"] == "consensus_disagreement" and d["ref_id"]]
    review_ids = [d["ref_id"] for r in raws.values() for d in r.disputes
                  if d["kind"] in ("review_rejected", "recheck_failed") and d["ref_id"]]
    pairs = {p["pair_id"]: p for p in await conn.fetch(
        "SELECT * FROM consensus_pairs WHERE pair_id = ANY($1)", pair_ids)} if pair_ids else {}
    reviews = {r["review_id"]: r for r in await conn.fetch(
        "SELECT * FROM reviews WHERE review_id = ANY($1)", review_ids)} if review_ids else {}
    corrs = {c["review_id"]: c for c in await conn.fetch(
        "SELECT * FROM label_corrections WHERE review_id = ANY($1)", review_ids)} if review_ids else {}
    task_ids = {d["task_id"] for r in raws.values() for d in r.disputes}
    for p in pairs.values():
        task_ids |= {p["first_task_id"], p["second_task_id"]}
    labels = {lb["task_id"]: lb for lb in await conn.fetch(
        "SELECT * FROM label_versions WHERE task_id = ANY($1)", list(task_ids))}
    asset_ids = list({d["asset_id"] for r in raws.values() for d in r.disputes})
    assets = {a["asset_id"]: a for a in await conn.fetch(
        "SELECT asset_id, media_type, width, height, renditions, s3_key, gold_answer FROM assets "
        "WHERE asset_id = ANY($1)", asset_ids)}
    for r in raws.values():
        first = r.disputes[0]
        r.asset = assets.get(first["asset_id"])
        if first["ref_id"] is not None:
            r.pair = pairs.get(first["ref_id"])
            r.review = reviews.get(first["ref_id"])
            r.correction = corrs.get(first["ref_id"])
        tids = {d["task_id"] for d in r.disputes}
        if r.pair is not None:
            tids |= {r.pair["first_task_id"], r.pair["second_task_id"]}
        r.labels = {t: labels[t] for t in tids if t in labels}
    return list(raws.values())


@asynccontextmanager
async def _snapshot(pool: asyncpg.Pool) -> AsyncIterator[asyncpg.Connection]:
    """One consistent read-only snapshot of a shard (REPEATABLE READ)."""
    try:
        conn_cm = pool.acquire()
        conn = await conn_cm.__aenter__()
    except (OSError, asyncpg.PostgresError, asyncio.TimeoutError) as e:
        raise Unavailable(str(e)) from e
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            yield conn
    finally:
        await conn_cm.__aexit__(None, None, None)


def _comparer_params(project: ProjectConfig) -> dict[str, Any]:
    from corpus.core.review.fix import comparer_params
    return comparer_params(project)


def _fallback_project(raw: _Raw) -> ProjectConfig:
    """A project row that does not exist (old fixtures): schema from the label, no classes."""
    from corpus.core.tasks.schemas import DEFAULT_COMPARER
    lb = next(iter(raw.labels.values()), None)
    sid, sver = (lb["schema_id"], lb["schema_version"]) if lb else ("freeform", 1)
    pid = raw.disputes[0]["project_id"] or (lb["project_id"] if lb else uuid.UUID(int=0))
    return ProjectConfig(project_id=pid, name="(project missing)", schema_id=sid, schema_version=sver,
                         comparer=DEFAULT_COMPARER.get((sid, sver), "freeform_exact"))


class PgDecisionService:
    """`DecisionService` (behavior.md §6a)."""

    def __init__(self, pools: Pools, router: Any, redis: Any = None, settings: Settings | None = None):
        self.pools = pools
        self.router = router
        self.redis = redis
        self.settings = settings or default_settings()
        self._shards_loaded = 0.0
        self._open_counts: dict[UUID, tuple[float, int]] = {}

    # ------------------------------------------------------------------ helpers

    async def _shard_ids(self) -> list[str]:
        now = time.monotonic()
        if not self.pools.shard_ids() or now - self._shards_loaded > SHARD_RELOAD_S:
            await self.pools.reload_shards()
            self._shards_loaded = now
        return self.pools.shard_ids()

    def _hold_key(self, card_ref: str) -> str:
        return f"{self.settings.redis_prefix}dhold:{card_ref}"

    async def _held_by_others(self, refs: list[str], admin: UUID) -> set[str]:
        if not refs or self.redis is None:
            return set()
        try:
            vals = await self.redis.mget([self._hold_key(r) for r in refs])
        except Exception:  # noqa: BLE001 — holds are advisory; Redis down = nobody is held
            return set()
        me = str(admin).encode()
        return {r for r, v in zip(refs, vals) if v is not None and (v if isinstance(v, bytes) else v.encode()) != me}

    # ------------------------------------------------------------------ list

    async def list_cards(self, admin_id: UUID, *, order: str = "oldest", project_id: UUID | None = None,
                         labeler_id: UUID | None = None, kind: CardType | None = None,
                         class_pair: str | None = None, limit: int = DEFAULT_LIMIT,
                         exclude: list[str] | None = None) -> DecisionList:
        if order not in ORDERS:
            raise InvalidPayload(f"order must be one of {', '.join(ORDERS)}")
        if class_pair is not None:
            parts = class_pair.split(":")
            if len(parts) != 2 or not all(parts) or parts != sorted(parts):
                raise InvalidPayload("class_pair must be two class ids sorted, joined by ':' (calf:cow)")
        limit = max(1, min(int(limit), MAX_LIMIT))
        excl = set(exclude or [])
        where, args = open_filter(admin=admin_id, project_id=project_id, labeler_id=labeler_id, kind=kind)
        sids = await self._shard_ids()
        cand_sql = (f"SELECT d.dispute_id, d.bucket, d.created_at, {_CARD_KEY} AS card_key, "
                    f"lv.worker_id AS labeler_id FROM disputes d {_JOINS} WHERE {where} "
                    f"ORDER BY d.created_at, d.dispute_id LIMIT {CANDIDATE_ROWS}")
        count_sql = f"SELECT count(DISTINCT {_CARD_KEY}) FROM disputes d {_JOINS} WHERE {where}"

        async def scan(sid: str):
            pool = await self.pools.shard(sid)
            rows, n = await asyncio.gather(pool.fetch(cand_sql, *args), pool.fetchval(count_sql, *args))
            return sid, rows, n

        results = await asyncio.gather(*(scan(s) for s in sids), return_exceptions=True)
        shard_rows: list[tuple[str, list[asyncpg.Record]]] = []
        queue_size, failed = 0, 0
        for res in results:
            if isinstance(res, BaseException):
                if not isinstance(res, (OSError, asyncpg.PostgresError, asyncio.TimeoutError, Unavailable)):
                    raise res
                failed += 1
                continue
            sid, rows, n = res
            shard_rows.append((sid, rows))
            queue_size += n
        if sids and failed == len(sids):
            raise Unavailable("no shard answered")

        # group disputes into cards, oldest first across shards
        groups: dict[tuple[int, UUID], dict[str, Any]] = {}
        for sid, rows in shard_rows:
            for r in rows:
                g = groups.setdefault((r["bucket"], r["card_key"]), {
                    "sid": sid, "created_at": r["created_at"], "dispute_id": r["dispute_id"],
                    "labeler": r["labeler_id"]})
                if (r["created_at"], r["dispute_id"]) < (g["created_at"], g["dispute_id"]):
                    g.update(created_at=r["created_at"], dispute_id=r["dispute_id"])
        ordered = sorted(groups.items(), key=lambda kv: (kv[1]["created_at"], kv[1]["dispute_id"]))
        refs = {k: mk_card_ref(*k) for k, _ in ordered}
        ordered = [(k, g) for k, g in ordered if refs[k] not in excl]
        held = await self._held_by_others([refs[k] for k, _ in ordered[:limit * 4]], admin_id)
        ordered = [(k, g) for k, g in ordered if refs[k] not in held]

        deep = order == "class_pair" or class_pair is not None
        if order == "labeler":
            ordered.sort(key=lambda kv: (str(kv[1]["labeler"]), kv[1]["created_at"], kv[1]["dispute_id"]))
        pick = ordered[:DEEP_CARDS] if deep else ordered[:limit]

        cards = await self._cards_for(pick, admin_id, shard_of={k: g["sid"] for k, g in pick})
        if class_pair is not None:
            cards = [c for c in cards if class_pair in c.class_pairs]
        if order == "class_pair":
            cards.sort(key=lambda c: (",".join(c.class_pairs) or "~", c.created_at))
        cards = cards[:limit]

        # audit cards first (blind second looks), only on an unfiltered queue
        if project_id is None and labeler_id is None and kind is None and class_pair is None:
            audits = await self._audit_cards(admin_id, excl | {c.card_ref for c in cards})
            cards = audits + cards[: max(0, limit - len(audits))]
        return DecisionList(cards=cards, queue_size=queue_size)

    async def _cards_for(self, pick: list[tuple[tuple[int, UUID], dict]], admin_id: UUID | None, *,
                         shard_of: dict[tuple[int, UUID], str], hide: bool = False,
                         audit: bool = False) -> list[DecisionCard]:
        """Hydrate cards (keeps `pick` order). One snapshot per shard."""
        by_shard: dict[str, list[tuple[int, UUID]]] = {}
        for k, _ in pick:
            by_shard.setdefault(shard_of[k], []).append(k)

        async def load(sid: str, ks: list[tuple[int, UUID]]) -> list[_Raw]:
            pool = await self.pools.shard(sid)
            async with _snapshot(pool) as conn:
                owned = {r["bucket"] for r in await conn.fetch(
                    "SELECT bucket FROM owned_buckets WHERE bucket = ANY($1) AND state IN ('active','fenced')",
                    list({b for b, _ in ks}))}
                return await _load_raw(conn, [(b, k) for b, k in ks if b in owned])

        loaded = await asyncio.gather(*(load(s, ks) for s, ks in by_shard.items()), return_exceptions=True)
        raws: dict[tuple[int, UUID], _Raw] = {}
        for res in loaded:
            if isinstance(res, BaseException):
                if not isinstance(res, (OSError, asyncpg.PostgresError, asyncio.TimeoutError, Unavailable)):
                    raise res
                continue      # a shard that went away between scan and read: its cards are skipped
            for r in res:
                raws[(r.bucket, r.key)] = r
        ordered = [raws[k] for k, _ in pick if k in raws]
        return await self.assemble(ordered, hide_resolution=hide, audit=audit)

    # ------------------------------------------------------------------ audit cards

    async def _audit_cards(self, admin_id: UUID, skip: set[str], n: int = 2) -> list[DecisionCard]:
        assert self.pools.identity is not None
        rows = await self.pools.identity.fetch(
            "SELECT card_ref FROM admin_audits WHERE settled_at IS NULL AND first_admin <> $1 "
            "ORDER BY created_at LIMIT $2", admin_id, n + len(skip))
        pick = []
        for r in rows:
            if r["card_ref"] in skip:
                continue
            try:
                bucket, key = parse_card_ref(r["card_ref"])
                sid = await self.router.shard_for_bucket(bucket)
            except Exception:  # noqa: BLE001
                continue
            pick.append(((bucket, key), {"sid": sid}))
        if not pick:
            return []
        cards = await self._cards_for(pick, admin_id, shard_of={k: g["sid"] for k, g in pick},
                                      hide=True, audit=True)
        out = []
        for c in cards:
            who = {lb.worker.worker_id for lb in c.labels if lb.worker} | (
                {c.review.reviewer.worker_id} if c.review and c.review.reviewer else set())
            if admin_id in who or c.state != "resolved":
                continue
            out.append(c)
        return out[:n]

    # ------------------------------------------------------------------ assembling

    async def assemble(self, raws: list[_Raw], *, hide_resolution: bool = False,
                       audit: bool = False) -> list[DecisionCard]:
        assert self.pools.identity is not None
        if not raws:
            return []
        ids: set[UUID] = set()
        for r in raws:
            ids |= r.person_ids()
        people = await self._people(list(ids))
        projects: dict[UUID, ProjectConfig] = {}
        for r in raws:
            pid = r.disputes[0]["project_id"] or next(iter(r.labels.values()))["project_id"]
            if pid not in projects:
                try:
                    projects[pid] = await get_project(self.pools.identity, pid)
                except NotFound:
                    projects[pid] = _fallback_project(r)
        return [self._card(r, projects[r.disputes[0]["project_id"] or next(iter(r.labels.values()))["project_id"]],
                           people, hide_resolution, audit) for r in raws]

    async def _people(self, ids: list[UUID]) -> dict[UUID, dict[str, Any]]:
        """Labeler/reviewer cards for these workers (identity DB + the open-dispute count)."""
        assert self.pools.identity is not None
        if not ids:
            return {}
        idn = self.pools.identity
        rows = await idn.fetch(
            "SELECT w.worker_id, w.display_name, w.status, w.flagged, w.checks_passed, w.checks_failed, "
            "       rs.calls, rs.upheld, rs.overturned, "
            "       (SELECT count(*) FROM (SELECT kind FROM score_events s WHERE s.worker_id = w.worker_id "
            "         AND s.kind IN ('reviewer_upheld','reviewer_overturned') ORDER BY created_at DESC "
            f"        LIMIT {REVIEWER_WINDOW}) x) AS l_calls, "
            "       (SELECT count(*) FROM (SELECT kind FROM score_events s WHERE s.worker_id = w.worker_id "
            "         AND s.kind IN ('reviewer_upheld','reviewer_overturned') ORDER BY created_at DESC "
            f"        LIMIT {REVIEWER_WINDOW}) x WHERE kind = 'reviewer_upheld') AS l_up "
            "FROM workers w LEFT JOIN reviewer_stats rs ON rs.worker_id = w.worker_id "
            "WHERE w.worker_id = ANY($1)", ids)
        fails = {r["worker_id"]: r["n"] for r in await idn.fetch(
            "SELECT worker_id, count(*) AS n FROM score_events WHERE worker_id = ANY($1) AND "
            "kind IN ('check_fail','recheck_fail','gold_fail') AND created_at > now() - interval '7 days' "
            "GROUP BY worker_id", ids)}
        opens = await self._open_counts_for(ids)
        out: dict[UUID, dict[str, Any]] = {}
        for r in rows:
            wid = r["worker_id"]
            done = r["checks_passed"] + r["checks_failed"]
            labeler = LabelerCard(
                worker_id=wid, display_name=r["display_name"], status=WorkerStatus(r["status"]),
                flagged=r["flagged"], agreement_rate=(r["checks_passed"] / done) if done else None,
                checks_passed=r["checks_passed"], checks_failed=r["checks_failed"],
                open_disputes=opens.get(wid, 0), fails_this_week=fails.get(wid, 0))
            calls = r["calls"] or 0
            l_calls, l_up = r["l_calls"] or 0, r["l_up"] or 0
            l_rate = (l_up / l_calls) if l_calls else None
            reviewer = ReviewerCard(
                worker_id=wid, display_name=r["display_name"], calls=calls, upheld=r["upheld"] or 0,
                overturned=r["overturned"] or 0, upheld_rate=((r["upheld"] or 0) / calls) if calls else None,
                last100_calls=l_calls, last100_upheld_rate=l_rate,
                below_threshold=l_rate is not None and l_calls >= REVIEWER_FLAG_MIN_CALLS
                and l_rate < REVIEWER_FLAG_RATE)
            out[wid] = {"labeler": labeler, "reviewer": reviewer}
        return out

    async def _open_counts_for(self, ids: list[UUID]) -> dict[UUID, int]:
        """Open disputes per labeler across shards (cached 20 s: a display number)."""
        now = time.monotonic()
        out: dict[UUID, int] = {}
        need = []
        for w in ids:
            hit = self._open_counts.get(w)
            if hit and now - hit[0] < OPEN_COUNT_TTL_S:
                out[w] = hit[1]
            else:
                need.append(w)
        if need:
            sql = ("SELECT lv.worker_id, count(*) AS n FROM disputes d JOIN label_versions lv "
                   "ON lv.task_id = d.task_id WHERE d.state = 'open' AND lv.worker_id = ANY($1) "
                   f"AND {_OWNED} GROUP BY lv.worker_id")

            async def one(sid: str):
                return await (await self.pools.shard(sid)).fetch(sql, need)

            tot: dict[UUID, int] = {w: 0 for w in need}
            for res in await asyncio.gather(*(one(s) for s in await self._shard_ids()),
                                            return_exceptions=True):
                if isinstance(res, BaseException):
                    continue
                for r in res:
                    tot[r["worker_id"]] += r["n"]
            for w, n in tot.items():
                self._open_counts[w] = (now, n)
                out[w] = n
        return out

    def _comparison(self, raw: _Raw, project: ProjectConfig):
        """(CardComparison | None, score | None) for a card, from the comparer's explain()."""
        from corpus.core.consensus.comparers import get_comparer
        try:
            cmp_ = get_comparer(project.comparer)
            params = _comparer_params(project)
            t = raw.card_type
            if t == CardType.DISAGREEMENT and raw.pair is not None:
                a = raw.labels.get(raw.pair["first_task_id"])
                b = raw.labels.get(raw.pair["second_task_id"])
                if a is not None and b is not None:
                    return (CardComparison(between=("A", "B"), detail=cmp_.explain(a["payload"], b["payload"], params)),
                            float(raw.pair["score"]))
            elif t == CardType.MAJOR_FIX and raw.correction is not None:
                lb = raw.labels.get(raw.disputes[0]["task_id"])
                if lb is not None:
                    return (CardComparison(between=("original", "correction"),
                                           detail=cmp_.explain(lb["payload"], raw.correction["payload"], params)),
                            float(raw.correction["score"]))
            elif t == CardType.GOLD_FAIL and raw.asset is not None and raw.asset["gold_answer"] is not None:
                lb = raw.labels.get(raw.disputes[0]["task_id"])
                if lb is not None:
                    det = cmp_.explain(raw.asset["gold_answer"], lb["payload"], params)
                    return CardComparison(between=("gold", "answer"), detail=det), det.score
        except CorpusError:
            log.warning("explain failed for card %s", raw.ref, exc_info=True)
        return None, None

    def _card(self, raw: _Raw, project: ProjectConfig, people: dict[UUID, dict[str, Any]],
              hide_resolution: bool, audit: bool) -> DecisionCard:
        t = raw.card_type
        ref = raw.ref
        dref = {d["task_id"]: mk_dispute_ref(d["bucket"], d["dispute_id"]) for d in raw.disputes}

        def person(wid: UUID, which: str):
            return people.get(wid, {}).get(which)

        def label(slot: str, task_id: UUID) -> CardLabel | None:
            lb = raw.labels.get(task_id)
            if lb is None:
                return None
            return CardLabel(slot=slot, payload=lb["payload"], schema_id=lb["schema_id"],
                             schema_version=lb["schema_version"], label_id=lb["label_id"],
                             task_ref=mk_task_ref(lb["bucket"], task_id), dispute_ref=dref.get(task_id),
                             created_at=lb["created_at"], worker=person(lb["worker_id"], "labeler"))

        labels: list[CardLabel] = []
        first_task = raw.disputes[0]["task_id"]
        if t == CardType.DISAGREEMENT:
            tasks = ([(raw.pair["first_task_id"], "A"), (raw.pair["second_task_id"], "B")] if raw.pair is not None
                     else [(d["task_id"], s) for d, s in zip(raw.disputes, "AB")])
            labels = [lb for tid, s in tasks if (lb := label(s, tid)) is not None]
        elif t == CardType.GOLD_FAIL:
            lb = label("answer", first_task)
            if lb is not None:
                labels.append(lb)
                gold = raw.asset["gold_answer"] if raw.asset is not None else None
                if gold is not None:
                    labels.append(CardLabel(slot="gold", payload=gold, schema_id=lb.schema_id,
                                            schema_version=lb.schema_version))
        else:
            lb = label("original", first_task)
            if lb is not None:
                labels.append(lb)
            if raw.correction is not None and lb is not None:
                labels.append(CardLabel(
                    slot="correction", payload=raw.correction["payload"], schema_id=lb.schema_id,
                    schema_version=lb.schema_version, created_at=raw.correction["created_at"],
                    reviewer=person(raw.correction["reviewer_id"], "reviewer")))
        review = None
        if raw.review is not None:
            rv = raw.review
            review = CardReview(review_id=rv["review_id"], reviewer=person(rv["reviewer_id"], "reviewer"),
                                decision=ReviewDecision(rv["decision"]), outcome=rv["outcome"],
                                reason=rv["reason"], correction_id=raw.correction["correction_id"]
                                if raw.correction else None, is_recheck=rv["is_recheck"], created_at=rv["created_at"])
        comparison, score = self._comparison(raw, project)
        pairs: set[str] = set()
        if comparison is not None:
            for m in comparison.detail.class_mismatches:
                pairs.add(":".join(sorted((m.a_cls, m.b_cls))))
        open_n = len(raw.open_disputes)
        resolved = open_n == 0
        a = raw.asset
        image = None
        expires = None
        if a is not None:
            key = (a["renditions"] or {}).get("work") or a["s3_key"]
            if key:
                from corpus.common import s3
                image = s3.presign_get(self.settings, s3.media_bucket(self.settings), key, PRESIGN_TTL_S)
                expires = datetime.now(timezone.utc) + timedelta(seconds=PRESIGN_TTL_S)
        asset = CardAsset(asset_id=raw.disputes[0]["asset_id"], media_type=a["media_type"] if a else "image",
                          width=a["width"] if a else None, height=a["height"] if a else None,
                          image_url=image, image_expires_at=expires)
        resolution = None
        if resolved and not hide_resolution:
            done = [d for d in raw.disputes if d["state"] == "resolved"]
            d0 = done[0]
            resolution = CardResolution(
                choice=d0["choice"], resolved_by=d0["resolved_by"],
                resolutions={mk_dispute_ref(d["bucket"], d["dispute_id"]): Resolution(d["resolution"]) for d in done},
                note=d0["resolution_note"], reasons=list(d0["reasons"] or []), mode=d0["mode"],
                resolved_at=d0["resolved_at"])
        card = DecisionCard(
            card_ref=ref, card_type=t, state="resolved" if resolved else "open",
            project=CardProject(project_id=project.project_id, name=project.name, schema_id=project.schema_id,
                                schema_version=project.schema_version, classes=project.classes,
                                instructions_md=project.instructions_md, multi_label=project.multi_label,
                                comparer=project.comparer),
            created_at=min(d["created_at"] for d in raw.disputes),
            dispute_refs=[mk_dispute_ref(d["bucket"], d["dispute_id"]) for d in raw.disputes],
            asset=asset, labels=labels, comparison=comparison, score=score, review=review,
            choices=choices_for(t), class_pairs=sorted(pairs), audit=audit, resolution=resolution)
        if not resolved and not is_audit_sampled(ref):
            s = suggest(card)
            if s is not None:
                card = card.model_copy(update={"suggestion": Suggestion(choice=s[0], reason=s[1])})
        return card

    # ------------------------------------------------------------------ hold

    async def hold(self, admin_id: UUID, card_ref: str) -> DecisionHoldResult:
        try:
            parse_card_ref(card_ref)
        except ValueError:
            raise NotFound(f"card {card_ref!r}") from None
        if self.redis is None:
            return DecisionHoldResult(card_ref=card_ref, held=False, ttl_s=HOLD_TTL_S, skipped=True)
        key, me = self._hold_key(card_ref), str(admin_id)
        try:
            if await self.redis.set(key, me, nx=True, ex=HOLD_TTL_S):
                return DecisionHoldResult(card_ref=card_ref, held=True, held_by=admin_id, ttl_s=HOLD_TTL_S)
            cur = await self.redis.get(key)
            cur = cur.decode() if isinstance(cur, bytes) else cur
            if cur == me:
                await self.redis.expire(key, HOLD_TTL_S)
                return DecisionHoldResult(card_ref=card_ref, held=True, held_by=admin_id, ttl_s=HOLD_TTL_S)
            return DecisionHoldResult(card_ref=card_ref, held=False, held_by=UUID(cur) if cur else None,
                                      ttl_s=HOLD_TTL_S)
        except Exception:  # noqa: BLE001 — best effort
            log.info("hold skipped: Redis unavailable", exc_info=True)
            return DecisionHoldResult(card_ref=card_ref, held=False, ttl_s=HOLD_TTL_S, skipped=True)

    # ------------------------------------------------------------------ resolve

    async def resolve(self, admin_id: UUID, card_ref: str, idempotency_key: str,
                      req: DecisionResolveRequest, *, bulk_id: UUID | None = None
                      ) -> tuple[DecisionResolveResult, bool]:
        try:
            bucket, ckey = parse_card_ref(card_ref)
        except ValueError:
            raise NotFound(f"card {card_ref!r}") from None
        if req.note is not None and "\x00" in req.note:
            raise InvalidPayload("NUL character not allowed in note")
        if any("\x00" in r or not r or len(r) > 64 for r in req.reasons):
            raise InvalidPayload("reasons must be 1..64 chars without NUL")
        if req.audit:
            return await self._resolve_audit(admin_id, card_ref, bucket, ckey, req)
        from corpus.core.review.service import _request_hash
        rh = _request_hash("decision_resolve", card_ref, idempotency_key, req.model_dump(mode="json"))

        async def in_shard(pool: asyncpg.Pool, shard_id: str):
            try:
                async with bucket_tx(pool, bucket) as conn:
                    return await self._resolve_tx(conn, bucket, ckey, card_ref, admin_id, idempotency_key,
                                                  rh, req, bulk_id)
            except asyncpg.exceptions.NoDataFoundError as e:
                raise InvalidState(str(e)) from e

        return await idem.run_idempotent(lambda: self.router.with_bucket(bucket, in_shard))

    async def _resolve_tx(self, conn: asyncpg.Connection, bucket: int, ckey: UUID, card_ref: str,
                          admin_id: UUID, key: str, rh: str, req: DecisionResolveRequest,
                          bulk_id: UUID | None) -> tuple[DecisionResolveResult, bool]:
        replay = await idem.lookup(conn, admin_id, key, rh, bucket=bucket)
        if replay is not None:
            return DecisionResolveResult.model_validate(replay), True
        # Lock every dispute of the card, in dispute_id order (before any task row).
        locked = await conn.fetch(
            "SELECT dispute_id FROM disputes WHERE bucket = $1 AND (dispute_id = $2 OR ref_id = $2) "
            "ORDER BY dispute_id FOR UPDATE", bucket, ckey)
        if not locked:
            raise NotFound(f"card {card_ref}")
        replay = await idem.lookup(conn, admin_id, key, rh, bucket=bucket)
        if replay is not None:
            return DecisionResolveResult.model_validate(replay), True
        raws = await _load_raw(conn, [(bucket, ckey)])
        if not raws:
            raise NotFound(f"card {card_ref}")
        raw = raws[0]
        open_ds = raw.open_disputes
        if not open_ds:
            raise InvalidState(f"card {card_ref} is already resolved")
        ctype = raw.card_type
        check_choice(ctype, req.choice, req.note)
        if ctype == CardType.DISAGREEMENT and raw.pair is None:
            raise InvalidState("disagreement card without its consensus pair")
        features = await self._features(raw)
        if req.speed_nudge:
            features["speed_nudge"] = True
            log.info("speed nudge shown before card %s (admin %s)", card_ref, admin_id)
        meta_base = {"choice": req.choice.value, "card_ref": card_ref, "decision_ms": req.decision_ms,
                     "mode": req.mode, "reasons": req.reasons or None,
                     "suggestion_shown": req.suggestion_shown.value if req.suggestion_shown else None,
                     "suggestion_accepted": req.suggestion_accepted, "features": features,
                     "bulk_id": bulk_id}
        results: list[ResolveResult] = []
        for d in sorted(open_ds, key=lambda x: x["dispute_id"]):
            resolution, gold_wrong = resolution_for(ctype, req.choice, raw.side_of(d))
            results.append(await apply_resolution(
                conn, bucket, d["dispute_id"], mk_dispute_ref(bucket, d["dispute_id"]), admin_id,
                resolution, req.note, gold_wrong, meta_base))
        out = DecisionResolveResult(card_ref=card_ref, choice=req.choice, results=results)
        await idem.store(conn, admin_id, key, bucket, "decision_resolve", rh, out.model_dump(mode="json"))
        return out, False

    async def _features(self, raw: _Raw) -> dict[str, Any]:
        """What the decision was made on (stored on the disputes; input for fitting suggestions)."""
        proj = None
        try:
            pid = raw.disputes[0]["project_id"]
            proj = await get_project(self.pools.identity, pid) if pid else None   # type: ignore[arg-type]
        except NotFound:
            pass
        comparison, score = self._comparison(raw, proj or _fallback_project(raw))
        det = comparison.detail if comparison else None
        calls = rate = None
        if raw.card_type == CardType.REVIEW_REJECT and raw.review is not None:
            rs = await self.pools.identity.fetchrow(
                "SELECT calls, upheld FROM reviewer_stats WHERE worker_id = $1", raw.review["reviewer_id"])
            if rs is not None and rs["calls"]:
                calls, rate = rs["calls"], rs["upheld"] / rs["calls"]
        sug = suggest_from(raw.card_type, det, calls, rate)
        audit = is_audit_sampled(raw.ref)
        return {
            # decisions.md #86: what the server would suggest on this card whether or not the admin saw it
            # (hidden on an audit-sampled card), so accuracy can be checked afterwards against `choice`.
            "suggestion": ({"choice": sug[0].value, "reason": sug[1], "rule": SUGGESTION_RULES[sug[0].value],
                            "hidden": audit} if sug else None),
            "card_type": raw.card_type.value, "n_disputes": len(raw.disputes),
            "labeler_ids": sorted(str(lb["worker_id"]) for lb in raw.labels.values()),
            "reviewer_id": str(raw.review["reviewer_id"]) if raw.review else None,
            "review_decision": raw.review["decision"] if raw.review else None,
            "score": score, "agreed": det.agreed if det else None,
            "threshold": det.threshold if det else None,
            "n_matched": len(det.matched) if det else None,
            "n_class_mismatch": len(det.class_mismatches) if det else None,
            "n_unmatched": (len(det.unmatched_a) + len(det.unmatched_b)) if det else None,
            "class_pairs": sorted({":".join(sorted((m.a_cls, m.b_cls))) for m in det.class_mismatches}) if det else [],
            "audit_sampled": audit}

    # ------------------------------------------------------------------ audit answer

    async def _resolve_audit(self, admin_id: UUID, card_ref: str, bucket: int, ckey: UUID,
                             req: DecisionResolveRequest) -> tuple[DecisionResolveResult, bool]:
        assert self.pools.identity is not None

        async def read(pool: asyncpg.Pool, sid: str) -> _Raw | None:
            async with bucket_read(pool, bucket) as conn:
                r = await _load_raw(conn, [(bucket, ckey)])
                return r[0] if r else None

        raw = await self.router.with_bucket(bucket, read)
        if raw is None:
            raise NotFound(f"card {card_ref}")
        if raw.open_disputes:
            raise InvalidState("card is still open: it is not an audit card")
        check_choice(raw.card_type, req.choice, req.note)
        if admin_id in raw.person_ids():
            raise WorkerNotAllowed("an admin may not answer an audit of their own work or review")
        idn = self.pools.identity
        row = await idn.fetchrow(
            "UPDATE admin_audits SET second_admin = $2, second_choice = $3, "
            "agreed = (first_choice = $3), settled_at = now() "
            "WHERE card_ref = $1 AND settled_at IS NULL AND first_admin <> $2 RETURNING audit_id",
            card_ref, admin_id, req.choice.value)
        out = DecisionResolveResult(card_ref=card_ref, choice=req.choice, results=[], audit_recorded=True)
        if row is not None:
            return out, False
        cur = await idn.fetchrow("SELECT first_admin, second_admin, second_choice FROM admin_audits "
                                 "WHERE card_ref = $1", card_ref)
        if cur is None:
            raise InvalidState(f"card {card_ref} has no open audit")
        if cur["first_admin"] == admin_id:
            raise WorkerNotAllowed("an admin may not audit their own decision")
        if cur["second_admin"] == admin_id and cur["second_choice"] == req.choice.value:
            return out, True        # the same answer again: a replay
        raise InvalidState(f"the audit of card {card_ref} is already settled")

    # ------------------------------------------------------------------ bulk

    async def bulk(self, admin_id: UUID, idempotency_key: str | None, req: BulkRequest) -> BulkResult:
        if not req.dry_run and (idempotency_key is None or not 1 <= len(idempotency_key) <= 128):
            raise InvalidPayload("Idempotency-Key must be 1..128 characters")
        kind = req.filter.kind
        check_choice(kind, req.choice, req.note or ('dry run' if req.dry_run else ''))
        if kind == CardType.DISAGREEMENT and req.choice not in BULK_DISAGREEMENT_CHOICES:
            raise InvalidPayload("a bulk action on disagreement cards accepts only both_fine or both_wrong")
        if "\x00" in req.note:
            raise InvalidPayload("NUL character not allowed in note")
        ns = uuid.uuid5(uuid.NAMESPACE_URL, idempotency_key or "dry-run")
        # `dry_run` is not part of the hash: a real run keeps the bulk_id it always had
        bulk_id = uuid.uuid5(ns, idem.request_hash("bulk", "", req.model_dump(mode="json", exclude={"dry_run"})))
        where, args = open_filter(admin=admin_id, project_id=req.filter.project_id,
                                  labeler_id=req.filter.labeler_id, kind=kind)
        sql = (f"SELECT d.bucket, {_CARD_KEY} AS card_key, min(d.created_at) AS created_at "
               f"FROM disputes d {_JOINS} WHERE {where} GROUP BY d.bucket, {_CARD_KEY} "
               f"ORDER BY min(d.created_at), {_CARD_KEY} LIMIT {BULK_MAX + 1}")
        # Cards an earlier run of THIS bulk resolved. Only rows in a bucket this shard owns count: a
        # bucket moved away whose source copy is not cleaned yet must not be counted twice (decisions.md #85).
        done_sql = f"SELECT DISTINCT d.card_ref FROM disputes d WHERE d.bulk_id = $1 AND {_OWNED}"

        async def scan(sid: str):
            pool = await self.pools.shard(sid)
            async with _snapshot(pool) as conn:      # one snapshot: a card is never in both or neither
                return await conn.fetch(sql, *args), ([] if req.dry_run else await conn.fetch(done_sql, bulk_id))

        sids = await self._shard_ids()
        res = await asyncio.gather(*(scan(s) for s in sids), return_exceptions=True)
        cards: list[tuple[int, UUID]] = []
        card_sid: dict[tuple[int, UUID], str] = {}
        born: dict[tuple[int, UUID], Any] = {}
        done: list[str] = []
        for sid_, r in zip(sids, res):
            if isinstance(r, BaseException):
                if isinstance(r, (OSError, asyncpg.PostgresError, asyncio.TimeoutError, Unavailable)):
                    raise Unavailable("a shard could not be read: refusing a bulk action on a partial view") from r
                raise r
            cards += [(x["bucket"], x["card_key"]) for x in r[0]]
            born.update({(x["bucket"], x["card_key"]): x["created_at"] for x in r[0]})
            card_sid.update({(x["bucket"], x["card_key"]): sid_ for x in r[0]})
            done += [x["card_ref"] for x in r[1] if x["card_ref"]]
        done = sorted(set(done))              # a card is one card, wherever a stale copy of it lives
        cards.sort(key=lambda k: (born[k], k[1]))      # oldest first across shards (each shard sent its own oldest 201)
        cp = req.filter.class_pair
        hydrated: list[DecisionCard] = []
        if cp is not None:
            parts = cp.split(":")
            if len(parts) != 2 or not all(parts) or parts != sorted(parts):
                raise InvalidPayload("class_pair must be two class ids sorted, joined by ':' (calf:cow)")
            hydrated = await self._cards_for([(k, {}) for k in cards], admin_id, shard_of=card_sid)
            keep = {parse_card_ref(c.card_ref) for c in hydrated if cp in c.class_pairs}
            cards = [k for k in cards if k in keep]
            hydrated = [c for c in hydrated if parse_card_ref(c.card_ref) in keep]
        if req.dry_run:
            if cp is None:
                hydrated = await self._cards_for([(k, {}) for k in cards[:6]], admin_id, shard_of=card_sid)
            return BulkResult(count=min(len(cards), BULK_MAX + 1), resolved=0, replayed=0, failed=0, items=[], dry_run=True,
                              capped=len(cards) > BULK_MAX, preview=hydrated[:6])
        count = len(cards) + len(done)
        if count != req.expected_count:
            raise InvalidState(f"bulk count is {count}, expected {req.expected_count}")
        items = [BulkItemResult(card_ref=r, status="replayed") for r in done]
        item_req = DecisionResolveRequest(choice=req.choice, note=req.note, mode="bulk")
        for bucket, ckey in sorted(cards):
            ref = mk_card_ref(bucket, ckey)
            try:
                out, replayed = await self.resolve(admin_id, ref, str(uuid.uuid5(ns, ref)), item_req,
                                                   bulk_id=bulk_id)
                items.append(BulkItemResult(card_ref=ref, status="replayed" if replayed else "resolved",
                                            results=out.results))
            except CorpusError as e:
                if isinstance(e, WrongShard):
                    raise
                items.append(BulkItemResult(card_ref=ref, status="failed", error_code=e.code.value,
                                            message=str(e)))
        return BulkResult(count=count, resolved=sum(i.status == "resolved" for i in items),
                          replayed=sum(i.status == "replayed" for i in items),
                          failed=sum(i.status == "failed" for i in items), items=items)

    # ------------------------------------------------------------------ dispute detail / resolved list

    async def get_dispute(self, dispute_ref: str) -> DisputeDetail:
        try:
            bucket, dispute_id = parse_dispute_ref(dispute_ref)
        except ValueError:
            raise NotFound(f"dispute {dispute_ref!r}") from None

        async def read(pool: asyncpg.Pool, sid: str):
            async with bucket_read(pool, bucket) as conn:
                d = await conn.fetchrow("SELECT * FROM disputes WHERE dispute_id = $1 AND bucket = $2",
                                        dispute_id, bucket)
                if d is None:
                    raise NotFound(f"dispute {dispute_ref}")
                key = d["ref_id"] or d["dispute_id"]
                # a disagreement's ref_id is the pair; a review dispute's is the review (card key)
                raws = await _load_raw(conn, [(bucket, key)])
                lv = await conn.fetchval("SELECT worker_id FROM label_versions WHERE task_id = $1", d["task_id"])
                return d, raws[0], lv

        d, raw, labeler = await self.router.with_bucket(bucket, read)
        card = (await self.assemble([raw]))[0]
        view = _dispute_view(d, labeler, card_ref=raw.ref)
        return DisputeDetail(dispute=view, card=card)

    async def list_resolved_disputes(self, limit: int = 50, cursor: str | None = None,
                                     kind: DisputeKind | None = None) -> DisputePage:
        limit = max(1, min(int(limit), 1000))
        ts: datetime | None = None
        did: UUID | None = None
        if cursor:
            try:
                raw = json.loads(base64.urlsafe_b64decode(cursor.encode()))
                ts, did = datetime.fromisoformat(raw[0]), UUID(raw[1])
            except Exception:  # noqa: BLE001
                raise InvalidPayload("bad cursor") from None
        sql = (
            "SELECT d.*, lv.worker_id AS labeler_id FROM disputes d "
            "LEFT JOIN label_versions lv ON lv.task_id = d.task_id "
            "WHERE d.state = 'resolved' AND ($2::text IS NULL OR d.kind = $2) "
            "  AND ($3::timestamptz IS NULL OR (d.resolved_at, d.dispute_id) < ($3, $4)) "
            f"  AND {_OWNED} ORDER BY d.resolved_at DESC, d.dispute_id DESC LIMIT $1")
        rows: list[asyncpg.Record] = []
        for sid in await self._shard_ids():
            rows.extend(await (await self.pools.shard(sid)).fetch(
                sql, limit + 1, kind.value if kind else None, ts, did))
        rows.sort(key=lambda r: (r["resolved_at"], r["dispute_id"]), reverse=True)
        page = rows[:limit]
        nxt = None
        if len(rows) > limit and page:
            last = page[-1]
            nxt = base64.urlsafe_b64encode(
                json.dumps([last["resolved_at"].isoformat(), str(last["dispute_id"])]).encode()).decode()
        counts: dict[str, int] | None = None
        if cursor is None:
            counts = {k.value: 0 for k in DisputeKind}
            csql = f"SELECT d.kind, count(*) AS n FROM disputes d WHERE d.state = 'resolved' AND {_OWNED} GROUP BY d.kind"
            for sid in await self._shard_ids():
                for r in await (await self.pools.shard(sid)).fetch(csql):
                    counts[r["kind"]] += r["n"]
        return DisputePage(items=[_dispute_view(r, r["labeler_id"]) for r in page], next_cursor=nxt,
                           counts_by_kind=counts)

    # ------------------------------------------------------------------ stats

    async def stats(self) -> ResolveStats:
        assert self.pools.identity is not None
        idn = self.pools.identity
        queue_sql = (f"SELECT {_CARD_TYPE_SQL} AS ct, count(DISTINCT {_CARD_KEY}) AS n FROM disputes d "
                     f"{_JOINS} WHERE d.state = 'open' AND {_OWNED} GROUP BY 1")
        done_sql = (
            "SELECT DISTINCT ON (d.card_ref) d.card_ref, d.decision_ms, d.suggestion_shown, "
            "d.suggestion_accepted, d.choice, d.features->'suggestion'->>'choice' AS sug, "
            "(d.features->>'audit_sampled')::boolean AS audit_sampled FROM disputes d WHERE d.state = 'resolved' AND d.card_ref IS NOT NULL "
            f"AND d.resolved_at > now() - interval '{STATS_WINDOW_DAYS} days' AND {_OWNED} "
            "ORDER BY d.card_ref LIMIT 100000")

        async def one(sid: str):
            pool = await self.pools.shard(sid)
            return await asyncio.gather(pool.fetch(queue_sql), pool.fetch(done_sql))

        queue = {t.value: 0 for t in CardType}
        times: list[int] = []
        resolved = shown = accepted = made = matched = h_made = h_matched = 0
        for res in await asyncio.gather(*(one(s) for s in await self._shard_ids()), return_exceptions=True):
            if isinstance(res, BaseException):
                if isinstance(res, (OSError, asyncpg.PostgresError, asyncio.TimeoutError, Unavailable)):
                    continue
                raise res
            for r in res[0]:
                queue[r["ct"]] += r["n"]
            for r in res[1]:
                resolved += 1
                if r["decision_ms"] is not None:
                    times.append(r["decision_ms"])
                if r["suggestion_shown"] is not None:
                    shown += 1
                    accepted += bool(r["suggestion_accepted"])
                if r["sug"] is not None:         # what the server would have suggested (#86)
                    made += 1
                    matched += r["sug"] == r["choice"]
                    if r["audit_sampled"]:
                        h_made += 1
                        h_matched += r["sug"] == r["choice"]
        queue["total"] = sum(queue.values())
        a = await idn.fetchrow(
            "SELECT count(*) FILTER (WHERE settled_at IS NOT NULL) AS settled, "
            "       count(*) FILTER (WHERE agreed) AS agreed, "
            "       count(*) FILTER (WHERE settled_at IS NULL) AS open FROM admin_audits")
        dis = await idn.fetch(
            "SELECT card_ref, first_admin, first_choice, second_admin, second_choice, settled_at "
            "FROM admin_audits WHERE agreed = false ORDER BY settled_at DESC LIMIT 10")
        rv = await idn.fetch(
            "SELECT w.worker_id, w.display_name, rs.calls, rs.upheld, rs.overturned, "
            "  (SELECT count(*) FROM (SELECT kind FROM score_events s WHERE s.worker_id = w.worker_id "
            f"   AND s.kind IN ('reviewer_upheld','reviewer_overturned') ORDER BY created_at DESC LIMIT {REVIEWER_WINDOW}) x) AS l_calls, "
            "  (SELECT count(*) FROM (SELECT kind FROM score_events s WHERE s.worker_id = w.worker_id "
            f"   AND s.kind IN ('reviewer_upheld','reviewer_overturned') ORDER BY created_at DESC LIMIT {REVIEWER_WINDOW}) x "
            "   WHERE kind = 'reviewer_upheld') AS l_up "
            "FROM reviewer_stats rs JOIN workers w ON w.worker_id = rs.worker_id WHERE rs.calls > 0")
        reviewers = []
        for r in rv:
            lr = (r["l_up"] / r["l_calls"]) if r["l_calls"] else None
            reviewers.append(ReviewerStat(
                worker_id=r["worker_id"], display_name=r["display_name"], calls=r["calls"],
                upheld=r["upheld"], overturned=r["overturned"], upheld_rate=r["upheld"] / r["calls"],
                last100_calls=r["l_calls"], last100_upheld_rate=lr,
                flagged=lr is not None and r["l_calls"] >= REVIEWER_FLAG_MIN_CALLS and lr < REVIEWER_FLAG_RATE))
        reviewers.sort(key=lambda x: (x.last100_upheld_rate if x.last100_upheld_rate is not None else 2.0))
        return ResolveStats(
            window_days=STATS_WINDOW_DAYS, resolved_cards=resolved,
            median_decision_ms=int(statistics.median(times)) if times else None, queue=queue,
            suggestions_shown=shown, suggestions_accepted=accepted,
            suggestion_acceptance=(accepted / shown) if shown else None,
            suggestions_made=made, suggestions_matched=matched,
            suggestion_accuracy=(matched / made) if made else None,
            suggestion_accuracy_hidden=(h_matched / h_made) if h_made else None,
            audits_settled=a["settled"], audits_agreed=a["agreed"],
            admin_agreement_rate=(a["agreed"] / a["settled"]) if a["settled"] else None,
            audits_open=a["open"],
            recent_audit_disagreements=[AuditDisagreement(**dict(x)) for x in dis], reviewers=reviewers)


def _dispute_view(d: asyncpg.Record, labeler_id: UUID | None, card_ref: str | None = None) -> DisputeView:
    ref = card_ref or mk_card_ref(d["bucket"], d["ref_id"] or d["dispute_id"])
    return DisputeView(
        dispute_ref=mk_dispute_ref(d["bucket"], d["dispute_id"]), task_ref=mk_task_ref(d["bucket"], d["task_id"]),
        kind=DisputeKind(d["kind"]), asset_id=d["asset_id"], labeler_id=labeler_id,
        created_at=d["created_at"], state=d["state"], project_id=d["project_id"], card_ref=ref,
        resolution=Resolution(d["resolution"]) if d["resolution"] else None, resolved_by=d["resolved_by"],
        resolved_at=d["resolved_at"], resolution_note=d["resolution_note"], choice=d["choice"], mode=d["mode"])
