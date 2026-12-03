"""AdminReadModel: OpenSearch `{prefix}-disputes` and `{prefix}-tasks` built from events.

Duplicate and out-of-order delivery are harmless because every merge is commutative and
idempotent (a CRDT-style fold, order of events does not matter):
  * identity/descriptive fields are fill-if-absent (all events carry the same value);
  * "state" fields are last-writer-wins on the key (occurred_at, event_id) stored in the doc
    (`state_at`, `state_event_id`) — an older event never overwrites a newer one;
  * disputes: state is monotonic open < resolved regardless of timestamps;
  * flags only ever turn on.
A write is skipped entirely when the merge changes nothing (duplicates cost one GET), and writes use
optimistic concurrency (seq_no / primary_term) with retry, so parallel consumers cannot lose updates.
"""
from __future__ import annotations

import asyncio
import copy
from datetime import datetime
from typing import Any, Protocol

from corpus.common.config import Settings, settings as _settings
from corpus.contracts.interfaces import EventEnvelope
from corpus.events.consumer import ConsumerRunner
from corpus.events.opensearch import Conflict, OpenSearchHttp

GROUP = "admin-readmodel"

_DISPUTE_FILL = ("dispute_id", "dispute_ref", "task_id", "kind", "ref_id", "labeler_id", "asset_id",
                 "resolved_by", "resolution", "label_id")
_TASK_FILL = ("task_id", "task_ref", "kind", "project_id", "asset_id", "parent_task_id")
_STATE_RANK = {"open": 0, "resolved": 1}

DISPUTE_MAPPING = {"properties": {
    "state": {"type": "keyword"}, "kind": {"type": "keyword"}, "dispute_id": {"type": "keyword"},
    "dispute_ref": {"type": "keyword"}, "task_id": {"type": "keyword"}, "labeler_id": {"type": "keyword"},
    "asset_id": {"type": "keyword"}, "opened_at": {"type": "date"}, "resolved_at": {"type": "date"},
    "last_event_at": {"type": "date"}}}
TASK_MAPPING = {"properties": {
    "state": {"type": "keyword"}, "task_id": {"type": "keyword"}, "task_ref": {"type": "keyword"},
    "kind": {"type": "keyword"}, "project_id": {"type": "keyword"}, "worker_id": {"type": "keyword"},
    "state_at": {"type": "date"}, "last_event_at": {"type": "date"}}}


class OSClient(Protocol):
    async def ensure_index(self, index: str, mappings: dict[str, Any] | None = None) -> None: ...
    async def get(self, index: str, doc_id: str) -> tuple[dict[str, Any], int, int] | None: ...
    async def index(self, index: str, doc_id: str, body: dict[str, Any],
                    if_seq_no: int | None = None, if_primary_term: int | None = None) -> None: ...


def _key(at: str, event_id: str) -> tuple[datetime, str]:
    return datetime.fromisoformat(at), event_id


def _touch(doc: dict[str, Any], ev: EventEnvelope) -> None:
    at, eid = ev.occurred_at.isoformat(), str(ev.event_id)
    if "last_event_at" not in doc or _key(at, eid) > _key(doc["last_event_at"], doc["last_event_id"]):
        doc["last_event_at"], doc["last_event_id"] = at, eid


def _fill(doc: dict[str, Any], payload: dict[str, Any], fields: tuple[str, ...]) -> None:
    for f in fields:
        if doc.get(f) is None and payload.get(f) is not None:
            doc[f] = payload[f]


def merge_dispute(doc: dict[str, Any] | None, ev: EventEnvelope) -> dict[str, Any] | None:
    if ev.event_type not in ("DisputeOpened", "DisputeResolved"):
        return None
    d = copy.deepcopy(doc) if doc else {"dispute_id": ev.payload["dispute_id"], "state": "open"}
    p = ev.payload
    _fill(d, p, _DISPUTE_FILL)
    for f, v in (("shard_id", ev.shard_id), ("bucket", ev.bucket)):
        d.setdefault(f, v)
    at = ev.occurred_at.isoformat()
    if ev.event_type == "DisputeOpened":
        d.setdefault("opened_at", at)
        if "opened_at" in d and _key(at, "") < _key(d["opened_at"], ""):
            d["opened_at"] = at
    else:
        d.setdefault("resolved_at", at)
        if _key(at, "") < _key(d["resolved_at"], ""):
            d["resolved_at"] = at
        if _STATE_RANK["resolved"] > _STATE_RANK[d["state"]]:
            d["state"] = "resolved"
    _touch(d, ev)
    return d


