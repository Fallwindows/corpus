"""Admin project setup (UI stage step 4, decisions.md #51): create / list / get / patch projects,
presigned gold uploads into the ingest drop bucket and per-class example images.

Projects live in the identity DB. Rules:
* schema_id, schema_version, comparer and multi_label are fixed at create (labels, gold answers
  and corrections are all written against them).
* Classes can be added, renamed (label_en / label_es / color) and reordered; a class id can be
  removed only while no label, gold answer or label correction of the project names it (checked
  on every shard, fail closed) -> 409 CLASS_IN_USE.
* trial_size changes only while the project is a draft (the I8 replay judges every past trial
  promotion against the current trial_size).
* Every effective PATCH bumps config_version; a PATCH that changes nothing is a no-op.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

import asyncpg

from corpus.common.config import Settings, settings as default_settings
from corpus.common.db import Pools
from corpus.common.errors import (ClassInUse, CorpusError, IdempotencyConflict, InvalidPayload,
                                  InvalidState, NotFound, Unavailable)
from corpus.common.projects import invalidate_project, project_from_row
from corpus.common import s3
from corpus.contracts.interfaces import (ClassExamples, ClassExampleTicket,
                                         ClassExampleUploadRequest, GoldUploadRequest,
                                         ProjectConfig, ProjectCreate, ProjectPatch, UploadTicket)
from corpus.core.tasks.schemas import (DEFAULT_COMPARER, SCHEMAS, check_project_config,
                                       class_containment, validate_for_project, validate_payload)

log = logging.getLogger(__name__)

PROJECT_NS = UUID("0b8f8a2c-3f0e-4d55-9a57-3c1f6f0e5a51")
UPLOAD_TTL_S = 900
MAX_EXAMPLES_PER_KIND = 3
GOLD_SIDECAR_SUFFIX = ".gold.json"      # corpus.ingest.worker reads it next to the media object
_THRESHOLD_KEYS = ("iou_min", "overlap_min", "jaccard_min")
_IMMUTABLE = ("schema_id", "schema_version", "comparer", "multi_label")
_MUTABLE = ("name", "instructions_md", "classes", "class_examples", "double_label_rate",
            "spot_check_rate", "trial_size", "lease_seconds", "comparer_params", "status", "vendor")
_COLS = ("project_id", "name", "schema_id", "schema_version", "double_label_rate",
         "spot_check_rate", "trial_size", "comparer", "comparer_params", "lease_seconds",
         "classes", "instructions_md", "multi_label", "status", "config_version",
         "class_examples", "vendor")
_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}


_IN_USE_SQL = """
SELECT EXISTS (SELECT 1 FROM label_versions WHERE project_id = $1 AND payload @> $2::jsonb)
    OR EXISTS (SELECT 1 FROM assets WHERE project_id = $1 AND gold_answer @> $2::jsonb)
    OR EXISTS (SELECT 1 FROM label_corrections c JOIN tasks t ON t.task_id = c.task_id
                WHERE t.project_id = $1 AND c.payload @> $2::jsonb)
