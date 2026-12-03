"""Invariant checker — docs/contracts/invariants.md I1–I13 (I13 = an export file, `check_export`).

    python -m tests.invariants.check --identity <dsn> [--run <run_dir>] [--json out.json]
           [--prev-counts counts.json] [--no-probe] [--strict-extra]

    from tests.invariants.check import check
    report = await check(identity_dsn, run_dir=None)

Reads the identity DB, every shard registered in identity `shards` (state active/draining), and the
optional run artefacts in <run_dir>:
  * acks.jsonl          — one JSON object per 2xx mutating response (tolerant field names, see
                          `_norm_ack`); claim acks (op=claim) are also accepted.
  * metrics JSON        — `metrics.json` (or any *.json with an `event_ids` key) from the events
                          metrics consumer, plus `<path>.journal` lines `event_id\\tevent_type`.
  * audit JSONL         — `audit/**/*.jsonl` or `audit*.jsonl`; counted DISTINCT by event_id
                          (decisions.md #8: a batch duplicated across a restart is accepted).
  * counts.json         — previous row-count snapshot for I12 (or --prev-counts).

Everything big is checked with set-based SQL per shard (acks / metrics ids are bulk-copied into a
TEMP table and anti-joined). Result: `Report.violations` (I1–I12, exactly as invariants.md
words them), `Report.extra` (other contract checks from behavior.md; not counted as invariant
violations unless --strict-extra), `Report.notes` (quiescence/coverage remarks).
"""
from __future__ import annotations

import argparse
import asyncio
import glob
import json
import math
import os
import re
import sys
import time
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable
from uuid import UUID

import asyncpg

STATUS_CACHE_TTL_S = 5
PROMOTION_MIN_CHECKS = 200
PROMOTION_MAX_FAIL_RATE = 0.01
CUTOFF_MIN_ADDITIONAL_BAD = 1

BUCKETED = ["assets", "tasks", "leases", "label_versions", "reviews", "label_corrections",
            "task_skips", "consensus_pairs", "disputes", "work_ledger", "export_exclusions", "idempotency_keys",
            "outbox"]
APPEND_ONLY = ["leases", "label_versions", "reviews", "label_corrections", "task_skips", "consensus_pairs",
               "work_ledger", "export_exclusions", "idempotency_keys"]
SPOT_CHECK_STATUSES = {"standard", "flagged", "reviewer"}
NON_TERMINAL = ("queued", "leased", "submitted")
_ACTIVE = ("EXISTS (SELECT 1 FROM owned_buckets ob WHERE ob.bucket = {0}.bucket "
           "AND ob.state = 'active')")


# =========================================================================== report


_CAP = re.compile(r"\s+LIMIT\s+(\d+)\s*$", re.S)


async def _fetch(conn: asyncpg.Connection, sql: str, *args: Any) -> list:
    """Run a checker query. A trailing `LIMIT n` (cap on reported rows) is applied OUTSIDE a
    MATERIALIZED CTE: otherwise the planner picks fast-start nested loops expecting to find n
    violations early — on a clean shard (zero violations) that is O(rows²)."""
    m = _CAP.search(sql)
    if m:
        sql = f"WITH _q AS MATERIALIZED ({sql[:m.start()]}) SELECT * FROM _q LIMIT {m.group(1)}"
    return await conn.fetch(sql, *args)


async def _connect(dsn: str) -> asyncpg.Connection:
    conn = await asyncpg.connect(dsn, command_timeout=600)
    for t in ("jsonb", "json"):
        await conn.set_type_codec(t, encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
    return conn


@dataclass
class Violation:
    id: str
    invariant: str
    entity_ids: dict[str, Any]
    detail: str


@dataclass
class Report:
    violations: list[Violation] = field(default_factory=list)
    extra: list[Violation] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)
    counts: dict[str, dict[str, int]] = field(default_factory=dict)
    quiescent: bool = True
    _n: Counter = field(default_factory=Counter)

    @property
    def ok(self) -> bool:
        return not self.violations

    def add(self, inv: str, detail: str, **ids: Any) -> None:
        self._n[inv] += 1
        self.violations.append(Violation(f"{inv}-{self._n[inv]}", inv,
                                         {k: _s(v) for k, v in ids.items()}, detail))

    def add_extra(self, tag: str, detail: str, **ids: Any) -> None:
        self._n[tag] += 1
        self.extra.append(Violation(f"{tag}-{self._n[tag]}", tag,
                                    {k: _s(v) for k, v in ids.items()}, detail))

    def by_invariant(self) -> dict[str, int]:
        return dict(Counter(v.invariant for v in self.violations))

    def to_json(self) -> dict:
        return {"ok": self.ok, "quiescent": self.quiescent, "by_invariant": self.by_invariant(),
                "violations": [asdict(v) for v in self.violations],
                "extra": [asdict(v) for v in self.extra], "notes": self.notes,
                "stats": self.stats, "counts": self.counts}

    def summary(self, limit: int = 20) -> str:
        lines = [f"invariants: {'OK' if self.ok else 'FAILED'} — {len(self.violations)} violations "
                 f"{self.by_invariant()}; extra={len(self.extra)}; quiescent={self.quiescent}"]
        for v in self.violations[:limit]:
            lines.append(f"  {v.id}: {v.detail} {v.entity_ids}")
        for v in self.extra[:limit]:
            lines.append(f"  (extra) {v.id}: {v.detail} {v.entity_ids}")
        for n in self.notes[:limit]:
            lines.append(f"  note: {n}")
        return "\n".join(lines)


def _s(v: Any) -> Any:
    if isinstance(v, (UUID,)):
        return str(v)
    if isinstance(v, (list, tuple, set)):
        return [_s(x) for x in v]
    return v


# =========================================================================== run artefacts


def _get(d: dict, *names: str) -> Any:
    for n in names:
        if n in d and d[n] is not None:
            return d[n]
    return None


def _uuid(v: Any) -> UUID | None:
    if v is None:
        return None
    try:
        return v if isinstance(v, UUID) else UUID(str(v))
    except ValueError:
        return None


def _parse_ref(ref: Any, prefix: str) -> tuple[int, UUID] | None:
    if not isinstance(ref, str) or len(ref) != 36 or not ref.startswith(prefix):
        return None
    try:
        return int(ref[1:4], 16), UUID(hex=ref[4:])
    except ValueError:
        return None


@dataclass
class Ack:
    op: str
    task_ref: str | None
    bucket: int | None
    task_id: UUID | None
    worker: UUID | None
    key: str | None
    label_id: UUID | None
    review_id: UUID | None
    dispute_bucket: int | None
    dispute_id: UUID | None
    lease_token: int | None
    replay: bool
    body_hash: str | None
    line: int


def _norm_ack(d: dict, line: int) -> Ack | None:
    status = _get(d, "status", "http_status", "status_code", "code")
    try:
        if status is not None and not 200 <= int(status) < 300:
            return None
    except (TypeError, ValueError):
        pass
    body = d.get("body") if isinstance(d.get("body"), dict) else {}
    tref = _get(d, "task_ref") or body.get("task_ref")
    pr = _parse_ref(tref, "t")
    label_id = _uuid(_get(d, "label_id") or body.get("label_id"))
    review_id = _uuid(_get(d, "review_id") or body.get("review_id"))
    dref = _get(d, "dispute_ref") or body.get("dispute_ref")
    dp = _parse_ref(dref, "d")
    d_bucket, d_id = (dp if dp else (None, _uuid(_get(d, "dispute_id"))))
    op = str(_get(d, "op", "operation", "kind", "endpoint") or "").lower()
    if "claim" in op:
        op = "claim"
    elif "review" in op or "decide" in op:
        op = "review"
    elif "resolve" in op or "admin" in op:
        op = "resolve"
    elif "submit" in op or "label" in op:
        op = "submit"
    elif "release" in op:
        op = "release"
    elif review_id:
        op = "review"
    elif d_id and not label_id:
        op = "resolve"
    elif label_id:
        op = "submit"
    elif _get(d, "lease_token") is not None:
        op = "claim"
    else:
        op = op or "unknown"
    if op == "review" and d_id and not review_id:
        pass
    tok = _get(d, "lease_token", "token")
    if tok is None:
        tok = body.get("lease_token")
    replay = _get(d, "replay", "replayed", "replay_header", "idempotent_replay", "is_replay")
    return Ack(op=op, task_ref=tref, bucket=pr[0] if pr else None, task_id=pr[1] if pr else None,
               worker=_uuid(_get(d, "worker", "worker_id", "admin_id", "reviewer_id")),
               key=_get(d, "key", "idempotency_key", "idem_key", "idempotency"),
               label_id=label_id, review_id=review_id, dispute_bucket=d_bucket, dispute_id=d_id,
               lease_token=int(tok) if tok is not None else None,
               replay=str(replay).lower() in ("true", "1", "yes"),
               body_hash=_get(d, "body_hash", "response_hash", "body_sha256", "response_sha256"),
               line=line)


def read_acks(run_dir: Path) -> list[Ack]:
    out: list[Ack] = []
    for p in sorted(set(glob.glob(str(run_dir / "acks*.jsonl")) +
                        glob.glob(str(run_dir / "**" / "acks*.jsonl"), recursive=True))):
        with open(p, "rb") as f:
            for i, raw in enumerate(f, 1):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    d = json.loads(raw)
                except ValueError:
                    continue   # torn last line of a killed harness: not an ack
                if isinstance(d, dict):
                    a = _norm_ack(d, i)
                    if a is not None:
                        out.append(a)
    return out