def _task_state(ev: EventEnvelope) -> tuple[str, str | None] | None:
    """(state, current worker) implied by an event, or None if it does not define a state."""
    p, t = ev.payload, ev.event_type
    if t == "TaskCreated":
        return "queued", None
    if t == "TaskLeased":
        return "leased", p.get("worker_id")
    if t == "LeaseExpired":
        return "queued", None
    if t == "LabelSubmitted":
        return p.get("next_state") or "submitted", None
    if t == "DisputeOpened":
        return "disputed", None
    if t == "DisputeResolved":
        # accept_correction approves the task with the reviewer's correction (decisions.md #53)
        return ("rejected" if p.get("resolution") == "reject" else "approved"), None
    return None


def merge_task(doc: dict[str, Any] | None, ev: EventEnvelope) -> dict[str, Any] | None:
    p = ev.payload
    if ev.event_type == "ReviewRecorded":
        tid = p.get("reviewed_task_id")
    elif ev.event_type in ("TaskCreated", "TaskLeased", "LeaseExpired", "LabelSubmitted", "GoldScored",
                           "DoubleLabelRequested", "DisputeOpened", "DisputeResolved", "WorkApproved",
                           "WorkReversed"):
        tid = p.get("task_id")
    else:
        return None
    if not tid:
        return None
    d = copy.deepcopy(doc) if doc else {"task_id": tid}
    # `kind` means the dispute kind in dispute events, the task kind elsewhere
    _fill(d, p, tuple(f for f in _TASK_FILL
                      if not (f == "kind" and ev.event_type in ("DisputeOpened", "DisputeResolved"))))
    d.setdefault("shard_id", ev.shard_id)
    d.setdefault("bucket", ev.bucket)
    st = _task_state(ev)
    if st is not None:
        at, eid = ev.occurred_at.isoformat(), str(ev.event_id)
        if "state_at" not in d or _key(at, eid) > _key(d["state_at"], d["state_event_id"]):
            d["state"], d["worker_id"] = st[0], st[1]
            d["state_at"], d["state_event_id"] = at, eid
    t = ev.event_type
    if t == "LabelSubmitted":
        d.setdefault("label_id", p.get("label_id"))
    elif t == "WorkApproved":
        d["work_approved"] = True
    elif t == "WorkReversed":
        d["work_reversed"] = True
    elif t == "GoldScored":
        d["gold_passed"] = bool(d.get("gold_passed", False) or p.get("passed"))
        d["gold_scored"] = True
    elif t == "ReviewRecorded":
        d.setdefault("reviews", {})[str(p.get("review_id"))] = p.get("decision")
    elif t == "DoubleLabelRequested":
        d["double_label_task_id"] = d.get("double_label_task_id") or p.get("double_task_id")
    elif t in ("DisputeOpened", "DisputeResolved"):
        d["dispute_id"] = d.get("dispute_id") or p.get("dispute_id")
    _touch(d, ev)
    return d


class AdminReadModel:
    def __init__(self, settings: Settings | None = None, client: OSClient | None = None):
        self.cfg = settings or _settings()
        self.client: OSClient = client or OpenSearchHttp(self.cfg.opensearch_url)
        self.disputes_index = f"{self.cfg.resource_prefix}-disputes"
        self.tasks_index = f"{self.cfg.resource_prefix}-tasks"
        self.writes = 0
        self.skipped = 0

    async def ensure_indices(self) -> None:
        await self.client.ensure_index(self.disputes_index, DISPUTE_MAPPING)
        await self.client.ensure_index(self.tasks_index, TASK_MAPPING)

    async def _upsert(self, index: str, doc_id: str, fn, ev: EventEnvelope) -> None:
        for attempt in range(20):
            cur = await self.client.get(index, doc_id)
            new = fn(cur[0] if cur else None, ev)
            if new is None or (cur is not None and new == cur[0]):
                self.skipped += 1
                return
            try:
                if cur is None:
                    await self.client.index(index, doc_id, new)
                else:
                    await self.client.index(index, doc_id, new, if_seq_no=cur[1], if_primary_term=cur[2])
                self.writes += 1
                return
            except Conflict:
                await asyncio.sleep(0.005 * (attempt + 1))
        raise RuntimeError(f"too many version conflicts on {index}/{doc_id}")

    async def handle(self, ev: EventEnvelope) -> None:
        p = ev.payload
        if ev.event_type in ("DisputeOpened", "DisputeResolved"):
            await self._upsert(self.disputes_index, str(p["dispute_id"]), merge_dispute, ev)
        tid = p.get("reviewed_task_id") if ev.event_type == "ReviewRecorded" else p.get("task_id")
        if tid and merge_task(None, ev) is not None:
            await self._upsert(self.tasks_index, str(tid), merge_task, ev)

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        await self.ensure_indices()
        await ConsumerRunner(GROUP, self.handle, self.cfg).run_forever(stop_event)
