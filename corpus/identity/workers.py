"""Worker management for admins (UI stage step 7) and labeler feedback (step 8), decisions.md #68-#80.

Everything here reads the identity DB, except `feedback_detail`, which does ONE single-shard read
(the label, its review, correction and dispute all live in the task's bucket).

* `list_workers` / `get_worker_detail` / `history`: keyset pages over `workers`, `score_events`,
  `sagas`; the reviewer flag uses the same constants and SQL shape as decisions.py (#63).
* `set_status`: `PgLadder.admin_set_status`, wrapped into the response model.
* `me` / `set_timezone` / `feedback` / `feedback_detail` / `mark_feedback_seen` / `reviewer_calls`.
"""
from __future__ import annotations

import base64
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import asyncpg

from corpus.common.config import Settings, settings as default_settings
from corpus.common.db import Pools, bucket_read
from corpus.common.errors import InvalidPayload, InvalidState, NotFound, WorkerNotAllowed
from corpus.common.ids import parse_task_ref, task_ref as mk_task_ref
from corpus.common.projects import get_project
from corpus.contracts.interfaces import (
    AssetView, FeedbackDetail, FeedbackItem, FeedbackLabel, FeedbackPage, FeedbackReason,
    FeedbackSeenResult, HistoryEntry, HistoryPage, RecentLabel, ReviewerCallItem, ReviewerCalls,
    ReviewerSummary, Router, SagaSummary, TimezoneResult, WorkerAction, WorkerActionResult,
    WorkerDetail,
    WorkerListItem, WorkerMe, WorkerPage, WorkerStatus, WorkerStatusAction)
from corpus.core.review.decisions import REVIEWER_FLAG_MIN_CALLS, REVIEWER_FLAG_RATE, REVIEWER_WINDOW
from corpus.core.tasks.engine import project_brief
from corpus.identity.ladder import PgLadder

_ACTIVE = ("running", "waiting_results")
_REVIEWER_KINDS = "('reviewer_upheld','reviewer_overturned')"
_CHIP = re.compile(r"^([a-z][a-z0-9_]{1,39})(?:: (.*))?$", re.S)
_COUNTRIES = ("US", "MX", "CO", "OTHER")


def _enc(*parts: Any) -> str:
    return base64.urlsafe_b64encode("|".join(str(p) for p in parts).encode()).decode()


def _dec(cursor: str | None, n: int) -> list[str] | None:
    if not cursor:
        return None
    try:
        parts = base64.urlsafe_b64decode(cursor.encode()).decode().split("|")
    except Exception:  # noqa: BLE001
        raise InvalidPayload("bad cursor") from None
    if len(parts) != n:
        raise InvalidPayload("bad cursor")
    return parts


def _ts(s: str) -> datetime:
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        raise InvalidPayload("bad cursor") from None


def _uuid(s: str) -> UUID:
    try:
        return UUID(s)
    except ValueError:
        raise InvalidPayload("bad cursor") from None


def _like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def reviewer_summary(calls: int, upheld: int, overturned: int, l_calls: int, l_up: int) -> ReviewerSummary:
    l_rate = (l_up / l_calls) if l_calls else None
    return ReviewerSummary(
        calls=calls, upheld=upheld, overturned=overturned,
        upheld_rate=(upheld / calls) if calls else None, last100_calls=l_calls,
        last100_upheld_rate=l_rate,
        below_threshold=l_rate is not None and l_calls >= REVIEWER_FLAG_MIN_CALLS
        and l_rate < REVIEWER_FLAG_RATE)


def parse_reason(reason: str | None) -> FeedbackReason | None:
    """A review's reason is `<chip id>[: note]` (behavior.md §6a); anything else is a note."""
    if not reason or not reason.strip():
        return None
    m = _CHIP.match(reason.strip())
    if m:
        return FeedbackReason(chips=[m.group(1)], note=(m.group(2) or "").strip() or None)
    return FeedbackReason(chips=[], note=reason.strip())