def read_metrics_ids(run_dir: Path) -> tuple[set[str] | None, dict]:
    ids: set[str] = set()
    meta: dict[str, Any] = {"files": []}
    found = False
    cands = [run_dir / "metrics.json"] + [Path(p) for p in glob.glob(str(run_dir / "*.json"))]
    seen: set[Path] = set()
    for p in cands:
        if p in seen or not p.exists() or p.name in ("counts.json", "invariants.json"):
            continue
        seen.add(p)
        try:
            d = json.loads(p.read_text())
        except ValueError:
            continue
        if not isinstance(d, dict) or "event_ids" not in d:
            continue
        found = True
        meta["files"].append(str(p))
        ids.update(str(x) for x in d.get("event_ids", []))
        for k in ("deliveries", "duplicates"):
            meta[k] = meta.get(k, 0) + int(d.get(k, 0) or 0)
        j = Path(str(p) + ".journal")
        if j.exists():
            for line in j.read_text().splitlines():
                eid = line.split("\t", 1)[0].strip()
                if eid:
                    ids.add(eid)
    return (ids if found else None), meta


def read_audit_ids(run_dir: Path) -> tuple[set[str] | None, int]:
    files = set(glob.glob(str(run_dir / "audit" / "**" / "*.jsonl"), recursive=True))
    files |= set(glob.glob(str(run_dir / "audit*.jsonl")))
    if not files:
        return None, 0
    ids: set[str] = set()
    lines = 0
    for p in files:
        with open(p, "rb") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    d = json.loads(raw)
                except ValueError:
                    continue
                lines += 1
                if isinstance(d, dict) and d.get("event_id"):
                    ids.add(str(d["event_id"]))
    return ids, lines


# =========================================================================== identity side


@dataclass
class World:
    shards: dict[str, str]
    bucket_map: dict[int, tuple[str, int]]
    live_migrations: list[asyncpg.Record]
    cleaned_migrations: list[asyncpg.Record]
    projects: dict[UUID, asyncpg.Record]
    cut_off: dict[UUID, Any]          # worker -> cut_off status-change time
    workers_n: int
    cut_off_active: set = field(default_factory=set)   # cut_off workers whose cutoff saga is live


async def _load_world(idc: asyncpg.Connection) -> World:
    shards = {r["shard_id"]: r["dsn"] for r in await idc.fetch(
        "SELECT shard_id, dsn FROM shards WHERE state IN ('active','draining') ORDER BY shard_id")}
    bmap = {r["bucket"]: (r["shard_id"], r["epoch"]) for r in await idc.fetch(
        "SELECT bucket, shard_id, epoch FROM bucket_shard_map")}
    live = await idc.fetch("SELECT * FROM bucket_migrations WHERE phase NOT IN ('cleaned','aborted')")
    cleaned = await idc.fetch("SELECT * FROM bucket_migrations WHERE phase = 'cleaned'")
    projects = {r["project_id"]: r for r in await idc.fetch("SELECT * FROM projects")}
    cut = {r["worker_id"]: r["t"] for r in await idc.fetch(
        "SELECT w.worker_id, (SELECT max(s.created_at) FROM score_events s WHERE "
        " s.worker_id = w.worker_id AND s.kind='status_change' AND s.detail->>'to'='cut_off') AS t "
        "FROM workers w WHERE w.status = 'cut_off'")}
    n = await idc.fetchval("SELECT count(*) FROM workers")
    active = {r["worker_id"] for r in await idc.fetch(
        "SELECT worker_id FROM sagas WHERE kind='cutoff_recheck' AND state IN ('running','waiting_results')")}
    return World(shards, bmap, live, cleaned, projects, cut, n, active & set(cut))


async def _check_identity(idc: asyncpg.Connection, rep: Report, world: World) -> None:
    # ---- I2: score_events unique on (source_event_id, worker_id, kind)
    dup = await idc.fetch(
        "SELECT source_event_id, worker_id, kind, count(*) n FROM score_events "
        "GROUP BY 1,2,3 HAVING count(*) > 1 LIMIT 1000")
    for r in dup:
        rep.add("I2", f"score_events applied {r['n']}x for one (source_event_id, worker, kind)",
                source_event_id=r["source_event_id"], worker_id=r["worker_id"], kind=r["kind"])
    has_uniq = await idc.fetchval(
        "SELECT count(*) FROM pg_index i JOIN pg_class c ON c.oid=i.indrelid "
        "WHERE c.relname='score_events' AND i.indisunique AND i.indnatts = 3")
    if not has_uniq:
        rep.add("I2", "score_events lacks UNIQUE (source_event_id, worker_id, kind)")

    # ---- I8: ladder replay
    await _check_ladder_replay(idc, rep)

    # ---- quiescence: sagas
    active = await idc.fetchval("SELECT count(*) FROM sagas WHERE state IN ('running','waiting_results')")
    if active:
        rep.quiescent = False
        rep.notes.append(f"{active} recheck saga(s) still running/waiting_results (not quiescent)")
    sagas_bad = await idc.fetch("SELECT saga_id, worker_id, queued, passed, failed FROM sagas "
                                "WHERE passed + failed > queued")
    for r in sagas_bad:
        rep.add_extra("X-saga-count", f"saga passed+failed ({r['passed']}+{r['failed']}) > queued "
                      f"({r['queued']}) — a decision was double-counted",
                      saga_id=r["saga_id"], worker_id=r["worker_id"])


_ADMIN_MOVES = {
    "probation": ({"standard", "flagged", "reviewer"}, {"probation"}),
    "cut_off": ({"trial", "trial_failed", "standard", "flagged", "reviewer", "probation"}, {"cut_off"}),
    "reinstate": ({"trial_failed", "cut_off", "flagged"}, {"trial", "standard"}),
    "promote": ({"standard", "flagged"}, {"reviewer"}),
    "demote": ({"reviewer"}, {"standard"}),
}
_ADMIN_SAGA = {"probation": "probation_recheck", "cut_off": "cutoff_recheck"}


def _admin_override_ok(row, frm, to, ver, change_detail, sagas) -> tuple[bool, str]:
    """I8: an admin status change (decisions.md #68) must be justified by its own `admin_override`
    fact: the admin id and a note, an action that allows frm -> to, a started recheck saga where the
    action starts one, and a status_change row that says reason admin_override."""
    if row is None:
        return False, "admin_override fact missing"
    d = row["detail"]
    d = json.loads(d) if isinstance(d, str) else (d or {})
    if not d.get("admin_id"):
        return False, "admin_override carries no admin id"
    if not str(d.get("note") or "").strip():
        return False, "admin_override carries no note"
    action = d.get("action")
    if action not in _ADMIN_MOVES:
        return False, f"unknown admin action {action!r}"
    froms, tos = _ADMIN_MOVES[action]
    if frm not in froms or to not in tos or (d.get("from"), d.get("to")) != (frm, to):
        return False, f"action {action} does not allow {frm} -> {to} (override says {d.get('from')} -> {d.get('to')})"
    if (action == "reinstate" and frm == "trial_failed") != bool(d.get("trial_reset")):
        return False, "trial_reset must be set exactly for reinstate trial_failed -> trial"
    if change_detail.get("reason") != "admin_override":
        return False, "status_change of an admin action must say reason admin_override"
    kind = _ADMIN_SAGA.get(action)
    if kind and not any(s["kind"] == kind and s["started_status_version"] == ver for s in sagas):
        return False, f"action {action} started no {kind} saga at status version {ver}"
    return True, ""


