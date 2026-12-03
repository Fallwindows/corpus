"""Which payload an approved task exports (decisions.md #56; used by the step-9 export job).

Rule: only `approved` tasks export. A task exports its latest APPLIED correction when it has one,
otherwise its original label unless that label is excluded (export_exclusions). A correction is
applied when
  * it came from a minor fix (reviews.outcome = 'approve': the labeler passed, the reviewer's
    version is the better one), or
  * an admin resolved the dispute it opened with `accept_correction`.
A correction that an admin overruled ("keep original" = plain approve of a major fix) is NOT
applied: the original is exported. An exclusion is about the labeler's label, so it never blocks
an applied correction (e.g. a recheck major fix the admin accepted: the original stays excluded,
the correction is exported).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

import asyncpg

from corpus.contracts.interfaces import EXPORT_VERSION


@dataclass(frozen=True)
class CorrectionFact:
    correction_id: UUID
    payload: dict[str, Any]
    created_at: datetime
    applied: bool


@dataclass(frozen=True)
class ExportPick:
    source: Literal["original", "correction"]
    payload: dict[str, Any]
    label_id: UUID
    correction_id: UUID | None = None


def pick_export(task_state: str, label_id: UUID, original: dict[str, Any], excluded: bool,
                corrections: list[CorrectionFact]) -> ExportPick | None:
    if task_state != "approved":
        return None
    applied = [c for c in corrections if c.applied]
    if applied:
        c = max(applied, key=lambda c: (c.created_at, str(c.correction_id)))
        return ExportPick("correction", c.payload, label_id, c.correction_id)
    if excluded:
        return None
    return ExportPick("original", original, label_id)


# One page of a bucket's exportable rows (label / double_label tasks with a label), with everything
# pick_export and the export line need. Run inside `bucket_read` for the bucket (decisions.md, correction
# 13). Keyset paging on task_id (the primary key, stable across a bucket move): `$3` is the last task_id
# of the previous page (NULL for the first), `$2` an optional project, `$4` the page size.
EXPORT_PAGE_SQL = """
SELECT t.task_id, t.state, t.project_id, lv.label_id, lv.payload, lv.schema_id, lv.schema_version,
       a.asset_id, a.sha256, a.width, a.height,
       EXISTS (SELECT 1 FROM export_exclusions x WHERE x.label_id = lv.label_id) AS excluded,
       COALESCE((SELECT jsonb_agg(jsonb_build_object(
                    'correction_id', c.correction_id, 'payload', c.payload,
                    'created_at', c.created_at,
                    'applied', (r.outcome = 'approve') OR EXISTS (
                        SELECT 1 FROM disputes d WHERE d.ref_id = c.review_id
                           AND d.resolution = 'accept_correction')))
                   FROM label_corrections c JOIN reviews r ON r.review_id = c.review_id
                  WHERE c.task_id = t.task_id), '[]'::jsonb) AS corrections
  FROM tasks t JOIN label_versions lv ON lv.task_id = t.task_id JOIN assets a ON a.asset_id = t.asset_id
 WHERE t.bucket = $1 AND t.kind IN ('label', 'double_label') AND t.state = 'approved'
   AND ($2::uuid IS NULL OR t.project_id = $2) AND ($3::uuid IS NULL OR t.task_id > $3)
 ORDER BY t.task_id
 LIMIT $4
"""


def _facts(raw: Any) -> list[CorrectionFact]:
    if isinstance(raw, str):
        import json
        raw = json.loads(raw)
    out = []
    for c in raw or []:
        ts = c["created_at"]
        out.append(CorrectionFact(
            correction_id=UUID(str(c["correction_id"])), payload=c["payload"],
            created_at=ts if isinstance(ts, datetime) else datetime.fromisoformat(ts),
            applied=bool(c["applied"])))
    return out


def _payload(v: Any) -> Any:
    if isinstance(v, str):
        import json
        return json.loads(v)
    return v


@dataclass(frozen=True)
class ExportRow:
    """One exported task: the pick plus what the line needs. No worker ids anywhere."""
    task_id: UUID
    project_id: UUID
    pick: ExportPick
    schema_id: str
    schema_version: int
    asset_id: UUID
    sha256: str
    width: int | None
    height: int | None


def export_line(row: ExportRow) -> str:
    """The JSONL line (without the newline) of docs/contracts/export.md, export_version 1."""
    import json
    return json.dumps({
        "export_version": EXPORT_VERSION, "project_id": str(row.project_id), "task_id": str(row.task_id),
        "asset": {"asset_id": str(row.asset_id), "sha256": row.sha256, "width": row.width, "height": row.height},
        "schema_id": row.schema_id, "schema_version": row.schema_version,
        "source": row.pick.source, "label": row.pick.payload}, separators=(",", ":"), ensure_ascii=False)


async def export_page(conn: asyncpg.Connection, bucket: int, project_id: UUID | None = None,
                      after: UUID | None = None, limit: int = 1000) -> tuple[list[ExportRow], UUID | None, int]:
    """(rows, last task_id read or None when the bucket is exhausted, tasks read). A page can hold fewer
    exported rows than `limit` (an excluded original exports nothing); the cursor still advances."""
    recs = await conn.fetch(EXPORT_PAGE_SQL, bucket, project_id, after, limit)
    rows = []
    for r in recs:
        pick = pick_export(r["state"], r["label_id"], _payload(r["payload"]), r["excluded"], _facts(r["corrections"]))
        if pick is not None:
            rows.append(ExportRow(r["task_id"], r["project_id"], pick, r["schema_id"], r["schema_version"],
                                  r["asset_id"], r["sha256"], r["width"], r["height"]))
    last = recs[-1]["task_id"] if len(recs) == limit else None
    return rows, last, len(recs)


async def export_bucket(conn: asyncpg.Connection, bucket: int) -> list[tuple[UUID, ExportPick]]:
    """(task_id, pick) for every approved task of the bucket that exports something."""
    out: list[tuple[UUID, ExportPick]] = []
    after: UUID | None = None
    while True:
        rows, after, _n = await export_page(conn, bucket, None, after, 1000)
        out += [(r.task_id, r.pick) for r in rows]
        if after is None:
            return out
