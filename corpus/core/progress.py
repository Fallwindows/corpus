"""Admin progress page (UI stage step 9, decisions.md #81-#82): totals, rates, labels per day and the
classes people disagree on most, grouped by vendor then project.

Every number is read BUCKET BY BUCKET from the shard that owns the bucket and merged in Python; there
is no cross-shard join and no double count of a bucket that is mid-move:

* each shard answers ONE read-only REPEATABLE READ snapshot with its `owned_buckets` states and the
  aggregates grouped by (bucket, project);
* a bucket is taken from the shard the router's map names, and only when that shard holds it readable
  (`active`, or `fenced` on the source before the flip). A bucket the map names whose shard does not
  hold it readable yet (the flip is between its two steps) is read again alone through
  `router.with_bucket` + `bucket_read`, which retries on WrongShard. Stale copies on a source that has
  not cleaned yet are never taken, because the map does not name that shard;
* a shard that cannot be read is a 503 (`Unavailable`), never a partial answer.

The result is cached 30 s per (project, days) and a burst of calls shares one in-flight read.
Definitions (docs/contracts/openapi.yaml `/v1/admin/progress`): work tasks = kind label or
double_label; approval rate = approved / (approved + rejected); agreement rate = agreed pairs /
compared pairs; labels per day = label_versions of work tasks per UTC day.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any
from uuid import UUID

import asyncpg

from corpus.common.config import Settings, settings as default_settings
from corpus.common.db import Pools, bucket_read, is_connection_death
from corpus.common.errors import CorpusError, Unavailable
from corpus.common.projects import project_from_row
from corpus.contracts.interfaces import (TASK_STATES, ClassDisagreement, MatchDetail, ProgressDay,
                                         ProgressReport, ProjectConfig, ProjectProgress,
                                         VendorProgress)

log = logging.getLogger("corpus.progress")

CACHE_TTL_S = 30.0
SHARD_READ_TIMEOUT_S = 20.0
SAMPLE_PAIRS = 200              # disagreeing pairs per project the class numbers come from
N_BUCKETS = 4096
READABLE = ("active", "fenced")
_WORK = "t.kind IN ('label','double_label')"


# --------------------------------------------------------------------------- pure helpers

def rate(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def zero_filled_days(counts: dict[date, int], today: date, days: int) -> list[ProgressDay]:
    """The last `days` UTC days ending today, oldest first, zero for a day with no labels."""
    start = today - timedelta(days=days - 1)
    return [ProgressDay(day=(start + timedelta(days=i)).isoformat(), labels=counts.get(start + timedelta(days=i), 0))
            for i in range(days)]


def disagreed_classes(detail: MatchDetail, a: Any, b: Any) -> list[tuple[str, str | None]]:
    """(class, the other side's class or None) for every disagreement in one pair: each cross-class
    overlap names both classes; a box or segment the other side did not draw counts for its class;
    a tag only one side gave counts for that tag. Uses only what `explain()` returned plus the payloads."""
    out: list[tuple[str, str | None]] = []
    for m in detail.class_mismatches:
        out.append((m.a_cls, m.b_cls))
        out.append((m.b_cls, m.a_cls))
    if detail.tags is not None:
        out += [(t, None) for t in detail.tags.only_a + detail.tags.only_b]
        return out
    key, ckey = {"boxes": ("boxes", "cls"), "segments": ("segments", "label")}.get(detail.kind, (None, None))
    if key:
        for payload, idxs in ((a, detail.unmatched_a), (b, detail.unmatched_b)):
            items = payload.get(key) if isinstance(payload, dict) else None
            for i in idxs:
                if isinstance(items, list) and 0 <= i < len(items) and isinstance(items[i], dict) \
                        and isinstance(items[i].get(ckey), str):
                    out.append((items[i][ckey], None))
    return out


def tally_disagreements(pairs: list[tuple[Any, Any]], project: ProjectConfig, top: int = 5
                        ) -> list[ClassDisagreement]:
    from corpus.core.consensus.comparers import get_comparer
    from corpus.core.review.fix import comparer_params
    cmp_ = get_comparer(project.comparer)
    params = comparer_params(project)
    count: Counter[str] = Counter()
    withs: dict[str, Counter[str]] = defaultdict(Counter)
    for a, b in pairs:
        try:
            det = cmp_.explain(a, b, params)
        except CorpusError:
            continue
        for cls, other in disagreed_classes(det, a, b):
            count[cls] += 1
            if other is not None:
                withs[cls][other] += 1
    ranked = sorted(count.items(), key=lambda kv: (-kv[1], kv[0]))[:top]
    return [ClassDisagreement(class_id=c, count=n, with_classes=dict(withs[c].most_common(5)))
            for c, n in ranked]


# --------------------------------------------------------------------------- shard reads

def _where(base: str, bucket: int | None, project_id: UUID | None, col_bucket: str, col_project: str,
           args: list[Any]) -> str:
    conds = [base] if base else []
    if bucket is not None:
        args.append(bucket)
        conds.append(f"{col_bucket} = ${len(args)}")
    if project_id is not None:
        args.append(project_id)
        conds.append(f"{col_project} = ${len(args)}")
    return ("WHERE " + " AND ".join(conds)) if conds else ""


async def aggregate(conn: asyncpg.Connection, *, bucket: int | None, project_id: UUID | None,
                    since: datetime) -> dict[str, list]:
    """The progress aggregates of one shard (bucket None) or of one bucket, grouped by bucket and
    project. Runs inside a snapshot the caller holds."""
    a1: list[Any] = []
    w = _where(_WORK, bucket, project_id, "t.bucket", "t.project_id", a1)
    tasks = await conn.fetch(
        f"SELECT t.bucket, t.project_id, t.state, count(*) AS n FROM tasks t {w} GROUP BY 1, 2, 3", *a1)
    a2: list[Any] = []
    w = _where("a.gold_answer IS NULL", bucket, project_id, "a.bucket", "a.project_id", a2)
    assets = await conn.fetch(
        f"SELECT a.bucket, a.project_id, count(*) AS n FROM assets a {w} GROUP BY 1, 2", *a2)
    a3: list[Any] = []
    w = _where("", bucket, project_id, "cp.bucket", "a.project_id", a3)
    pairs = await conn.fetch(
        "SELECT cp.bucket, a.project_id, count(*) AS n, count(*) FILTER (WHERE cp.agreed) AS agreed "
        f"FROM consensus_pairs cp JOIN assets a ON a.asset_id = cp.asset_id {w} GROUP BY 1, 2", *a3)
    a4: list[Any] = [since]
    w = _where(f"{_WORK} AND lv.created_at >= $1", bucket, project_id, "lv.bucket", "lv.project_id", a4)
    days = await conn.fetch(
        "SELECT lv.bucket, lv.project_id, (lv.created_at AT TIME ZONE 'UTC')::date AS day, count(*) AS n "
        f"FROM label_versions lv JOIN tasks t ON t.task_id = lv.task_id {w} GROUP BY 1, 2, 3", *a4)
    return {"tasks": list(tasks), "assets": list(assets), "pairs": list(pairs), "days": list(days)}


async def _shard_snapshot(pool: asyncpg.Pool, project_id: UUID | None, since: datetime) -> dict[str, Any]:
    try:
        conn_cm = pool.acquire()
        conn = await conn_cm.__aenter__()
    except (OSError, asyncpg.PostgresError, asyncio.TimeoutError) as e:
        raise Unavailable(str(e)) from e
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            owned = {r["bucket"]: r["state"] for r in await conn.fetch("SELECT bucket, state FROM owned_buckets")}
            return {"owned": owned, **await aggregate(conn, bucket=None, project_id=project_id, since=since)}
    finally:
        await conn_cm.__aexit__(None, None, None)


SAMPLE_SQL = """
SELECT cp.pair_id, cp.bucket, cp.created_at, l1.payload AS pa, l2.payload AS pb
  FROM consensus_pairs cp
  JOIN assets a ON a.asset_id = cp.asset_id
  JOIN label_versions l1 ON l1.label_id = cp.first_label_id
  JOIN label_versions l2 ON l2.label_id = cp.second_label_id
 WHERE NOT cp.agreed AND a.project_id = $1
   AND EXISTS (SELECT 1 FROM owned_buckets ob WHERE ob.bucket = cp.bucket AND ob.state IN ('active','fenced'))
 ORDER BY cp.created_at DESC, cp.pair_id LIMIT $2
"""


class PgProgressService:
    """`ProgressService`."""

    def __init__(self, pools: Pools, router: Any, cfg: Settings | None = None, *,
                 clock=time.monotonic, now=lambda: datetime.now(timezone.utc)):
        self.pools = pools
        self.router = router
        self.cfg = cfg or default_settings()
        self._clock = clock
        self._now = now
        self._cache: dict[tuple, tuple[float, ProgressReport]] = {}
        self._inflight: dict[tuple, asyncio.Task] = {}

    async def progress(self, *, project_id: UUID | None = None, days: int = 14) -> ProgressReport:
        key = (project_id, days)
        hit = self._cache.get(key)
        if hit is not None and self._clock() - hit[0] < CACHE_TTL_S:
            return hit[1].model_copy(update={"cached": True})
        task = self._inflight.get(key)
        if task is None:
            task = self._inflight[key] = asyncio.ensure_future(self._build(project_id, days))
            task.add_done_callback(lambda _t, k=key: self._inflight.pop(k, None))
        # shield: one caller going away must not cancel the read the others share
        report = await asyncio.shield(task)
        self._cache[key] = (self._clock(), report)
        return report

    # ------------------------------------------------------------------ the read
    async def _build(self, project_id: UUID | None, days: int) -> ProgressReport:
        now = self._now()
        today = now.astimezone(timezone.utc).date()
        since = datetime.combine(today - timedelta(days=days - 1), datetime.min.time(), timezone.utc)
        rows = await self.pools.identity.fetch(
            "SELECT * FROM projects" + (" WHERE project_id = $1" if project_id else "") + " ORDER BY created_at, project_id",
            *([project_id] if project_id else []))
        projects = [project_from_row(r) for r in rows]
        try:
            await self.router.refresh()
            expected = {b: await self.router.shard_for_bucket(b) for b in range(N_BUCKETS)}
            sids = sorted(set(expected.values()))
            snaps = await asyncio.gather(*(self._read_shard(s, project_id, since) for s in sids))
            snap = dict(zip(sids, snaps))
            parts, fallback = self._take_buckets(expected, snap)
            for b in fallback:      # a bucket mid-move: read it alone, where it lives right now
                parts.append(await self.router.with_bucket(
                    b, lambda pool, _sid, b=b: self._read_one_bucket(pool, b, project_id, since)))
            samples = await self._samples(projects, snap, expected)
        except Unavailable:
            raise
        except BaseException as e:
            if is_connection_death(e) or isinstance(e, (OSError, asyncpg.PostgresError, asyncio.TimeoutError)):
                raise Unavailable(f"progress could not read a shard: {e}") from e
            raise
        return self._assemble(projects, parts, samples, now, today, days, buckets_read=len(expected))

    async def _read_shard(self, sid: str, project_id: UUID | None, since: datetime) -> dict[str, Any]:
        pool = await self.pools.shard(sid)
        try:
            return await asyncio.wait_for(_shard_snapshot(pool, project_id, since), SHARD_READ_TIMEOUT_S)
        except asyncio.TimeoutError as e:
            raise Unavailable(f"shard {sid} did not answer the progress read in {SHARD_READ_TIMEOUT_S:.0f} s") from e

    @staticmethod
    async def _read_one_bucket(pool: asyncpg.Pool, bucket: int, project_id: UUID | None,
                               since: datetime) -> dict[str, list]:
        async with bucket_read(pool, bucket) as conn:
            return await aggregate(conn, bucket=bucket, project_id=project_id, since=since)

    @staticmethod
    def _take_buckets(expected: dict[int, str], snap: dict[str, dict]) -> tuple[list[dict], list[int]]:
        """Per bucket, the rows of the shard the map names; buckets that shard does not hold readable
        come back as `fallback`."""
        fallback = [b for b, sid in expected.items() if snap[sid]["owned"].get(b) not in READABLE]
        skip = set(fallback)
        parts: list[dict] = []
        for sid, s in snap.items():
            mine = {b for b, ssid in expected.items() if ssid == sid and b not in skip}
            parts.append({k: [r for r in s[k] if r["bucket"] in mine] for k in ("tasks", "assets", "pairs", "days")})
        return parts, fallback

    async def _samples(self, projects: list[ProjectConfig], snap: dict[str, dict],
                       expected: dict[int, str]) -> dict[UUID, list[tuple[Any, Any]]]:
        """Newest disagreeing pairs per project (at most SAMPLE_PAIRS), each from the shard the map names."""
        out: dict[UUID, list[tuple[Any, Any]]] = {}
        wanted = []
        for p in projects:
            n_pairs = sum(r["n"] - r["agreed"] for s in snap.values() for r in s["pairs"] if r["project_id"] == p.project_id)
            if n_pairs:
                wanted.append(p)

        async def one(p: ProjectConfig, sid: str):
            pool = await self.pools.shard(sid)
            return await asyncio.wait_for(pool.fetch(SAMPLE_SQL, p.project_id, SAMPLE_PAIRS), SHARD_READ_TIMEOUT_S)

        for p in wanted:
            res = await asyncio.gather(*(one(p, sid) for sid in snap))
            seen: dict[UUID, Any] = {}
            for sid, rows in zip(snap, res):
                for r in rows:
                    if expected.get(r["bucket"]) == sid:       # not a stale copy on a source shard
                        seen.setdefault(r["pair_id"], r)
            newest = sorted(seen.values(), key=lambda r: (r["created_at"], r["pair_id"]), reverse=True)[:SAMPLE_PAIRS]
            out[p.project_id] = [(_j(r["pa"]), _j(r["pb"])) for r in newest]
        return out

    # ------------------------------------------------------------------ merge
    def _assemble(self, projects: list[ProjectConfig], parts: list[dict], samples: dict, now: datetime,
                  today: date, days: int, buckets_read: int) -> ProgressReport:
        tasks: dict[UUID, Counter] = defaultdict(Counter)
        assets: Counter = Counter()
        pairs: dict[UUID, list[int]] = defaultdict(lambda: [0, 0])
        per_day: dict[UUID, Counter] = defaultdict(Counter)
        for part in parts:
            for r in part["tasks"]:
                tasks[r["project_id"]][r["state"]] += r["n"]
            for r in part["assets"]:
                assets[r["project_id"]] += r["n"]
            for r in part["pairs"]:
                pairs[r["project_id"]][0] += r["n"]
                pairs[r["project_id"]][1] += r["agreed"]
            for r in part["days"]:
                per_day[r["project_id"]][r["day"]] += r["n"]
        by_vendor: dict[str | None, list[ProjectProgress]] = defaultdict(list)
        agreed_of: dict[UUID, int] = {}
        for p in projects:
            t = {s: int(tasks[p.project_id].get(s, 0)) for s in TASK_STATES}
            n_pairs, n_agreed = pairs[p.project_id]
            agreed_of[p.project_id] = n_agreed
            top = tally_disagreements(samples.get(p.project_id, []), p) if samples.get(p.project_id) else []
            by_vendor[p.vendor or None].append(ProjectProgress(
                project_id=p.project_id, name=p.name, vendor=p.vendor or None, status=p.status,
                assets=int(assets[p.project_id]), tasks=t, tasks_total=sum(t.values()),
                approval_rate=rate(t["approved"], t["approved"] + t["rejected"]),
                agreement_rate=rate(n_agreed, n_pairs), pairs_compared=n_pairs,
                labels_per_day=zero_filled_days(dict(per_day[p.project_id]), today, days),
                top_disagreements=top, disagreement_sample=len(samples.get(p.project_id, []))))
        vendors = []
        for v in sorted(by_vendor, key=lambda x: (x is None, (x or "").lower())):
            ps = by_vendor[v]
            t = {s: sum(p.tasks[s] for p in ps) for s in TASK_STATES}
            n_pairs = sum(p.pairs_compared for p in ps)
            n_agreed = sum(agreed_of[p.project_id] for p in ps)
            merged: Counter = Counter()
            for p in ps:
                for d in p.labels_per_day:
                    merged[d.day] += d.labels
            vendors.append(VendorProgress(
                vendor=v, assets=sum(p.assets for p in ps), tasks=t, tasks_total=sum(t.values()),
                approval_rate=rate(t["approved"], t["approved"] + t["rejected"]),
                agreement_rate=rate(n_agreed, n_pairs), pairs_compared=n_pairs,
                labels_per_day=[ProgressDay(day=d.day, labels=merged[d.day]) for d in ps[0].labels_per_day],
                projects=ps))
        return ProgressReport(generated_at=now, window_days=days, cached=False,
                              buckets_read=buckets_read, vendors=vendors)


def _j(v: Any) -> Any:
    return json.loads(v) if isinstance(v, str) else v