async def _check_ladder_replay(idc: asyncpg.Connection, rep: Report) -> None:
    """I8 part 1: every worker's status is the one implied by replaying their score_events through
    §7. Status changes are ordered by detail.status_version (not created_at = tx start). Each
    change must be justified by its triggering fact (same source_event_id) or by its saga."""
    workers = {r["worker_id"]: r for r in await idc.fetch("SELECT * FROM workers")}
    changes = await idc.fetch(
        "SELECT worker_id, source_event_id, created_at, detail FROM score_events "
        "WHERE kind='status_change' ORDER BY worker_id, (detail->>'status_version')::bigint")
    facts = {(r["worker_id"], r["source_event_id"]): r for r in await idc.fetch(
        "SELECT s.worker_id, s.source_event_id, array_agg(s.kind) AS kinds, max(s.created_at) AS t "
        "FROM score_events s WHERE s.kind <> 'status_change' AND s.source_event_id IN "
        " (SELECT source_event_id FROM score_events WHERE kind='status_change') "
        "GROUP BY 1,2")}
    # decisions.md #54: a gold_fail whose task an admin overturned (gold_overturned fact) counts as
    # a pass: gf / gp below are the EFFECTIVE counts.
    # decisions.md #70: an admin reinstate of a trial_failed worker starts a NEW trial: gold facts up to
    # that override (by seq: facts are inserted under the worker row lock, so seq orders them) belong to
    # the old trial and are not counted.
    resets = {r["worker_id"]: r["rs"] for r in await idc.fetch(
        "SELECT worker_id, max(seq) rs FROM score_events WHERE kind='admin_override' "
        "AND detail->>'trial_reset' = 'true' GROUP BY 1")}
    overrides = {(r["worker_id"], r["source_event_id"]): r for r in await idc.fetch(
        "SELECT worker_id, source_event_id, detail, seq FROM score_events WHERE kind='admin_override'")}
    agg = {r["worker_id"]: r for r in await idc.fetch(
        "SELECT s.worker_id, "
        " count(*) FILTER (WHERE s.kind='gold_pass' AND COALESCE(s.seq,0) > COALESCE(r.rs,0)) "
        "   + count(*) FILTER (WHERE s.kind='gold_fail' AND o.task_id IS NOT NULL "
        "                      AND COALESCE(s.seq,0) > COALESCE(r.rs,0)) gp, "
        " count(*) FILTER (WHERE s.kind='gold_fail' AND o.task_id IS NULL "
        "                  AND COALESCE(s.seq,0) > COALESCE(r.rs,0)) gf, "
        " count(*) FILTER (WHERE s.kind='check_pass') cp, "
        " count(*) FILTER (WHERE s.kind='check_fail') cf, "
        " count(*) FILTER (WHERE s.kind='recheck_fail') rf "
        "FROM score_events s LEFT JOIN (SELECT DISTINCT worker_id, task_id FROM score_events "
        " WHERE kind='gold_overturned') o ON o.worker_id = s.worker_id AND o.task_id = s.task_id "
        "LEFT JOIN (SELECT worker_id, max(seq) rs FROM score_events WHERE kind='admin_override' "
        " AND detail->>'trial_reset' = 'true' GROUP BY 1) r ON r.worker_id = s.worker_id "
        "GROUP BY s.worker_id")}
    sagas = defaultdict(list)
    for r in await idc.fetch("SELECT * FROM sagas ORDER BY created_at"):
        sagas[r["worker_id"]].append(r)
    tagged = Counter()
    for r in await idc.fetch("SELECT detail->>'probation_saga' AS s FROM score_events "
                             "WHERE kind='check_fail' AND detail ? 'probation_saga'"):
        tagged[r["s"]] += 1
    trial_sizes: dict[str, int] = {}
    for r in await idc.fetch("SELECT project_id::text p, trial_size FROM projects"):
        trial_sizes[r["p"]] = r["trial_size"]
    gold_proj = {r["worker_id"]: r["p"] for r in await idc.fetch(
        "SELECT DISTINCT ON (worker_id) worker_id, detail->>'project_id' p FROM score_events "
        "WHERE kind IN ('gold_pass','gold_fail','gold_overturned') "
        "ORDER BY worker_id, created_at DESC")}
    import uuid as _uuid_mod

    # check_fail facts later than (last status change + 1 s): those should have moved the worker
    cf_after = {r["worker_id"]: r["n"] for r in await idc.fetch(
        "WITH last AS (SELECT worker_id, max(created_at) t FROM score_events "
        " WHERE kind='status_change' GROUP BY 1) "
        "SELECT s.worker_id, count(*) n FROM score_events s LEFT JOIN last l USING (worker_id) "
        "WHERE s.kind='check_fail' AND (l.t IS NULL OR s.created_at > l.t + interval '1 second') "
        "GROUP BY 1")}
    by_worker = defaultdict(list)
    for c in changes:
        by_worker[c["worker_id"]].append(c)

    for wid, w in workers.items():
        chain = by_worker.get(wid, [])
        a = agg.get(wid)
        gp, gf, cp, cf = (a["gp"], a["gf"], a["cp"], a["cf"]) if a else (0, 0, 0, 0)
        # counters must equal the fact counts (each fact applied exactly once)
        if w["checks_passed"] != cp or w["checks_failed"] != cf:
            rep.add("I8", f"counters checks_passed/failed={w['checks_passed']}/{w['checks_failed']} "
                    f"but score_events has {cp}/{cf}", worker_id=wid)
        if w["trial_passes"] > gp:
            rep.add("I8", f"trial_passes={w['trial_passes']} > gold_pass facts {gp}", worker_id=wid)
        prev_to, prev_ver = None, None
        for c in chain:
            d = c["detail"] or {}
            if isinstance(d, str):
                d = json.loads(d)
            frm, to = d.get("from"), d.get("to")
            ver = int(d.get("status_version", 0))
            if prev_to is not None and frm != prev_to:
                rep.add("I8", f"status chain broken: change v{ver} from {frm} but previous was {prev_to}",
                        worker_id=wid)
            if prev_ver is not None and ver != prev_ver + 1:
                rep.add("I8", f"status_version jumps {prev_ver} -> {ver}", worker_id=wid)
            prev_to, prev_ver = to, ver
            f = facts.get((wid, c["source_event_id"]))
            kinds = set(f["kinds"]) if f else set()
            ok, why = True, ""
            if "admin_override" in kinds:
                ok, why = _admin_override_ok(overrides.get((wid, c["source_event_id"])), frm, to, ver,
                                             d, sagas.get(wid, []))
            elif frm in ("trial", "trial_failed") and to == "standard":
                ts = trial_sizes.get(gold_proj.get(wid) or "", 100)
                # from trial: a pass (or a gold_fail an admin had already overturned); from
                # trial_failed: only the overturn itself (decisions.md #54)
                trig = ({"gold_pass", "gold_fail", "gold_overturned"} if frm == "trial"
                        else {"gold_overturned"})
                ok = bool(kinds & trig) and gp >= ts and gf == 0
                why = f"needs {ts} gold passes and no gold fail (has {gp}/{gf})"
            elif frm == "trial" and to == "trial_failed":
                ok, why = "gold_fail" in kinds, "needs a gold_fail fact"
            elif frm == "trial_failed" and to == "trial":
                ok, why = "gold_overturned" in kinds, "needs a gold_overturned fact (#54)"
            elif to == "probation":
                ok = frm in SPOT_CHECK_STATUSES and "check_fail" in kinds
                why = "needs a check_fail fact while standard/flagged/reviewer"
            elif to == "reviewer":
                tot = cp + cf
                ok = (frm == "standard" and "check_pass" in kinds and tot >= PROMOTION_MIN_CHECKS
                      and cf / max(tot, 1) <= PROMOTION_MAX_FAIL_RATE + 1e-9)
                why = f"promotion needs >= {PROMOTION_MIN_CHECKS} checks, fail rate <= 1% ({cp}/{cf})"
            elif frm == "probation" and to in ("flagged", "cut_off"):
                ps = [s for s in sagas.get(wid, []) if s["kind"] == "probation_recheck"
                      and _uuid_mod.uuid5(s["saga_id"], "outcome") == c["source_event_id"]]
                if not ps:
                    ok, why = False, "probation outcome without its probation_recheck saga"
                else:
                    s = ps[0]
                    bad = s["failed"] + tagged.get(str(s["saga_id"]), 0)
                    want = "cut_off" if bad >= CUTOFF_MIN_ADDITIONAL_BAD else "flagged"
                    ok = s["state"] == "done" and to == want
                    why = f"saga additional bad={bad} implies {want}"
            else:
                ok, why = False, f"transition {frm} -> {to} is not a §7 transition"
            if not ok:
                rep.add("I8", f"status change {frm}->{to} (v{ver}) not implied by score_events: {why}",
                        worker_id=wid, source_event_id=c["source_event_id"])
        if chain:
            if prev_to != w["status"]:
                rep.add("I8", f"workers.status={w['status']} but replayed status={prev_to}",
                        worker_id=wid)
            if prev_ver != w["status_version"]:
                rep.add("I8", f"workers.status_version={w['status_version']} but last change v{prev_ver}",
                        worker_id=wid)
        # transitions the facts imply but that never happened
        st = w["status"]
        if st == "trial" and gf > 0:
            rep.add("I8", "worker still trial despite a gold_fail fact", worker_id=wid)
        if st == "trial":
            ts = trial_sizes.get(gold_proj.get(wid) or "", 100)
            if gp >= ts and gf == 0:
                rep.add("I8", f"worker still trial with {gp} gold passes >= trial_size {ts}",
                        worker_id=wid)
        if st in SPOT_CHECK_STATUSES and cf > 0:
            n_after = cf_after.get(wid, 0)
            if n_after:
                rep.add("I8", f"status {st} but {n_after} check_fail fact(s) since entering it "
                        "(should be probation)", worker_id=wid)
        last_override = bool(chain) and ((chain[-1]["detail"] if not isinstance(chain[-1]["detail"], str)
                                          else json.loads(chain[-1]["detail"])) or {}).get("reason") == "admin_override"
        if (w["trial_reset_seq"] or 0) != (resets.get(wid) or 0):
            rep.add("I8", f"workers.trial_reset_seq={w['trial_reset_seq']} but the last reinstate-to-trial "
                    f"override has seq {resets.get(wid)}", worker_id=wid)
        if st == "standard" and not w["flagged"] and not last_override and \
                cp + cf >= PROMOTION_MIN_CHECKS and cf / (cp + cf) <= PROMOTION_MAX_FAIL_RATE:
            rep.add("I8", f"standard worker meets promotion ({cp} passes, {cf} fails) but not reviewer",
                    worker_id=wid)
        if st == "probation":
            done = [s for s in sagas.get(wid, []) if s["kind"] == "probation_recheck"]
            if done and all(s["state"] == "done" for s in done) and chain and \
                    chain[-1]["created_at"] <= done[-1]["created_at"]:
                rep.add("I8", "probation saga done but worker still on probation", worker_id=wid)


# =========================================================================== per-shard checks


async def _temp_uuid_table(conn: asyncpg.Connection, name: str, cols: list[str],
                           rows: list[tuple]) -> None:
    coldefs = ", ".join(f"{c} {t}" for c, t in (x.split(":") for x in cols))
    await conn.execute(f"CREATE TEMP TABLE {name} ({coldefs})")
    names = [x.split(":")[0] for x in cols]
    if rows:
        await conn.copy_records_to_table(name, records=rows, columns=names)
    await conn.execute(f"ANALYZE {name}")