"""


def _check_params(params: dict[str, Any]) -> None:
    for k in _THRESHOLD_KEYS:
        if k in params:
            v = params[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 1:
                raise InvalidPayload(f"comparer_params.{k} must be a number in [0, 1]")


def _ext(filename: str) -> str:
    m = re.search(r"\.([A-Za-z0-9]{1,8})$", filename)
    return f".{m.group(1).lower()}" if m else ""


def _same(a: ProjectConfig, b: ProjectConfig) -> bool:
    skip = {"config_version", "updated_at"}
    return a.model_dump(mode="json", exclude=skip) == b.model_dump(mode="json", exclude=skip)


class PgProjectService:
    """`ProjectService` on the identity DB (+ shard fan-out for the class-in-use check, + S3)."""

    def __init__(self, pools: Pools, settings: Settings | None = None):
        assert pools.identity is not None
        self.pools = pools
        self.identity: asyncpg.Pool = pools.identity
        self.cfg = settings or default_settings()

    # ------------------------------------------------------------------ read
    async def get(self, project_id: UUID) -> ProjectConfig:
        row = await self.identity.fetchrow("SELECT * FROM projects WHERE project_id=$1", project_id)
        if row is None:
            raise NotFound(f"project {project_id}")
        return project_from_row(row)

    async def list(self, status: str | None = None) -> list[ProjectConfig]:
        rows = await self.identity.fetch(
            "SELECT * FROM projects WHERE ($1::text IS NULL OR status = $1) "
            "ORDER BY created_at, project_id", status)
        return [project_from_row(r) for r in rows]

    # ------------------------------------------------------------------ create
    async def create(self, admin_id: UUID, idempotency_key: str,
                     req: ProjectCreate) -> tuple[ProjectConfig, bool]:
        key = (req.schema_id, req.schema_version)
        if key not in SCHEMAS:
            raise InvalidPayload(f"unknown task schema {key[0]}@{key[1]}")
        comparer = DEFAULT_COMPARER[key]
        if req.comparer is not None and req.comparer != comparer:
            raise InvalidPayload(f"{key[0]}@{key[1]} projects are scored with {comparer}")
        _check_params(req.comparer_params)
        multi = req.multi_label if req.multi_label is not None else key == ("classify", 2)
        pid = req.project_id or uuid.uuid5(PROJECT_NS, f"{admin_id}:{idempotency_key}")
        cfg = ProjectConfig(
            project_id=pid, name=req.name, schema_id=req.schema_id,
            schema_version=req.schema_version, double_label_rate=req.double_label_rate,
            spot_check_rate=req.spot_check_rate, trial_size=req.trial_size, comparer=comparer,
            comparer_params=req.comparer_params, lease_seconds=req.lease_seconds,
            classes=req.classes, instructions_md=req.instructions_md, multi_label=multi,
            status=req.status, vendor=req.vendor)
        check_project_config(cfg)
        data = cfg.model_dump(mode="json")
        vals = [pid if c == "project_id" else data[c] for c in _COLS]
        row = await self.identity.fetchrow(
            f"INSERT INTO projects ({', '.join(_COLS)}) "
            f"VALUES ({', '.join(f'${i + 1}' for i in range(len(_COLS)))}) "
            "ON CONFLICT (project_id) DO NOTHING RETURNING *", *vals)
        if row is not None:
            return project_from_row(row), False
        existing = await self.get(pid)
        if (existing.name, existing.schema_id, existing.schema_version) != \
                (cfg.name, cfg.schema_id, cfg.schema_version):
            raise IdempotencyConflict(f"project {pid} already exists with a different definition")
        return existing, True

    # ------------------------------------------------------------------ patch
    async def patch(self, admin_id: UUID, project_id: UUID, req: ProjectPatch) -> ProjectConfig:
        sent = req.model_fields_set
        async with self.identity.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "SELECT * FROM projects WHERE project_id=$1 FOR UPDATE", project_id)
            if row is None:
                raise NotFound(f"project {project_id}")
            cur = project_from_row(row)
            for f in _IMMUTABLE:
                if f in sent and getattr(req, f) is not None and getattr(req, f) != getattr(cur, f):
                    raise InvalidPayload(f"{f} cannot change after a project is created")
            upd: dict[str, Any] = {}
            for f in _MUTABLE:
                if f not in sent:
                    continue
                v = getattr(req, f)
                if v is None and f != "vendor":
                    raise InvalidPayload(f"{f} may not be null")
                upd[f] = v
            new = cur.model_copy(update=upd)
            new = ProjectConfig.model_validate(new.model_dump())   # re-run validators
            if _same(new, cur):
                return cur
            if req.expected_config_version is not None and \
                    req.expected_config_version != cur.config_version:
                raise InvalidState(f"project config_version is {cur.config_version}, "
                                   f"not {req.expected_config_version} (edited meanwhile)")
            if new.status == "draft" and cur.status != "draft":
                raise InvalidState("a project cannot go back to draft")
            if new.trial_size != cur.trial_size and cur.status != "draft":
                raise InvalidState("trial_size can change only while the project is a draft")
            _check_params(new.comparer_params)
            # class_examples: the upload route adds keys; PATCH may only remove them.
            if "class_examples" in upd:
                for cid, ex in new.class_examples.items():
                    old = cur.class_examples.get(cid, ClassExamples())
                    if not set(ex.positive) <= set(old.positive) or \
                            not set(ex.negative) <= set(old.negative):
                        raise InvalidPayload("class example images are added through "
                                             "POST /v1/admin/projects/{id}/class-examples")
            removed = [c.id for c in cur.classes if c.id not in {x.id for x in new.classes}]
            if removed:
                for cid in removed:
                    if await self._class_in_use(cur, cid):
                        raise ClassInUse(f"class {cid!r} is used by labels of this project and "
                                         "cannot be removed (rename it instead)")
                kept = {x.id for x in new.classes}
                new = new.model_copy(update={"class_examples": {
                    c: e for c, e in new.class_examples.items() if c in kept}})
            check_project_config(new)
            data = new.model_dump(mode="json")
            row = await conn.fetchrow(
                "UPDATE projects SET name=$2, instructions_md=$3, classes=$4, class_examples=$5, "
                "double_label_rate=$6, spot_check_rate=$7, trial_size=$8, lease_seconds=$9, "
                "comparer_params=$10, status=$11, vendor=$12, config_version = config_version + 1, "
                "updated_at = now() WHERE project_id=$1 RETURNING *",
                project_id, data["name"], data["instructions_md"], data["classes"],
                data["class_examples"], data["double_label_rate"], data["spot_check_rate"],
                data["trial_size"], data["lease_seconds"], data["comparer_params"],
                data["status"], data["vendor"])
        invalidate_project(project_id)
        log.info("project %s edited by %s -> config_version %s", project_id, admin_id,
                 row["config_version"])
        return project_from_row(row)

    async def _class_in_use(self, project: ProjectConfig, cls: str) -> bool:
        pattern = class_containment(project.schema_id, project.schema_version, cls)
        if pattern is None:
            return False
        await self.pools.reload_shards()
        for sid in self.pools.shard_ids():
            try:
                pool = await self.pools.shard(sid)
                if await pool.fetchval(_IN_USE_SQL, project.project_id, pattern):
                    return True
            except CorpusError:
                raise
            except Exception as e:  # noqa: BLE001 — fail closed: an unchecked shard may use it
                raise Unavailable(f"cannot check class use on {sid}: {e}") from e
        return False

    # ------------------------------------------------------------------ uploads
    async def gold_upload(self, project_id: UUID, req: GoldUploadRequest) -> UploadTicket:
        """Validate the gold answer, write the `.gold.json` sidecar into the drop bucket FIRST (so
        ingest always finds it when the media object lands), then presign the media PUT. The PUT
        signs the sha256 + project_id metadata ingest requires."""
        project = await self.get(project_id)
        validate_payload(project.schema_id, project.schema_version, req.gold_answer)
        validate_for_project(project, req.gold_answer)
        key = f"gold/{project_id}/{req.sha256}{_ext(req.filename)}"
        bucket = s3.drop_bucket(self.cfg)
        body = json.dumps(req.gold_answer, separators=(",", ":")).encode()

        def put_sidecar() -> None:
            s3.s3_client(self.cfg).put_object(Bucket=bucket, Key=key + GOLD_SIDECAR_SUFFIX,
                                              Body=body, ContentType="application/json")
        try:
            await asyncio.to_thread(put_sidecar)
        except Exception as e:  # noqa: BLE001
            raise Unavailable(f"object store unreachable: {e}") from e
        url, headers = s3.presign_put(self.cfg, bucket, key, req.content_type, UPLOAD_TTL_S,
                                      {"sha256": req.sha256, "project_id": str(project_id)})
        return UploadTicket(key=key, upload_url=url, headers=headers,
                            expires_at=datetime.now(timezone.utc) + timedelta(seconds=UPLOAD_TTL_S))

    async def class_example_upload(self, project_id: UUID,
                                   req: ClassExampleUploadRequest) -> ClassExampleTicket:
        """Reserve a key for one example image (recorded in projects.class_examples at once,
        config_version bumped) and presign its PUT into the media bucket. At most 3 per class and
        kind; remove one with PATCH class_examples."""
        h = hashlib.sha256(req.class_id.encode()).hexdigest()[:16]
        key = f"class-examples/{project_id}/{h}/{uuid.uuid4().hex}.{_EXT[req.content_type]}"
        async with self.identity.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "SELECT * FROM projects WHERE project_id=$1 FOR UPDATE", project_id)
            if row is None:
                raise NotFound(f"project {project_id}")
            cur = project_from_row(row)
            if req.class_id not in {c.id for c in cur.classes}:
                raise InvalidPayload(f"{req.class_id!r} is not a class of this project")
            ex = cur.class_examples.get(req.class_id, ClassExamples())
            keys = list(getattr(ex, req.kind))
            if len(keys) >= MAX_EXAMPLES_PER_KIND:
                raise InvalidState(f"class {req.class_id!r} already has {MAX_EXAMPLES_PER_KIND} "
                                   f"{req.kind} examples; remove one first")
            ex = ex.model_copy(update={req.kind: [*keys, key]})
            examples = {**cur.class_examples, req.class_id: ex}
            data = {c: e.model_dump(mode="json") for c, e in examples.items()}
            ver = await conn.fetchval(
                "UPDATE projects SET class_examples=$2, config_version = config_version + 1, "
                "updated_at = now() WHERE project_id=$1 RETURNING config_version",
                project_id, data)
        invalidate_project(project_id)
        url, headers = s3.presign_put(self.cfg, s3.media_bucket(self.cfg), key, req.content_type,
                                      UPLOAD_TTL_S)
        return ClassExampleTicket(
            key=key, upload_url=url, headers=headers, class_id=req.class_id, kind=req.kind,
            config_version=ver,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=UPLOAD_TTL_S))