class PgWorkerService:
    """Implements `WorkerService`."""

    def __init__(self, pools: Pools, router: Router, ladder: PgLadder, decisions: Any = None,
                 settings: Settings | None = None):
        assert pools.identity is not None, "Pools.start() first"
        self.pools = pools
        self.router = router
        self.ladder = ladder
        self.decisions = decisions       # PgDecisionService: the 20 s open-dispute count cache
        self.cfg = settings or default_settings()
        self.identity: asyncpg.Pool = pools.identity

    # ------------------------------------------------------------------ admin: list

    async def _items(self, rows: list[asyncpg.Record]) -> list[WorkerListItem]:
        if not rows:
            return []
        ids = [r["worker_id"] for r in rows]
        sagas = {r["worker_id"]: r for r in await self.identity.fetch(
            "SELECT DISTINCT ON (worker_id) saga_id, kind, state, queued, passed, failed, created_at, "
            "updated_at, worker_id FROM sagas WHERE worker_id = ANY($1) AND state = ANY($2::text[]) "
            "ORDER BY worker_id, created_at DESC", ids, list(_ACTIVE))}
        last = {r["worker_id"]: r for r in await self.identity.fetch(
            "SELECT w.worker_id, count(x.kind) AS n, count(x.kind) FILTER (WHERE x.kind='reviewer_upheld') AS up "
            "FROM unnest($1::uuid[]) w(worker_id) CROSS JOIN LATERAL ("
            f" SELECT s.kind FROM score_events s WHERE s.worker_id = w.worker_id AND s.kind IN {_REVIEWER_KINDS} "
            f" ORDER BY s.created_at DESC LIMIT {REVIEWER_WINDOW}) x GROUP BY w.worker_id", ids)}
        out = []
        for r in rows:
            wid = r["worker_id"]
            done = r["checks_passed"] + r["checks_failed"]
            calls = r["calls"] or 0
            lw = last.get(wid)
            reviewer = None
            if calls or r["status"] == WorkerStatus.REVIEWER:
                reviewer = reviewer_summary(calls, r["upheld"] or 0, r["overturned"] or 0,
                                            lw["n"] if lw else 0, lw["up"] if lw else 0)
            sg = sagas.get(wid)
            out.append(WorkerListItem(
                worker_id=wid, display_name=r["display_name"], country=r["country"],
                status=r["status"], status_version=r["status_version"], flagged=r["flagged"],
                trial_passes=r["trial_passes"], checks_passed=r["checks_passed"],
                checks_failed=r["checks_failed"],
                fail_rate=(r["checks_failed"] / done) if done else None, created_at=r["created_at"],
                reviewer=reviewer,
                saga=SagaSummary(**{k: sg[k] for k in ("saga_id", "kind", "state", "queued", "passed",
                                                      "failed", "created_at", "updated_at")}) if sg else None))
        return out

    _BASE = ("SELECT w.*, rs.calls, rs.upheld, rs.overturned FROM workers w "
             "LEFT JOIN reviewer_stats rs ON rs.worker_id = w.worker_id")

    async def list_workers(self, *, status: WorkerStatus | None = None, country: str | None = None,
                           q: str | None = None, flagged: bool | None = None, limit: int = 50,
                           cursor: str | None = None) -> WorkerPage:
        limit = max(1, min(limit, 200))
        if country is not None and country not in _COUNTRIES:
            raise InvalidPayload("country must be US, MX, CO or OTHER")
        where: list[str] = []
        args: list[Any] = []

        def add(sql: str, v: Any) -> None:
            args.append(v)
            where.append(sql.replace("?", f"${len(args)}"))

        if status is not None:
            add("w.status = ?", WorkerStatus(status).value)
        if country is not None:
            add("w.country = ?", country)
        if flagged is not None:
            add("w.flagged = ?", flagged)
        if q:
            q = q.strip()
            try:
                add("w.worker_id = ?", UUID(q))
            except ValueError:
                add("w.display_name ILIKE ? ESCAPE '\\'", _like(q))
        cur = _dec(cursor, 2)
        if cur:
            args.extend([_ts(cur[0]), _uuid(cur[1])])
            where.append(f"(w.created_at, w.worker_id) < (${len(args) - 1}, ${len(args)})")
        args.append(limit + 1)
        sql = (f"{self._BASE}{' WHERE ' + ' AND '.join(where) if where else ''} "
               f"ORDER BY w.created_at DESC, w.worker_id DESC LIMIT ${len(args)}")
        rows = await self.identity.fetch(sql, *args)
        more = len(rows) > limit
        rows = rows[:limit]
        items = await self._items(rows)
        nxt = _enc(rows[-1]["created_at"].isoformat(), rows[-1]["worker_id"]) if more and rows else None
        return WorkerPage(items=items, next_cursor=nxt)

    # ------------------------------------------------------------------ admin: detail

    async def _worker_row(self, worker_id: UUID) -> asyncpg.Record:
        row = await self.identity.fetchrow(f"{self._BASE} WHERE w.worker_id = $1", worker_id)
        if row is None:
            raise NotFound(f"worker {worker_id}")
        return row

    @staticmethod
    def _saga(r: asyncpg.Record) -> SagaSummary:
        return SagaSummary(**{k: r[k] for k in ("saga_id", "kind", "state", "queued", "passed", "failed",
                                                "created_at", "updated_at")})

    async def get_worker_detail(self, worker_id: UUID) -> WorkerDetail:
        row = await self._worker_row(worker_id)
        (item,) = await self._items([row])
        sagas = await self.identity.fetch(
            "SELECT * FROM sagas WHERE worker_id=$1 ORDER BY created_at DESC LIMIT 5", worker_id)
        labels = await self.identity.fetchrow(
            "SELECT count(*) AS n, count(*) FILTER (WHERE created_at > now() - interval '7 days') AS n7 "
            "FROM worker_task_index WHERE worker_id=$1", worker_id)
        recent = await self.identity.fetch(
            "SELECT task_id, bucket, label_id, created_at, status FROM worker_task_index "
            "WHERE worker_id=$1 ORDER BY created_at DESC LIMIT 20", worker_id)
        facts = (await self._history_page(worker_id, 10, None, with_sagas=False))[0]
        gold_project = await self.ladder._gold_project_of(worker_id)
        trial_size = None
        if gold_project is not None:
            try:
                trial_size = (await get_project(self.identity, gold_project)).trial_size
            except NotFound:
                pass
        opens = 0
        if self.decisions is not None:
            opens = (await self.decisions._open_counts_for([worker_id])).get(worker_id, 0)
        return WorkerDetail(
            **item.model_dump(), timezone=row["timezone"], updated_at=row["updated_at"],
            trial_size=trial_size, gold_project_id=gold_project,
            checks_total=row["checks_passed"] + row["checks_failed"],
            labels_total=labels["n"], labels_7d=labels["n7"], open_disputes=opens,
            sagas=[self._saga(s) for s in sagas],
            recent_labels=[RecentLabel(task_ref=mk_task_ref(r["bucket"], r["task_id"]),
                                       label_id=r["label_id"], created_at=r["created_at"],
                                       outcome=r["status"]) for r in recent],
            recent_facts=facts, allowed_actions=self.ladder.allowed_actions(row["status"]))

    # ------------------------------------------------------------------ admin: history

    @staticmethod
    def _entry(r: asyncpg.Record) -> HistoryEntry | None:
        d = dict(r["detail"] or {})
        kind = r["kind"]
        if kind == "status_change" and d.get("reason") == "admin_override":
            return None            # folded into the admin_override entry
        ref = None
        if r["bucket"] is not None and r["task_id"] is not None:
            ref = mk_task_ref(r["bucket"], r["task_id"])
        ref = ref or d.get("task_ref")
        e = HistoryEntry(entry_id=str(r["score_event_id"]), at=r["created_at"], kind=kind, task_ref=ref)
        if kind in ("status_change", "admin_override"):
            e.from_status = WorkerStatus(d["from"]) if d.get("from") else None
            e.to_status = WorkerStatus(d["to"]) if d.get("to") else None
        if kind == "status_change":
            e.reason = d.get("reason")
        if kind == "admin_override":
            e.reason = "admin_override"
            e.action = WorkerAction(d["action"]) if d.get("action") else None
            e.note = d.get("note")
            e.admin_id = UUID(d["admin_id"]) if d.get("admin_id") else None
            e.saga_id = UUID(d["saga_id"]) if d.get("saga_id") else None
        elif d.get("dispute_kind"):
            e.reason = d["dispute_kind"]
        hide = {"req_hash", "message", "note", "admin_id", "from", "to", "action", "task_ref"}
        e.detail = {k: v for k, v in d.items() if k not in hide and v is not None}
        return e

    async def _history_page(self, worker_id: UUID, limit: int, cursor: str | None, *,
                            with_sagas: bool = True) -> tuple[list[HistoryEntry], str | None]:
        cur = _dec(cursor, 2)
        args: list[Any] = [worker_id]
        cond = ""
        if cur:
            args.extend([_ts(cur[0]), cur[1]])
            cond = "AND (s.created_at, s.score_event_id::text) < ($2, $3)"
        args.append(limit * 2 + 2)      # status_change rows folded into overrides are dropped
        rows = await self.identity.fetch(
            "SELECT s.score_event_id, s.kind, s.task_id, s.detail, s.created_at, i.bucket "
            "FROM score_events s LEFT JOIN worker_task_index i ON i.worker_id = s.worker_id "
            f"AND i.task_id = s.task_id WHERE s.worker_id=$1 {cond} "
            f"ORDER BY s.created_at DESC, s.score_event_id::text DESC LIMIT ${len(args)}", *args)
        entries: list[HistoryEntry] = [e for r in rows if (e := self._entry(r)) is not None]
        if with_sagas:
            for s in await self.identity.fetch("SELECT * FROM sagas WHERE worker_id=$1", worker_id):
                base = {"saga_id": s["saga_id"], "saga_kind": s["kind"], "saga_state": s["state"],
                        "detail": {"queued": s["queued"], "passed": s["passed"], "failed": s["failed"]}}
                entries.append(HistoryEntry(entry_id=f"saga:{s['saga_id']}:start", at=s["created_at"],
                                            kind="saga_started", **base))
                if s["state"] in ("done", "failed"):
                    entries.append(HistoryEntry(entry_id=f"saga:{s['saga_id']}:done", at=s["updated_at"],
                                                kind="saga_done", **base))
        entries.sort(key=lambda e: (e.at, e.entry_id), reverse=True)
        if cur:
            at, eid = _ts(cur[0]), cur[1]
            entries = [e for e in entries if (e.at, e.entry_id) < (at, eid)]
        # score_events were limited above; entries older than the last fetched row could be missing
        if rows and len(rows) >= limit * 2 + 2:
            floor = (rows[-1]["created_at"], str(rows[-1]["score_event_id"]))
            entries = [e for e in entries if (e.at, e.entry_id) >= floor]
        more = len(entries) > limit
        entries = entries[:limit]
        nxt = _enc(entries[-1].at.isoformat(), entries[-1].entry_id) if more and entries else None
        return entries, nxt

    async def history(self, worker_id: UUID, limit: int = 50, cursor: str | None = None) -> HistoryPage:
        if not await self.identity.fetchval("SELECT 1 FROM workers WHERE worker_id=$1", worker_id):
            raise NotFound(f"worker {worker_id}")
        items, nxt = await self._history_page(worker_id, max(1, min(limit, 200)), cursor)
        return HistoryPage(items=items, next_cursor=nxt)

    # ------------------------------------------------------------------ admin: status action

    async def set_status(self, admin_id: UUID, worker_id: UUID, idempotency_key: str,
                         req: WorkerStatusAction) -> tuple[WorkerActionResult, bool]:
        res, replayed = await self.ladder.admin_set_status(admin_id, worker_id, idempotency_key, req)
        (item,) = await self._items([await self._worker_row(worker_id)])
        return WorkerActionResult(
            action=req.action, from_status=res["from"], to_status=res["to"],
            saga=await self.ladder._saga_summary(res["saga_id"]), message=res["message"],
            worker=item), replayed

    # ------------------------------------------------------------------ labeler: me

    async def me(self, worker_id: UUID, project_id: UUID | None = None) -> WorkerMe:
        w = await self.identity.fetchrow("SELECT * FROM workers WHERE worker_id=$1", worker_id)
        if w is None:
            raise NotFound(f"worker {worker_id}")
        trial_size = None
        if project_id is not None:
            trial_size = (await get_project(self.identity, project_id)).trial_size
        tz = w["timezone"] or "UTC"
        c = await self.identity.fetchrow(
            "WITH d AS (SELECT (date_trunc('day', now() AT TIME ZONE $2) AT TIME ZONE $2) AS s, "
            "           (now() AT TIME ZONE $2)::date AS today) "
            "SELECT d.today::text AS today, "
            " count(i.task_id) AS n, count(i.task_id) FILTER (WHERE i.status='approved') AS ok, "
            " count(i.task_id) FILTER (WHERE i.status='corrected') AS fixed "
            "FROM d LEFT JOIN worker_task_index i ON i.worker_id = $1 AND i.created_at >= d.s "
            " AND i.created_at < d.s + interval '1 day' GROUP BY d.today", worker_id, tz)
        un = await self._unseen(worker_id, w["feedback_seen_at"])
        return WorkerMe(
            worker_id=worker_id, status=w["status"], status_version=w["status_version"],
            flagged=w["flagged"], trial_passes=w["trial_passes"], checks_passed=w["checks_passed"],
            checks_failed=w["checks_failed"], timezone=w["timezone"], trial_size=trial_size,
            today=c["today"], labels_today=c["n"], approved_today=c["ok"], corrected_today=c["fixed"],
            feedback_unseen=un[0], corrections_unseen=un[1])

    async def _unseen(self, worker_id: UUID, seen_at: datetime | None) -> tuple[int, int]:
        r = await self.identity.fetchrow(
            "SELECT count(*) AS n, count(*) FILTER (WHERE source='correction' OR outcome='corrected') AS c "
            "FROM worker_feedback WHERE worker_id=$1 AND ($2::timestamptz IS NULL OR updated_at > $2)",
            worker_id, seen_at)
        return r["n"], r["c"]

    async def set_timezone(self, worker_id: UUID, tz: str) -> TimezoneResult:
        tz = tz.strip()
        try:
            ZoneInfo(tz)
            await self.identity.fetchval("SELECT now() AT TIME ZONE $1", tz)   # the database must know it too
        except (ZoneInfoNotFoundError, ValueError, OSError, asyncpg.PostgresError):
            raise InvalidPayload(f"{tz!r} is not an IANA time zone name (e.g. America/Bogota)") from None
        got = await self.identity.fetchval(
            "UPDATE workers SET timezone=$2, updated_at=now() WHERE worker_id=$1 AND timezone IS NULL "
            "RETURNING timezone", worker_id, tz)
        if got is not None:
            return TimezoneResult(timezone=got)
        cur = await self.identity.fetchrow("SELECT timezone FROM workers WHERE worker_id=$1", worker_id)
        if cur is None:
            raise NotFound(f"worker {worker_id}")
        if cur["timezone"] != tz:
            raise InvalidState(f"the time zone is already set to {cur['timezone']}")
        return TimezoneResult(timezone=tz)

    # ------------------------------------------------------------------ labeler: feedback

    @staticmethod
    def _fb(r: asyncpg.Record, seen_at: datetime | None) -> FeedbackItem:
        return FeedbackItem(
            feedback_id=r["feedback_id"], task_ref=mk_task_ref(r["bucket"], r["task_id"]),
            created_at=r["created_at"], updated_at=r["updated_at"], source=r["source"],
            outcome=r["outcome"], severity=r["severity"], is_recheck=r["is_recheck"],
            seen=seen_at is not None and r["updated_at"] <= seen_at, has_detail=r["source"] != "gold")

    async def feedback(self, worker_id: UUID, limit: int = 20, cursor: str | None = None) -> FeedbackPage:
        limit = max(1, min(limit, 100))
        w = await self.identity.fetchrow("SELECT feedback_seen_at FROM workers WHERE worker_id=$1", worker_id)
        if w is None:
            raise NotFound(f"worker {worker_id}")
        cur = _dec(cursor, 2)
        args: list[Any] = [worker_id]
        cond = ""
        if cur:
            args.extend([_ts(cur[0]), _uuid(cur[1])])
            cond = "AND (updated_at, feedback_id) < ($2, $3)"
        args.append(limit + 1)
        rows = await self.identity.fetch(
            f"SELECT * FROM worker_feedback WHERE worker_id=$1 {cond} "
            f"ORDER BY updated_at DESC, feedback_id DESC LIMIT ${len(args)}", *args)
        more = len(rows) > limit
        rows = rows[:limit]
        un = await self._unseen(worker_id, w["feedback_seen_at"])
        return FeedbackPage(
            items=[self._fb(r, w["feedback_seen_at"]) for r in rows],
            next_cursor=_enc(rows[-1]["updated_at"].isoformat(), rows[-1]["feedback_id"]) if more else None,
            unseen=un[0], corrections_unseen=un[1])

    async def mark_feedback_seen(self, worker_id: UUID, up_to: datetime | None = None) -> FeedbackSeenResult:
        up_to = up_to or datetime.now(timezone.utc)
        if up_to.tzinfo is None:
            up_to = up_to.replace(tzinfo=timezone.utc)
        up_to = min(up_to, datetime.now(timezone.utc) + timedelta(seconds=5))
        row = await self.identity.fetchrow(
            "UPDATE workers SET feedback_seen_at = GREATEST(COALESCE(feedback_seen_at, $2), $2) "
            "WHERE worker_id=$1 RETURNING feedback_seen_at", worker_id, up_to)
        if row is None:
            raise NotFound(f"worker {worker_id}")
        un = await self._unseen(worker_id, row["feedback_seen_at"])
        return FeedbackSeenResult(seen_at=row["feedback_seen_at"], unseen=un[0])

    async def feedback_detail(self, worker_id: UUID, task_ref: str) -> FeedbackDetail:
        try:
            bucket, task_id = parse_task_ref(task_ref)
        except ValueError:
            raise NotFound(f"task {task_ref}") from None
        fb = await self.identity.fetchrow(
            "SELECT * FROM worker_feedback WHERE worker_id=$1 AND task_id=$2", worker_id, task_id)
        seen = await self.identity.fetchval("SELECT feedback_seen_at FROM workers WHERE worker_id=$1", worker_id)
        if fb is None or fb["source"] == "gold" or fb["bucket"] != bucket:
            raise NotFound(f"no feedback for task {task_ref}")

        async def read(pool: asyncpg.Pool, _sid: str) -> dict[str, Any] | None:
            async with bucket_read(pool, bucket) as conn:
                t = await conn.fetchrow("SELECT task_id, kind, asset_id, project_id FROM tasks WHERE task_id=$1",
                                        task_id)
                lv = await conn.fetchrow(
                    "SELECT label_id, worker_id, payload, schema_id, schema_version, created_at "
                    "FROM label_versions WHERE task_id=$1", task_id)
                if t is None or lv is None or lv["worker_id"] != worker_id or t["kind"] == "gold":
                    return None           # not this caller's label (or gold): hide it
                return {
                    "task": t, "label": lv,
                    "asset": await conn.fetchrow("SELECT * FROM assets WHERE asset_id=$1", t["asset_id"]),
                    "correction": await conn.fetchrow(
                        "SELECT payload, score, created_at, review_id FROM label_corrections "
                        "WHERE task_id=$1 ORDER BY created_at DESC LIMIT 1", task_id),
                    "review": await conn.fetchrow(
                        "SELECT reason, decision, outcome FROM reviews WHERE reviewed_task_id=$1 "
                        "ORDER BY created_at DESC LIMIT 1", task_id),
                    "dispute": await conn.fetchrow(
                        "SELECT resolution, resolution_note FROM disputes WHERE task_id=$1 "
                        "AND state='resolved' ORDER BY resolved_at DESC LIMIT 1", task_id)}

        data = await self.router.with_bucket(bucket, read)
        if data is None:
            raise NotFound(f"no feedback for task {task_ref}")
        project = await get_project(self.identity, data["task"]["project_id"])
        a = data["asset"]
        renditions = a["renditions"] or {}
        asset = AssetView(asset_id=a["asset_id"], media_type=a["media_type"],
                          thumb_url=renditions.get("thumb"), media_url=a["s3_key"] or None,
                          work_url=renditions.get("work") or (a["s3_key"] or None),
                          width=a["width"], height=a["height"], duration_ms=a["duration_ms"])
        lv, corr, rv, dp = data["label"], data["correction"], data["review"], data["dispute"]
        corrected = None
        if corr is not None:
            corrected = FeedbackLabel(payload=dict(corr["payload"]), created_at=corr["created_at"],
                                      severity=fb["severity"], score=float(corr["score"]))
        return FeedbackDetail(
            feedback=self._fb(fb, seen), asset=asset, project=project_brief(project),
            schema_id=lv["schema_id"], schema_version=lv["schema_version"],
            original=FeedbackLabel(payload=dict(lv["payload"]), created_at=lv["created_at"]),
            corrected=corrected, reason=parse_reason(rv["reason"]) if rv else None,
            admin_note=(dp["resolution_note"] or None) if dp else None)

    # ------------------------------------------------------------------ reviewer: calls changed by an admin

    async def reviewer_calls(self, worker_id: UUID, limit: int = 20, cursor: str | None = None) -> ReviewerCalls:
        w = await self.identity.fetchrow(
            "SELECT w.status, rs.calls, rs.upheld, rs.overturned FROM workers w "
            "LEFT JOIN reviewer_stats rs ON rs.worker_id = w.worker_id WHERE w.worker_id=$1", worker_id)
        if w is None:
            raise NotFound(f"worker {worker_id}")
        if w["status"] != WorkerStatus.REVIEWER and not (w["calls"] or 0):
            raise WorkerNotAllowed("only reviewers have calls")
        limit = max(1, min(limit, 100))
        cur = _dec(cursor, 2)
        args: list[Any] = [worker_id]
        cond = ""
        if cur:
            args.extend([_ts(cur[0]), _uuid(cur[1])])
            cond = "AND (created_at, score_event_id) < ($2, $3)"
        args.append(limit + 1)
        rows = await self.identity.fetch(
            "SELECT score_event_id, task_id, detail, created_at FROM score_events WHERE worker_id=$1 "
            f"AND kind='reviewer_overturned' {cond} ORDER BY created_at DESC, score_event_id DESC "
            f"LIMIT ${len(args)}", *args)
        more = len(rows) > limit
        rows = rows[:limit]
        items = []
        for r in rows:
            d = r["detail"] or {}
            if not d.get("task_ref"):
                continue
            ch = d.get("choice")
            items.append(ReviewerCallItem(
                task_ref=d["task_ref"], decided_at=r["created_at"],
                call="fix" if d.get("call") == "fix" else "reject",
                admin_choice=ch if ch and ch != "None" else None, admin_note=d.get("note")))
        last = await self.identity.fetchrow(
            "SELECT count(*) AS n, count(*) FILTER (WHERE kind='reviewer_upheld') AS up FROM ("
            f" SELECT kind FROM score_events WHERE worker_id=$1 AND kind IN {_REVIEWER_KINDS} "
            f" ORDER BY created_at DESC LIMIT {REVIEWER_WINDOW}) x", worker_id)
        return ReviewerCalls(
            summary=reviewer_summary(w["calls"] or 0, w["upheld"] or 0, w["overturned"] or 0,
                                     last["n"], last["up"]),
            items=items,
            next_cursor=_enc(rows[-1]["created_at"].isoformat(), rows[-1]["score_event_id"]) if more else None)