async def _check_shard(sid: str, dsn: str, rep: Report, world: World, acks: list[Ack],
                       metrics_ids: set[str] | None, audit_ids: set[str] | None,
                       prev_counts: dict | None, probe: bool, lock: asyncio.Lock) -> dict:
    out: dict[str, Any] = {}
    conn = await _connect(dsn)
    vs: list[tuple] = []          # (kind, inv, detail, ids) collected then merged under the lock

    def V(inv: str, detail: str, **ids: Any) -> None:
        vs.append(("v", inv, f"[{sid}] {detail}", ids))

    def X(tag: str, detail: str, **ids: Any) -> None:
        vs.append(("x", tag, f"[{sid}] {detail}", ids))

    notes: list[str] = []
    try:
        await conn.execute("SET statement_timeout = 0")
        live_buckets = {m["bucket"] for m in world.live_migrations
                        if sid in (m["source_shard"], m["target_shard"])}
        # ------------------------------------------------------------------ I6
        owned = {r["bucket"]: (r["state"], r["epoch"]) for r in await _fetch(conn, 
            "SELECT bucket, state, epoch FROM owned_buckets")}
        out["owned"] = owned
        for table in BUCKETED:
            for r in await _fetch(conn, 
                    f"SELECT t.bucket, count(*) n FROM {table} t WHERE NOT EXISTS (SELECT 1 FROM "
                    f"owned_buckets ob WHERE ob.bucket = t.bucket AND ob.state='active') GROUP BY 1"):
                if r["bucket"] in live_buckets:
                    continue
                V("I6", f"{r['n']} {table} row(s) of bucket {r['bucket']} on a shard that does not "
                  f"actively own it", bucket=r["bucket"], shard=sid, table=table)

        # ------------------------------------------------------------------ I2 (DB side)
        for r in await _fetch(conn, "SELECT task_id, count(*) n FROM label_versions GROUP BY 1 "
                                  "HAVING count(*) > 1 LIMIT 1000"):
            V("I2", f"{r['n']} label_versions for one task", task_id=r["task_id"])
        for r in await _fetch(conn, "SELECT task_id, entry_type, count(*) n FROM work_ledger "
                                  "GROUP BY 1,2 HAVING count(*) > 1 LIMIT 1000"):
            V("I2", f"{r['n']} work_ledger '{r['entry_type']}' rows for one task", task_id=r["task_id"])
        # label_corrections (decisions.md #49): at most one correction per review (also a UNIQUE),
        # and a correction lives in its task's bucket and names that task's label.
        for r in await _fetch(conn, "SELECT review_id, count(*) n FROM label_corrections GROUP BY 1 "
                                  "HAVING count(*) > 1 LIMIT 1000"):
            V("I2", f"{r['n']} label_corrections for one review", review_id=r["review_id"])
        for r in await _fetch(conn,
                "SELECT c.correction_id, c.bucket, t.bucket tb, lv.task_id lt FROM label_corrections c "
                "LEFT JOIN tasks t ON t.task_id = c.task_id "
                "LEFT JOIN label_versions lv ON lv.label_id = c.label_id "
                "WHERE t.bucket IS DISTINCT FROM c.bucket OR lv.task_id IS DISTINCT FROM c.task_id "
                "LIMIT 1000"):
            V("I6", f"label correction in bucket {r['bucket']} but its task is in bucket {r['tb']} "
              f"(label's task {r['lt']})", correction_id=r["correction_id"])

        # ------------------------------------------------------------------ I3 (DB side)
        for r in await _fetch(conn, 
                "SELECT lv.label_id, lv.task_id, lv.worker_id, lv.lease_version, l.worker_id lw "
                "FROM label_versions lv LEFT JOIN leases l ON l.task_id = lv.task_id "
                " AND l.lease_version = lv.lease_version "
                "WHERE l.task_id IS NULL OR l.worker_id <> lv.worker_id LIMIT 1000"):
            V("I3", f"accepted label's lease_version {r['lease_version']} has no leases row for "
              f"its worker (lease worker={r['lw']})", label_id=r["label_id"], task_id=r["task_id"])
        for r in await _fetch(conn, 
                "SELECT task_id, lease_version, granted_at, pv, pg FROM (SELECT task_id, lease_version, "
                " granted_at, lag(lease_version) OVER w pv, lag(granted_at) OVER w pg FROM leases "
                " WINDOW w AS (PARTITION BY task_id ORDER BY lease_version)) x "
                "WHERE pg > granted_at LIMIT 1000"):
            V("I3", f"lease_version not increasing with grant time ({r['pv']} granted after "
              f"{r['lease_version']})", task_id=r["task_id"])
        for r in await _fetch(conn, 
                "SELECT t.task_id, t.lease_version, l.mx FROM tasks t LEFT JOIN (SELECT task_id, "
                " max(lease_version) mx FROM leases GROUP BY 1) l ON l.task_id = t.task_id "
                "WHERE coalesce(l.mx, 0) <> t.lease_version LIMIT 1000"):
            V("I3", f"tasks.lease_version={r['lease_version']} but last leases row is {r['mx']}",
              task_id=r["task_id"])
        # decisions.md #74: a skipped task never comes back to the skipper: they stay in the task's
        # excluded_workers and never hold a lease newer than the skipped one. Three image_broken skips
        # of one asset (distinct workers) flag it.
        for r in await _fetch(conn,
                "SELECT k.task_id, k.worker_id, k.lease_version, "
                " NOT (k.worker_id = ANY(t.excluded_workers)) AS unexcluded, "
                " (SELECT max(l.lease_version) FROM leases l WHERE l.task_id = k.task_id "
                "    AND l.worker_id = k.worker_id) AS last_lease "
                "FROM task_skips k JOIN tasks t ON t.task_id = k.task_id LIMIT 100000"):
            if r["unexcluded"]:
                V("I3", "a worker who skipped the task is not in its excluded_workers",
                  task_id=r["task_id"], worker_id=r["worker_id"])
            if r["last_lease"] is not None and r["last_lease"] > r["lease_version"]:
                V("I3", f"a worker who skipped the task (lease {r['lease_version']}) leased it again "
                  f"(lease {r['last_lease']})", task_id=r["task_id"], worker_id=r["worker_id"])
        for r in await _fetch(conn,
                "SELECT k.asset_id, count(DISTINCT k.worker_id) n FROM task_skips k JOIN assets a "
                " ON a.asset_id = k.asset_id WHERE k.reason = 'image_broken' AND NOT a.broken_flagged "
                "GROUP BY k.asset_id HAVING count(DISTINCT k.worker_id) >= 3 LIMIT 1000"):
            V("I3", f"{r['n']} image_broken skips but the asset is not broken_flagged", asset_id=r["asset_id"])
        # extra: §4 LEASE_EXPIRED — a label must not be created after its lease expired, EXCEPT a late
        # submit (decisions.md #72): at most 30 minutes after, by the same worker, which re-leased the
        # task in the same transaction (a leases row version + 1, granted with the label)
        for r in await _fetch(conn, 
                "SELECT lv.label_id, lv.task_id, lv.created_at, l.expires_at FROM label_versions lv "
                "JOIN leases l ON l.task_id=lv.task_id AND l.lease_version=lv.lease_version "
                "WHERE lv.created_at > l.expires_at AND NOT ("
                " lv.created_at - l.expires_at <= interval '30 minutes' AND EXISTS ("
                "  SELECT 1 FROM leases n WHERE n.task_id = lv.task_id AND n.lease_version = lv.lease_version + 1 "
                "   AND n.worker_id = lv.worker_id AND n.granted_at = lv.created_at)) LIMIT 1000"):
            X("X-expired-submit", f"label created {r['created_at']} after its lease expired "
              f"{r['expires_at']}", label_id=r["label_id"], task_id=r["task_id"])

        # ------------------------------------------------------------------ I4
        for r in await _fetch(conn, "SELECT review_id FROM reviews WHERE reviewer_id = labeler_id LIMIT 1000"):
            V("I4", "reviewer reviewed own work", review_id=r["review_id"])
        for r in await _fetch(conn, "SELECT pair_id FROM consensus_pairs WHERE first_worker_id = "
                                  "second_worker_id LIMIT 1000"):
            V("I4", "consensus pair of one worker", pair_id=r["pair_id"])
        for r in await _fetch(conn, 
                "SELECT c.task_id, c.kind, lv.worker_id FROM tasks c JOIN label_versions lv ON "
                "lv.task_id = c.parent_task_id WHERE c.kind IN ('review','recheck','double_label') "
                "AND NOT (lv.worker_id = ANY(c.excluded_workers)) LIMIT 1000"):
            V("I4", f"{r['kind']} task does not exclude the parent labeler {r['worker_id']}",
              task_id=r["task_id"])
        for r in await _fetch(conn, 
                "SELECT c.task_id, lv.worker_id FROM tasks c JOIN label_versions lv ON lv.task_id = "
                "c.task_id WHERE lv.worker_id = ANY(c.excluded_workers) LIMIT 1000"):
            V("I4", "label submitted by an excluded worker", task_id=r["task_id"],
              worker_id=r["worker_id"])
        for r in await _fetch(conn, 
                "SELECT r.review_id FROM reviews r JOIN tasks c ON c.task_id = r.review_task_id "
                "WHERE r.reviewer_id = ANY(c.excluded_workers) LIMIT 1000"):
            V("I4", "review decided by an excluded worker", review_id=r["review_id"])
        for r in await _fetch(conn, 
                "SELECT r.review_id FROM reviews r JOIN label_versions lv ON lv.label_id = r.label_id "
                "WHERE lv.worker_id <> r.labeler_id OR lv.task_id <> r.reviewed_task_id LIMIT 1000"):
            X("X-review-labeler", "reviews.labeler_id/reviewed_task_id disagree with the label",
              review_id=r["review_id"])

        # Admin never resolves own or own-reviewed work (decisions.md #60): resolved_by is neither the
        # labeler of the disputed task, nor the reviewer of the review behind it, nor a pair worker.
        for r in await _fetch(conn,
                "SELECT d.dispute_id, d.resolved_by FROM disputes d "
                "LEFT JOIN label_versions lv ON lv.task_id = d.task_id "
                "LEFT JOIN reviews rv ON rv.review_id = d.ref_id "
                " AND d.kind IN ('review_rejected','recheck_failed') "
                "LEFT JOIN consensus_pairs cp ON cp.pair_id = d.ref_id "
                " AND d.kind = 'consensus_disagreement' "
                "WHERE d.state = 'resolved' AND d.resolved_by IS NOT NULL AND (d.resolved_by = lv.worker_id "
                " OR d.resolved_by = rv.reviewer_id OR d.resolved_by IN (cp.first_worker_id, cp.second_worker_id)) "
                "LIMIT 1000"):
            V("I4", f"dispute resolved by {r['resolved_by']}, who labeled or reviewed the disputed work",
              dispute_id=r["dispute_id"])

        # ------------------------------------------------------------------ I5
        for r in await _fetch(conn, 
                "SELECT t.task_id, t.state, t.lease_expires_at < now() AS expired FROM tasks t "
                "WHERE t.state IN ('submitted','leased') AND EXISTS (SELECT 1 FROM owned_buckets ob "
                "WHERE ob.bucket=t.bucket AND ob.state='active') LIMIT 5000"):
            if r["state"] == "leased" and not r["expired"]:
                notes.append(f"[{sid}] task {r['task_id']} holds a live lease (not quiescent)")
                continue
            V("I5", f"task rests in '{r['state']}'" + (" with an expired, unswept lease"
                                                       if r["state"] == "leased" else ""),
              task_id=r["task_id"])
        for parent_state, child_kind in (("in_review", "review"), ("recheck_pending", "recheck"),
                                         ("in_consensus", "double_label")):
            for r in await _fetch(conn, 
                    "SELECT * FROM (SELECT p.task_id, (SELECT count(*) FROM tasks c WHERE "
                    " c.parent_task_id = p.task_id AND c.kind = $2 AND c.state = ANY($3::text[])) n "
                    " FROM tasks p WHERE p.state = $1 AND " + _ACTIVE.format("p") + ") x "
                    "WHERE n <> 1 LIMIT 1000", parent_state, child_kind, list(NON_TERMINAL)):
                if r["n"] != 1:
                    V("I5", f"{parent_state} task has {r['n']} non-terminal {child_kind} children "
                      "(want exactly 1)", task_id=r["task_id"])
        for r in await _fetch(conn, 
                "SELECT * FROM (SELECT t.task_id, (SELECT count(*) FROM disputes d WHERE "
                "d.task_id = t.task_id AND d.state='open') n FROM tasks t WHERE t.state='disputed' "
                "AND " + _ACTIVE.format("t") + ") x WHERE n <> 1 LIMIT 1000"):
            if r["n"] != 1:
                V("I5", f"disputed task has {r['n']} open disputes (want exactly 1)",
                  task_id=r["task_id"])
        for r in await _fetch(conn, 
                "SELECT d.dispute_id, t.state FROM disputes d JOIN tasks t ON t.task_id=d.task_id "
                "WHERE d.state='open' AND t.state <> 'disputed' LIMIT 1000"):
            X("X-open-dispute", f"open dispute on a task in state {r['state']}",
              dispute_id=r["dispute_id"])

        # ------------------------------------------------------------------ I7
        unpub = await conn.fetchval("SELECT count(*) FROM outbox WHERE published_at IS NULL")
        if unpub:
            V("I7", f"{unpub} outbox row(s) unpublished", shard=sid)
        if metrics_ids is not None:
            await _temp_uuid_table(conn, "_chk_seen", ["event_id:uuid"],
                                   [(UUID(x),) for x in metrics_ids if _uuid(x)])
            missing = await _fetch(conn, 
                "SELECT o.event_id, o.event_type FROM outbox o WHERE NOT EXISTS (SELECT 1 FROM "
                "_chk_seen s WHERE s.event_id = o.event_id) LIMIT 1000")
            nmiss = await conn.fetchval("SELECT count(*) FROM outbox o WHERE NOT EXISTS (SELECT 1 "
                                        "FROM _chk_seen s WHERE s.event_id = o.event_id)")
            if nmiss:
                V("I7", f"{nmiss} outbox event(s) never reached the topic (metrics consumer)",
                  shard=sid, sample=[str(r["event_id"]) for r in missing[:20]])
        if audit_ids is not None:
            await _temp_uuid_table(conn, "_chk_audit", ["event_id:uuid"],
                                   [(UUID(x),) for x in audit_ids if _uuid(x)])
            nmiss = await conn.fetchval("SELECT count(*) FROM outbox o WHERE NOT EXISTS (SELECT 1 "
                                        "FROM _chk_audit s WHERE s.event_id = o.event_id)")
            if nmiss:
                X("X-audit", f"{nmiss} outbox event(s) missing from the audit log", shard=sid)

        # ------------------------------------------------------------------ I9 (aggregates)
        out["dl"] = [(r["project_id"], r["n"], r["k"]) for r in await _fetch(conn, 
            "WITH dl AS (SELECT DISTINCT parent_task_id FROM tasks WHERE kind='double_label') "
            "SELECT t.project_id, count(*) n, count(dl.parent_task_id) k "
            "FROM tasks t JOIN label_versions lv ON lv.task_id = t.task_id "
            "JOIN owned_buckets ob ON ob.bucket = t.bucket AND ob.state = 'active' "
            "LEFT JOIN dl ON dl.parent_task_id = t.task_id WHERE t.kind='label' GROUP BY 1")]

        # ------------------------------------------------------------------ I10
        for r in await _fetch(conn, 
                "SELECT p.pair_id, x.task_id FROM consensus_pairs p CROSS JOIN LATERAL "
                "(VALUES (p.first_task_id), (p.second_task_id)) x(task_id) WHERE NOT p.agreed "
                "AND NOT EXISTS (SELECT 1 FROM disputes d WHERE d.task_id = x.task_id "
                " AND d.kind='consensus_disagreement' AND d.ref_id = p.pair_id) LIMIT 1000"):
            V("I10", "consensus disagreement without a dispute for this task", pair_id=r["pair_id"],
              task_id=r["task_id"])
        for r in await _fetch(conn, 
                "SELECT r.review_id FROM reviews r WHERE (r.decision='reject' OR r.outcome='reject') "
                "AND NOT EXISTS (SELECT 1 FROM disputes d WHERE d.ref_id = r.review_id) LIMIT 1000"):
            V("I10", "rejected review without a dispute (ref_id = review_id)", review_id=r["review_id"])

        # A pair's two disputes are resolved by ONE card (decisions.md #60). Scoped to disputes that
        # carry a card_ref (a card resolve), so pairs resolved one by one through the detail route
        # stay legal: a card-resolved dispute never has an open sibling, its sibling's card_ref,
        # admin and choice agree, and its card_ref is the one its (bucket, ref_id) implies.
        for r in await _fetch(conn,
                "SELECT d.dispute_id, s.dispute_id AS sibling, s.state, s.card_ref, s.resolved_by, s.choice, "
                " d.card_ref AS dc, d.resolved_by AS dr, d.choice AS dch "
                "FROM disputes d JOIN disputes s ON s.ref_id = d.ref_id AND s.dispute_id <> d.dispute_id "
                " AND s.kind = d.kind WHERE d.kind = 'consensus_disagreement' AND d.card_ref IS NOT NULL "
                "AND (s.state = 'open' OR (s.card_ref IS NOT NULL AND (s.card_ref IS DISTINCT FROM d.card_ref "
                " OR s.resolved_by IS DISTINCT FROM d.resolved_by OR s.choice IS DISTINCT FROM d.choice))) "
                "LIMIT 1000"):
            V("I10", "a pair's disputes were not resolved by one card (sibling open, or another card, "
              "admin or choice)", dispute_id=r["dispute_id"], sibling=r["sibling"])
        for r in await _fetch(conn,
                "SELECT d.dispute_id, d.card_ref FROM disputes d WHERE d.card_ref IS NOT NULL AND "
                "d.card_ref <> 'c' || lpad(to_hex(d.bucket), 3, '0') || "
                "replace(COALESCE(d.ref_id, d.dispute_id)::text, '-', '') LIMIT 1000"):
            V("I10", "dispute's card_ref is not the card its (bucket, ref_id) implies",
              dispute_id=r["dispute_id"])

        # ------------------------------------------------------------------ I11
        # Set-based (hash joins, no per-row subplans): one pass over tasks.
        ledger_sql = """
        WITH l AS (SELECT task_id, bool_or(entry_type='approved') a, bool_or(entry_type='reversal') r,
                          count(*) n FROM work_ledger GROUP BY task_id),
             rc AS (SELECT DISTINCT parent_task_id FROM tasks WHERE kind = 'recheck'),
             ac AS (SELECT DISTINCT task_id FROM disputes WHERE resolution = 'accept_correction'),
             ob AS (SELECT bucket FROM owned_buckets WHERE state = 'active'),
             t AS (SELECT t.task_id, t.kind, t.state,
                          (t.state IN ('approved','recheck_pending') OR rc.parent_task_id IS NOT NULL) AS ever,
                          ac.task_id IS NOT NULL AS ac
                     FROM tasks t JOIN ob ON ob.bucket = t.bucket
                     LEFT JOIN rc ON rc.parent_task_id = t.task_id
                     LEFT JOIN ac ON ac.task_id = t.task_id
                    WHERE t.kind IN ('label','double_label')
                   UNION ALL
                   SELECT t.task_id, t.kind, t.state, false, false FROM tasks t
                     JOIN (SELECT DISTINCT task_id FROM work_ledger) w ON w.task_id = t.task_id
                    WHERE t.kind NOT IN ('label','double_label'))
        SELECT t.task_id, t.kind, t.state, t.ever, t.ac, coalesce(l.a,false) a,
               coalesce(l.r,false) r, coalesce(l.n,0) n
          FROM t LEFT JOIN l ON l.task_id = t.task_id
         WHERE (t.kind IN ('label','double_label') AND NOT t.ac AND (
                 (t.ever AND NOT coalesce(l.a,false)) OR (coalesce(l.a,false) AND NOT t.ever)
              OR (t.state='rejected' AND coalesce(l.a,false) AND NOT coalesce(l.r,false))
              OR (coalesce(l.r,false) AND NOT coalesce(l.a,false))))
            -- decisions.md #53: approved via accept_correction = unpaid; paid earlier => reversed
            OR (t.kind IN ('label','double_label') AND t.ac AND (
                 (coalesce(l.a,false) AND NOT coalesce(l.r,false))
              OR (coalesce(l.r,false) AND NOT coalesce(l.a,false))))
            OR (t.kind NOT IN ('label','double_label') AND coalesce(l.n,0) > 0)
         LIMIT 1000"""
        for r in await _fetch(conn, ledger_sql):
            if r["kind"] not in ("label", "double_label"):
                why = f"{r['kind']} task has {r['n']} ledger row(s) (gold/review work is never ledgered)"
            elif r["ac"] and r["a"] and not r["r"]:
                why = "approved via accept_correction but the labeler is still paid (no reversal)"
            elif r["ever"] and not r["a"]:
                why = f"task was approved (state {r['state']}) but has no 'approved' ledger row"
            elif r["a"] and not r["ever"]:
                why = f"'approved' ledger row but task ({r['state']}) was never approved"
            elif r["state"] == "rejected":
                why = "rejected after being paid but no reversal"
            else:
                why = "reversal without an approved row"
            V("I11", why, task_id=r["task_id"])
        for r in await _fetch(conn, 
                "SELECT w.entry_id, w.task_id FROM work_ledger w JOIN label_versions lv ON "
                "lv.task_id = w.task_id WHERE lv.worker_id <> w.worker_id LIMIT 1000"):
            X("X-ledger-worker", "ledger row credits someone other than the labeler",
              entry_id=r["entry_id"], task_id=r["task_id"])

        # ------------------------------------------------------------------ I12
        counts = {}
        for table in BUCKETED:
            counts[table] = await conn.fetchval(f"SELECT count(*) FROM {table}")
        out["counts"] = counts
        for table in APPEND_ONLY:
            trg = await conn.fetchval(
                "SELECT count(*) FROM pg_trigger g JOIN pg_class c ON c.oid = g.tgrelid JOIN pg_proc p "
                "ON p.oid = g.tgfoid WHERE c.relname = $1 AND p.proname = 'corpus_append_only' "
                "AND g.tgenabled <> 'D'", table)
            if not trg:
                V("I12", f"append-only trigger missing/disabled on {table}", table=table)
            if probe and counts[table]:
                for op in ("UPDATE", "DELETE"):
                    sql = (f"UPDATE {table} SET bucket = bucket WHERE ctid = (SELECT ctid FROM {table} LIMIT 1)"
                           if op == "UPDATE" else
                           f"DELETE FROM {table} WHERE ctid = (SELECT ctid FROM {table} LIMIT 1)")
                    tr = conn.transaction()
                    await tr.start()
                    try:
                        await conn.execute("SET LOCAL lock_timeout = '2s'")
                        await conn.execute(sql)
                        V("I12", f"{op} on append-only {table} succeeded outside maintenance mode",
                          table=table)
                    except asyncpg.PostgresError as e:
                        if e.sqlstate == "55P03":
                            notes.append(f"[{sid}] I12 probe on {table} skipped (row locked)")
                        elif e.sqlstate != "P0001":
                            V("I12", f"{op} on {table} failed with {e.sqlstate} not P0001: {e}",
                              table=table)
                    finally:
                        await tr.rollback()
        if prev_counts and sid in prev_counts:
            cleaned_src = any(m["source_shard"] == sid for m in world.cleaned_migrations)
            for table, n in counts.items():
                before = prev_counts[sid].get(table)
                if before is not None and n < before and not cleaned_src:
                    V("I12", f"{table} row count decreased {before} -> {n}", table=table, shard=sid)

        # ------------------------------------------------------------------ acks (I1, I2, I3)
        if acks:
            await _check_acks_on_shard(conn, sid, acks, world, V)
    finally:
        await conn.close()
    async with lock:
        for kind, inv, detail, ids in vs:
            (rep.add if kind == "v" else rep.add_extra)(inv, detail, **ids)
        rep.notes.extend(notes[:50])
        if len(notes) > 50:
            rep.notes.append(f"[{sid}] … {len(notes) - 50} more notes")
        if any("not quiescent" in n for n in notes):
            rep.quiescent = False
    return out


async def _check_acks_on_shard(conn: asyncpg.Connection, sid: str, acks: list[Ack], world: World,
                               V) -> None:
    owner = {b: s for b, (s, _) in world.bucket_map.items()}
    live = {m["bucket"] for m in world.live_migrations}
    # replays included: a client that timed out and retried may only have logged the replay 2xx
    labels = [(a.label_id, a.task_id, a.bucket, owner.get(a.bucket) == sid, a.line, a.lease_token)
              for a in acks if a.op == "submit" and a.label_id and a.task_id is not None]
    reviews = [(a.review_id, a.task_id, a.bucket, owner.get(a.bucket) == sid, a.line)
               for a in acks if a.op == "review" and a.review_id and a.task_id is not None]
    resolves = [(a.dispute_id, a.dispute_bucket, owner.get(a.dispute_bucket) == sid, a.line)
                for a in acks if a.op == "resolve" and a.dispute_id and a.dispute_bucket is not None]
    claims = [(a.task_id, a.lease_token, a.worker, a.bucket, a.line) for a in acks
              if a.op == "claim" and a.task_id is not None and a.lease_token is not None
              and owner.get(a.bucket) == sid]
    await _temp_uuid_table(conn, "_ack_lbl", ["label_id:uuid", "task_id:uuid", "bucket:int",
                                              "mine:bool", "line:int", "tok:bigint"], labels)
    await _temp_uuid_table(conn, "_ack_rev", ["review_id:uuid", "task_id:uuid", "bucket:int",
                                              "mine:bool", "line:int"], reviews)
    await _temp_uuid_table(conn, "_ack_res", ["dispute_id:uuid", "bucket:int", "mine:bool",
                                              "line:int"], resolves)
    await _temp_uuid_table(conn, "_ack_clm", ["task_id:uuid", "tok:bigint", "worker:uuid",
                                              "bucket:int", "line:int"], claims)
    # I1: exists on the owner (and the right task) ...
    for r in await _fetch(conn, 
            "SELECT a.* FROM _ack_lbl a LEFT JOIN label_versions lv ON lv.label_id = a.label_id "
            "WHERE a.mine AND (lv.label_id IS NULL OR lv.task_id <> a.task_id) LIMIT 1000"):
        V("I1", "acknowledged submit's label_id missing on the owning shard",
          label_id=r["label_id"], task_id=r["task_id"], ack_line=r["line"])
    for r in await _fetch(conn, 
            "SELECT a.* FROM _ack_rev a LEFT JOIN reviews rv ON rv.review_id = a.review_id "
            "WHERE a.mine AND (rv.review_id IS NULL OR rv.review_task_id <> a.task_id) LIMIT 1000"):
        V("I1", "acknowledged review_id missing on the owning shard", review_id=r["review_id"],
          ack_line=r["line"])
    for r in await _fetch(conn, 
            "SELECT a.* FROM _ack_res a LEFT JOIN disputes d ON d.dispute_id = a.dispute_id "
            "WHERE a.mine AND (d.dispute_id IS NULL OR d.state <> 'resolved') LIMIT 1000"):
        V("I1", "acknowledged resolve: dispute missing or not resolved on the owning shard",
          dispute_id=r["dispute_id"], ack_line=r["line"])
    # ... and on exactly that shard
    for tbl, col, ack in (("label_versions", "label_id", "_ack_lbl"), ("reviews", "review_id", "_ack_rev"),
                          ("disputes", "dispute_id", "_ack_res")):
        for r in await _fetch(conn, 
                f"SELECT a.{col} AS id, a.bucket FROM {ack} a JOIN {tbl} x ON x.{col} = a.{col} "
                f"WHERE NOT a.mine LIMIT 1000"):
            if r["bucket"] in live:
                continue
            V("I1", f"acknowledged {col} also present on non-owner shard {sid}", **{col: r["id"]},
              shard=sid)
    # I3: claim acks — the granted (task, token) must be a leases row of that worker
    for r in await _fetch(conn, 
            "SELECT a.* FROM _ack_clm a LEFT JOIN leases l ON l.task_id = a.task_id "
            "AND l.lease_version = a.tok WHERE l.task_id IS NULL OR l.worker_id <> a.worker LIMIT 1000"):
        V("I3", f"granted lease (token {r['tok']}) has no matching leases row for its worker",
          task_id=r["task_id"], worker_id=r["worker"], ack_line=r["line"])
    # I3: no 2xx submit for a (task, token) other than the accepted one
    for r in await _fetch(conn, 
            "SELECT a.label_id, a.task_id, a.line, lv.label_id acc FROM _ack_lbl a JOIN label_versions lv "
            "ON lv.task_id = a.task_id WHERE a.mine AND lv.label_id <> a.label_id LIMIT 1000"):
        V("I3", "a 2xx submit was acknowledged for a label that is not the accepted one",
          task_id=r["task_id"], acked_label_id=r["label_id"], accepted_label_id=r["acc"],
          ack_line=r["line"])
    for r in await _fetch(conn, 
            "SELECT a.task_id, a.tok, a.line, lv.lease_version FROM _ack_lbl a JOIN label_versions lv "
            "ON lv.label_id = a.label_id WHERE a.mine AND a.tok IS NOT NULL "
            "AND a.tok <> lv.lease_version LIMIT 1000"):
        V("I3", f"2xx submit acknowledged for token {r['tok']} but the accepted label holds "
          f"token {r['lease_version']}", task_id=r["task_id"], ack_line=r["line"])


def _check_acks_offline(acks: list[Ack], rep: Report) -> None:
    """I2 replay consistency + I3 single winner, purely from the ack log."""
    first: dict[tuple, Ack] = {}
    for a in acks:
        if a.op not in ("submit", "review", "resolve", "release") or not a.key or a.worker is None:
            continue
        # idempotency keys are scoped per (worker, bucket, key) — decisions.md #16
        k = (a.worker, a.dispute_bucket if a.op == "resolve" else a.bucket, a.key)
        f = first.get(k)
        if f is None:
            first[k] = a
            continue
        same = (a.body_hash == f.body_hash if a.body_hash and f.body_hash else True) and \
            (a.label_id == f.label_id and a.review_id == f.review_id and a.dispute_id == f.dispute_id)
        if not same:
            rep.add("I2", "idempotency replay returned a different body than the first ack",
                    worker=a.worker, key=a.key, first_line=f.line, line=a.line)
    by_task_tok: dict[tuple, set] = defaultdict(set)
    sub_tok: dict[UUID, set] = defaultdict(set)
    for a in acks:
        if a.op == "claim" and a.task_id is not None and a.lease_token is not None:
            by_task_tok[(a.task_id, a.lease_token)].add(a.worker)
        if a.op == "submit" and a.task_id is not None and a.label_id is not None:
            sub_tok[a.task_id].add(a.label_id)
    for (tid, tok), ws in by_task_tok.items():
        if len(ws) > 1:
            rep.add("I3", f"lease token {tok} granted to {len(ws)} workers", task_id=tid,
                    workers=sorted(str(w) for w in ws))
    for tid, ls in sub_tok.items():
        if len(ls) > 1:
            rep.add("I3", f"{len(ls)} different labels acknowledged for one task", task_id=tid,
                    label_ids=sorted(str(x) for x in ls))


# =========================================================================== cut-off (I8 part 2)


async def _check_cutoff(world: World, rep: Report, lock: asyncio.Lock) -> None:
    if not world.cut_off:
        return
    wids = list(world.cut_off)

    async def one(sid: str, dsn: str):
        conn = await _connect(dsn)
        try:
            unchecked = await _fetch(conn, 
                "SELECT lv.label_id, lv.task_id, lv.worker_id, t.state FROM label_versions lv "
                "JOIN tasks t ON t.task_id = lv.task_id WHERE lv.worker_id = ANY($1::uuid[]) "
                "AND t.kind <> 'gold' AND t.state NOT IN ('in_review','in_consensus','disputed',"
                "'rejected','recheck_pending') AND NOT EXISTS (SELECT 1 FROM reviews r WHERE "
                "r.reviewed_task_id = t.task_id AND r.is_recheck) AND EXISTS (SELECT 1 FROM "
                "owned_buckets ob WHERE ob.bucket = t.bucket AND ob.state='active') "
                # decisions.md #53: approved via accept_correction needs no recheck
                "AND NOT EXISTS (SELECT 1 FROM disputes d WHERE d.task_id = t.task_id "
                "AND d.resolution = 'accept_correction') LIMIT 1000", wids)
            late = await _fetch(conn, 
                "SELECT lv.label_id, lv.worker_id, lv.created_at FROM label_versions lv JOIN "
                "unnest($1::uuid[], $2::timestamptz[]) c(w, t) ON c.w = lv.worker_id "
                "WHERE c.t IS NOT NULL AND lv.created_at > c.t + make_interval(secs => $3) LIMIT 1000",
                wids, [world.cut_off[w] for w in wids], 2.0 * STATUS_CACHE_TTL_S)
            pending = await conn.fetchval(
                "SELECT count(*) FROM label_versions lv JOIN tasks t ON t.task_id=lv.task_id "
                "WHERE lv.worker_id = ANY($1::uuid[]) AND t.state='recheck_pending'", wids)
            return sid, unchecked, late, pending
        finally:
            await conn.close()

    res = await asyncio.gather(*(one(s, d) for s, d in world.shards.items()))
    async with lock:
        for sid, unchecked, late, pending in res:
            for r in unchecked:
                if r["worker_id"] in world.cut_off_active:
                    # not quiescent: the cut-off saga's final verification pass (behavior.md §7)
                    # still has to run and will queue this label
                    rep.notes.append(f"[{sid}] cut_off worker {r['worker_id']}: approved label "
                                     f"{r['label_id']} not yet rechecked (cutoff saga still active)")
                    continue
                rep.add("I8", f"[{sid}] cut_off worker's label (task {r['state']}) never rechecked",
                        worker_id=r["worker_id"], label_id=r["label_id"], task_id=r["task_id"])
            for r in late:
                rep.add("I8", f"[{sid}] label created {r['created_at']} > cut_off time + 2xTTL",
                        worker_id=r["worker_id"], label_id=r["label_id"])
            if pending:
                rep.notes.append(f"[{sid}] {pending} cut_off label(s) queued for recheck "
                                 "(recheck_pending) — reviews outstanding")


# =========================================================================== I6 / I9 aggregation


def _check_ownership(world: World, per_shard: dict[str, dict], rep: Report) -> None:
    live = {m["bucket"] for m in world.live_migrations}
    if live:
        rep.quiescent = False
        rep.notes.append(f"{len(live)} bucket migration(s) in flight (not quiescent): "
                         f"{sorted(live)[:20]}")
    active_on: dict[int, list[tuple[str, int]]] = defaultdict(list)
    for sid, d in per_shard.items():
        for b, (state, epoch) in d.get("owned", {}).items():
            if state == "active":
                active_on[b].append((sid, epoch))
            elif b not in live:
                rep.add("I6", f"bucket {b} is '{state}' on {sid} with no migration in flight",
                        bucket=b, shard=sid)
    if len(world.bucket_map) != 4096:
        rep.add("I6", f"bucket_shard_map has {len(world.bucket_map)} rows (want 4096)")
    for b in range(4096):
        owners = active_on.get(b, [])
        mshard, mepoch = world.bucket_map.get(b, (None, None))
        if len(owners) != 1:
            if b in live and len(owners) == 0:
                continue
            rep.add("I6", f"bucket {b} active on {len(owners)} shards {[o[0] for o in owners]}",
                    bucket=b)
            continue
        sid, epoch = owners[0]
        if sid != mshard:
            if b in live:
                continue
            rep.add("I6", f"bucket {b} active on {sid} but map says {mshard}", bucket=b)
        elif epoch != mepoch:
            rep.add("I6", f"bucket {b} owned_buckets.epoch {epoch} != map epoch {mepoch}", bucket=b)


def _check_double_label_rate(world: World, per_shard: dict[str, dict], rep: Report) -> None:
    tot: dict[UUID, list[int]] = defaultdict(lambda: [0, 0])
    for d in per_shard.values():
        for pid, n, k in d.get("dl", []):
            tot[pid][0] += n
            tot[pid][1] += k
    stats = {}
    for pid, (n, k) in tot.items():
        proj = world.projects.get(pid)
        if proj is None or n == 0:
            continue
        p = float(proj["double_label_rate"])
        mu, sd = n * p, math.sqrt(n * p * (1 - p))
        stats[str(pid)] = {"n": n, "k": k, "p": p}
        if 0 < p < 1 and n * min(p, 1 - p) < 5:
            rep.notes.append(f"I9: project {pid} n={n} too small for the 3σ test (k={k}, p={p})")
            continue
        if abs(k - mu) > 3 * sd + 0.5:   # +0.5 continuity correction
            rep.add("I9", f"double-label fraction {k}/{n}={k / n:.4f} outside 3σ of rate {p} "
                    f"(expected {mu:.1f} ± {3 * sd:.1f})", project_id=pid)
    rep.stats["double_label"] = stats


# =========================================================================== entry point


def read_audit_s3(bucket: str, endpoint: str | None = None) -> tuple[set[str], int]:
    """Audit lines straight from the AuditSink's S3 bucket (LocalStack) — distinct by event_id."""
    from corpus.common.config import Settings
    from corpus.events.audit import make_s3, read_audit_lines
    cfg = Settings(aws_endpoint=endpoint) if endpoint else Settings()
    lines = read_audit_lines(make_s3(cfg), bucket)
    return {str(d["event_id"]) for d in lines if isinstance(d, dict) and d.get("event_id")}, len(lines)


async def check(identity_dsn: str, run_dir: str | os.PathLike | None = None, *,
                prev_counts: dict | None = None, probe: bool = True,
                metrics_path: str | os.PathLike | None = None,
                audit_bucket: str | None = None, aws_endpoint: str | None = None) -> Report:
    t0 = time.monotonic()
    rep = Report()
    rd = Path(run_dir) if run_dir else None
    acks: list[Ack] = []
    metrics_ids = audit_ids = None
    if rd is not None and rd.exists():
        acks = read_acks(rd)
        metrics_ids, mmeta = read_metrics_ids(rd)
        audit_ids, audit_lines = read_audit_ids(rd)
        rep.stats["acks"] = len(acks)
        if metrics_ids is not None:
            rep.stats["metrics_ids"] = len(metrics_ids)
            rep.stats["metrics"] = mmeta
        if audit_ids is not None:
            rep.stats["audit_lines"] = audit_lines
            rep.stats["audit_distinct"] = len(audit_ids)
        if prev_counts is None and (rd / "counts.json").exists():
            prev_counts = json.loads((rd / "counts.json").read_text()).get("counts")
    else:
        rep.notes.append("no run dir: acks (I1, ack parts of I2/I3) skipped")
    if metrics_path is not None:
        mp = Path(metrics_path)
        d = json.loads(mp.read_text())
        metrics_ids = (metrics_ids or set()) | {str(x) for x in d.get("event_ids", [])}
        j = Path(str(mp) + ".journal")
        if j.exists():
            metrics_ids |= {l.split("\t", 1)[0].strip() for l in j.read_text().splitlines() if l.strip()}
        rep.stats["metrics_ids"] = len(metrics_ids)
    if audit_bucket:
        a_ids, a_lines = await asyncio.to_thread(read_audit_s3, audit_bucket, aws_endpoint)
        audit_ids = (audit_ids or set()) | a_ids
        rep.stats["audit_lines"] = rep.stats.get("audit_lines", 0) + a_lines
        rep.stats["audit_distinct"] = len(audit_ids)
    if metrics_ids is None:
        rep.notes.append("no metrics consumer JSON: I7 topic-coverage part skipped")
    rep.notes.append("I2 OpenSearch doc-version clause not checked (no OpenSearch input)")

    idc = await _connect(identity_dsn)
    try:
        world = await _load_world(idc)
        await _check_identity(idc, rep, world)
    finally:
        await idc.close()
    if acks:
        _check_acks_offline(acks, rep)
        unknown = [a for a in acks if a.bucket is not None and a.bucket not in world.bucket_map]
        for a in unknown[:100]:
            rep.add("I1", "ack references a bucket with no shard", task_ref=a.task_ref, ack_line=a.line)

    lock = asyncio.Lock()
    results = await asyncio.gather(*(
        _check_shard(sid, dsn, rep, world, acks, metrics_ids, audit_ids, prev_counts, probe, lock)
        for sid, dsn in world.shards.items()))
    per_shard = dict(zip(world.shards, results))
    _check_ownership(world, per_shard, rep)
    _check_double_label_rate(world, per_shard, rep)
    await _check_cutoff(world, rep, lock)
    rep.counts = {sid: d.get("counts", {}) for sid, d in per_shard.items()}
    rep.stats["shards"] = list(world.shards)
    rep.stats["workers"] = world.workers_n
    rep.stats["seconds"] = round(time.monotonic() - t0, 3)
    return rep



# =========================================================================== I13: an export file

_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_HEX32_RE = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{32}(?![0-9a-fA-F])")
_EXPORT_KEYS = {"export_version", "project_id", "task_id", "asset", "schema_id", "schema_version", "source", "label"}
_EXPECTED_EXPORT_SQL = """
SELECT t.task_id, t.project_id,
       lv.payload AS original,
       (SELECT c.payload FROM label_corrections c JOIN reviews r ON r.review_id = c.review_id
         WHERE c.task_id = t.task_id
           AND (r.outcome = 'approve' OR EXISTS (SELECT 1 FROM disputes d WHERE d.ref_id = c.review_id
                                                  AND d.resolution = 'accept_correction'))
         ORDER BY c.created_at DESC, c.correction_id DESC LIMIT 1) AS corrected,
       EXISTS (SELECT 1 FROM export_exclusions x WHERE x.label_id = lv.label_id) AS excluded
  FROM tasks t JOIN label_versions lv ON lv.task_id = t.task_id
 WHERE t.state = 'approved' AND t.kind IN ('label','double_label')
   AND EXISTS (SELECT 1 FROM owned_buckets ob WHERE ob.bucket = t.bucket AND ob.state = 'active')
   AND ($1::uuid IS NULL OR t.project_id = $1)
"""
_PEOPLE_SQL = (
    "SELECT worker_id AS w FROM label_versions UNION SELECT reviewer_id FROM reviews "
    "UNION SELECT labeler_id FROM reviews UNION SELECT resolved_by FROM disputes WHERE resolved_by IS NOT NULL "
    "UNION SELECT first_worker_id FROM consensus_pairs UNION SELECT second_worker_id FROM consensus_pairs "
    "UNION SELECT reviewer_id FROM label_corrections UNION SELECT worker_id FROM work_ledger")


async def check_export(identity_dsn: str, lines: Iterable[str], project_id: UUID | None = None,
                       rep: Report | None = None) -> Report:
    """I13: an export file (docs/contracts/export.md) agrees with the database.

    * every line is valid JSON of export_version 1 with exactly the documented fields;
    * NO worker, reviewer or admin id appears anywhere in a line (checked two ways: the ids of every
      person the databases know, and no uuid other than the line's project, task and asset);
    * the file holds exactly one line per approved work task (state `approved`, kind label or
      double_label) in an active bucket, none for any other task, none twice;
    * the label is the latest APPLIED correction when there is one (a minor fix, or a major fix an admin
      accepted), else the original label; a task whose original is excluded and has no applied
      correction is absent. Computed here in SQL, not with `pick_export`.
    """
    rep = rep or Report()
    idc = await _connect(identity_dsn)
    try:
        shards = {r["shard_id"]: r["dsn"] for r in await idc.fetch(
            "SELECT shard_id, dsn FROM shards WHERE state IN ('active','draining')")}
        people = {r["worker_id"] for r in await idc.fetch("SELECT worker_id FROM workers")}
        people |= {r["requested_by"] for r in await idc.fetch("SELECT requested_by FROM export_jobs")}
    finally:
        await idc.close()
    expected: dict[UUID, tuple[UUID, str, Any]] = {}
    for sid, dsn in shards.items():
        c = await _connect(dsn)
        try:
            people |= {r["w"] for r in await c.fetch(_PEOPLE_SQL) if r["w"] is not None}
            for r in await c.fetch(_EXPECTED_EXPORT_SQL, project_id):
                if r["corrected"] is not None:
                    expected[r["task_id"]] = (r["project_id"], "correction", r["corrected"])
                elif not r["excluded"]:
                    expected[r["task_id"]] = (r["project_id"], "original", r["original"])
        finally:
            await c.close()
    needles = {str(w) for w in people} | {str(w).replace("-", "") for w in people}
    seen: dict[UUID, int] = {}
    n = 0
    for i, raw in enumerate(lines, 1):
        raw = raw.rstrip("\n")
        if not raw:
            continue
        n += 1
        try:
            d = json.loads(raw)
        except ValueError:
            rep.add("I13", "an export line is not JSON", line=i)
            continue
        if not isinstance(d, dict) or set(d) != _EXPORT_KEYS or d.get("export_version") != 1 \
                or not isinstance(d.get("asset"), dict) or set(d["asset"]) != {"asset_id", "sha256", "width", "height"}:
            rep.add("I13", "an export line does not have the export_version 1 fields", line=i)
            continue
        low = raw.lower()
        hit = [x for x in needles if x in low]
        if hit:
            rep.add("I13", "an export line carries a worker, reviewer or admin id", line=i, id=hit[0])
        allowed = {str(d["project_id"]).lower(), str(d["task_id"]).lower(), str(d["asset"]["asset_id"]).lower()}
        stray = {u.lower() for u in _UUID_RE.findall(raw)} - allowed
        stray |= {u.lower() for u in _HEX32_RE.findall(raw) if u.lower() not in {a.replace("-", "") for a in allowed}}
        if stray:
            rep.add("I13", "an export line carries an id that is not project, task or asset", line=i, id=sorted(stray)[0])
        try:
            tid = UUID(str(d["task_id"]))
        except ValueError:
            rep.add("I13", "an export line has no valid task_id", line=i)
            continue
        seen[tid] = seen.get(tid, 0) + 1
        want = expected.get(tid)
        if want is None:
            rep.add("I13", "an export line for a task that is not approved work (or whose label is excluded)",
                    line=i, task=tid)
        else:
            proj, source, payload = want
            if str(proj) != str(d["project_id"]) or d["source"] != source or d["label"] != payload:
                rep.add("I13", f"an export line does not carry the {source} label the rule picks", line=i, task=tid)
    for tid, k in seen.items():
        if k > 1:
            rep.add("I13", "a task is exported more than once", task=tid, times=k)
    for tid in expected:
        if tid not in seen:
            rep.add("I13", "an approved task is missing from the export", task=tid)
    rep.stats["export_lines"] = n
    return rep


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m tests.invariants.check", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--identity", required=True, help="identity DB DSN")
    ap.add_argument("--run", default=None, help="run dir with acks.jsonl / metrics / audit")
    ap.add_argument("--json", default=None, help="write the full report here")
    ap.add_argument("--prev-counts", default=None, help="previous report JSON (I12 row counts)")
    ap.add_argument("--no-probe", action="store_true", help="skip live UPDATE/DELETE trigger probes")
    ap.add_argument("--strict-extra", action="store_true", help="fail on extra contract checks too")
    ap.add_argument("--metrics", default=None, help="metrics consumer JSON (+ .journal) if not in --run")
    ap.add_argument("--audit-bucket", default=None,
                    help="read audit JSONL from this S3 bucket (e.g. cpx-audit) via --aws-endpoint")
    ap.add_argument("--aws-endpoint", default=None, help="S3 endpoint (default Settings/CORPUS_AWS_ENDPOINT)")
    ap.add_argument("--export", default=None, help="an export JSONL file to check against the databases (I13)")
    ap.add_argument("--export-project", default=None, help="project id the export file covers (default: all)")
    a = ap.parse_args(argv)
    prev = None
    if a.prev_counts:
        prev = json.loads(Path(a.prev_counts).read_text()).get("counts")
    rep = asyncio.run(check(a.identity, a.run, prev_counts=prev, probe=not a.no_probe,
                            metrics_path=a.metrics, audit_bucket=a.audit_bucket,
                            aws_endpoint=a.aws_endpoint))
    if a.export:
        pid = UUID(a.export_project) if a.export_project else None
        asyncio.run(check_export(a.identity, Path(a.export).read_text().splitlines(), pid, rep))
    print(rep.summary())
    if a.json:
        Path(a.json).write_text(json.dumps(rep.to_json(), indent=1, default=str))
    return 0 if rep.ok and (not a.strict_extra or not rep.extra) else 1


if __name__ == "__main__":
    sys.exit(main())
