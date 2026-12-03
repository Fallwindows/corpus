"""Export jobs (UI stage step 9, decisions.md #83; docs/contracts/export.md).

A job exports ONE project's approved work as versioned JSONL, bucket by bucket: every page is its own
`router.with_bucket` + `bucket_read` (a read-only snapshot with the ownership check), keyset-paged on
`task_id`, so a bucket that moves between two pages is read from its new shard and no row is missed or
repeated. The file is streamed to S3 as a multipart upload from memory (nothing is written to disk).

The job row lives in the identity DB (`export_jobs`). The API process that runs it beats
`heartbeat_at` every few seconds; a queued or running job with no beat for 60 s is reported as failed
("interrupted"), so a dead process never leaves a job running forever.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Protocol
from uuid import UUID

import asyncpg

from corpus.common import s3
from corpus.common.config import Settings, settings as default_settings
from corpus.common.db import Pools, bucket_read
from corpus.common.errors import IdempotencyConflict, InvalidState, NotFound
from corpus.common.projects import get_project
from corpus.contracts.interfaces import (EXPORT_VERSION, EventEnvelope, ExportJob, ExportList,
                                         ExportRequest)
from corpus.core.review.export_rule import export_line, export_page

log = logging.getLogger("corpus.export")

EXPORT_NS = uuid.UUID("5a1d3c0e-7b4e-4d0c-9f25-2f6f6f7a9e11")
PAGE_SIZE = 1000
PART_SIZE = 8 * 1024 * 1024
STALE_S = 60
BEAT_S = 5.0
READ_AHEAD = 8                  # buckets read concurrently; lines are written in bucket order
N_BUCKETS = 4096
DOWNLOAD_TTL_S = 900
MAX_ERROR = 500


class Sink(Protocol):
    async def write(self, data: bytes) -> None: ...
    async def finish(self) -> int: ...
    async def abort(self) -> None: ...


class S3Sink:
    """Multipart upload fed from memory; a file smaller than one part is a single PUT."""

    def __init__(self, cfg: Settings, key: str):
        self.cfg, self.key = cfg, key
        self.bucket = s3.media_bucket(cfg)
        self._buf = bytearray()
        self._upload: str | None = None
        self._parts: list[dict[str, Any]] = []
        self._total = 0

    def _client(self):
        return s3.s3_client(self.cfg)

    async def write(self, data: bytes) -> None:
        self._buf += data
        self._total += len(data)
        while len(self._buf) >= PART_SIZE:
            await self._flush(bytes(self._buf[:PART_SIZE]))
            del self._buf[:PART_SIZE]

    async def _flush(self, chunk: bytes) -> None:
        c = self._client()
        if self._upload is None:
            r = await asyncio.to_thread(c.create_multipart_upload, Bucket=self.bucket, Key=self.key,
                                        ContentType="application/x-ndjson")
            self._upload = r["UploadId"]
        n = len(self._parts) + 1
        r = await asyncio.to_thread(c.upload_part, Bucket=self.bucket, Key=self.key, UploadId=self._upload,
                                    PartNumber=n, Body=chunk)
        self._parts.append({"ETag": r["ETag"], "PartNumber": n})

    async def finish(self) -> int:
        c = self._client()
        if self._upload is None:
            await asyncio.to_thread(c.put_object, Bucket=self.bucket, Key=self.key, Body=bytes(self._buf),
                                    ContentType="application/x-ndjson")
        else:
            if self._buf:
                await self._flush(bytes(self._buf))
            await asyncio.to_thread(c.complete_multipart_upload, Bucket=self.bucket, Key=self.key,
                                    UploadId=self._upload, MultipartUpload={"Parts": self._parts})
        self._buf.clear()
        return self._total

    async def abort(self) -> None:
        if self._upload is not None:
            try:
                await asyncio.to_thread(self._client().abort_multipart_upload, Bucket=self.bucket,
                                        Key=self.key, UploadId=self._upload)
            except Exception:  # noqa: BLE001 — best effort; an orphaned upload part expires with the bucket policy
                log.warning("could not abort multipart upload %s", self.key, exc_info=True)


class MemorySink:
    """Test sink: the whole file in memory."""

    def __init__(self) -> None:
        self.data = bytearray()
        self.finished = False
        self.aborted = False

    async def write(self, data: bytes) -> None:
        self.data += data

    async def finish(self) -> int:
        self.finished = True
        return len(self.data)

    async def abort(self) -> None:
        self.aborted = True


def export_key(project_id: UUID, job_id: UUID) -> str:
    return f"exports/{project_id}/{job_id}.jsonl"


def file_name(project_id: UUID) -> str:
    return f"corpus-export-{str(project_id)[:8]}-v{EXPORT_VERSION}.jsonl"


class PgExportService:
    """`ExportService`."""

    def __init__(self, pools: Pools, router: Any, cfg: Settings | None = None, *,
                 publisher: Callable[[EventEnvelope], Awaitable[None]] | None = None,
                 sink_factory: Callable[[UUID, UUID], Sink] | None = None, page_size: int = PAGE_SIZE,
                 beat_s: float = BEAT_S):
        self.pools = pools
        self.router = router
        self.cfg = cfg or default_settings()
        self.publisher = publisher
        self.page_size = page_size
        self.beat_s = beat_s
        self._sink_factory = sink_factory or (lambda pid, jid: S3Sink(self.cfg, export_key(pid, jid)))
        self._tasks: dict[UUID, asyncio.Task] = {}

    # ------------------------------------------------------------------ routes
    async def create(self, admin_id: UUID, idempotency_key: str, req: ExportRequest) -> tuple[ExportJob, bool]:
        if not 1 <= len(idempotency_key) <= 128:
            raise InvalidState("Idempotency-Key must be 1..128 characters")
        await get_project(self.pools.identity, req.project_id)         # NotFound
        job_id = uuid.uuid5(EXPORT_NS, f"{admin_id}:{idempotency_key}")
        await self._expire_stale()
        try:
            row = await self.pools.identity.fetchrow(
                "INSERT INTO export_jobs (job_id, project_id, requested_by, status, export_version, buckets_total) "
                "VALUES ($1,$2,$3,'queued',$4,$5) ON CONFLICT (job_id) DO NOTHING RETURNING *",
                job_id, req.project_id, admin_id, EXPORT_VERSION, N_BUCKETS)
        except asyncpg.UniqueViolationError:
            active = await self.pools.identity.fetchval(
                "SELECT job_id FROM export_jobs WHERE project_id = $1 AND status IN ('queued','running')",
                req.project_id)
            raise InvalidState(f"an export of this project is already running (job {active})") from None
        if row is None:
            existing = await self._row(job_id)
            if existing["project_id"] != req.project_id:
                raise IdempotencyConflict("this Idempotency-Key was used for another project")
            return self._job(existing), True
        self._tasks[job_id] = asyncio.ensure_future(self._run(job_id, req.project_id))
        self._tasks[job_id].add_done_callback(lambda _t, j=job_id: self._tasks.pop(j, None))
        return self._job(row), False

    async def get(self, job_id: UUID) -> ExportJob:
        await self._expire_stale()
        return self._job(await self._row(job_id))

    async def list(self, project_id: UUID | None = None, limit: int = 20) -> ExportList:
        await self._expire_stale()
        rows = await self.pools.identity.fetch(
            "SELECT * FROM export_jobs WHERE ($1::uuid IS NULL OR project_id = $1) "
            "ORDER BY created_at DESC, job_id LIMIT $2", project_id, max(1, min(limit, 50)))
        return ExportList(jobs=[self._job(r) for r in rows])

    async def wait(self, job_id: UUID) -> None:
        """Test hook: wait for the job's task (if this process runs it)."""
        t = self._tasks.get(job_id)
        if t is not None:
            await asyncio.shield(t)

    async def close(self) -> None:
        """Process shutdown: stop running jobs and say so (instead of waiting for the stale rule)."""
        for jid, t in list(self._tasks.items()):
            t.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)

    # ------------------------------------------------------------------ rows
    async def _row(self, job_id: UUID) -> asyncpg.Record:
        row = await self.pools.identity.fetchrow("SELECT * FROM export_jobs WHERE job_id = $1", job_id)
        if row is None:
            raise NotFound(f"export job {job_id}")
        return row

    async def _expire_stale(self) -> None:
        await self.pools.identity.execute(
            "UPDATE export_jobs SET status = 'failed', finished_at = now(), "
            "error = 'interrupted: the export process stopped' "
            "WHERE status IN ('queued','running') AND heartbeat_at < now() - make_interval(secs => $1)", float(STALE_S))

    def _job(self, r: asyncpg.Record) -> ExportJob:
        url = exp = None
        if r["status"] == "done" and r["s3_key"]:
            url = s3.presign_get(self.cfg, s3.media_bucket(self.cfg), r["s3_key"], DOWNLOAD_TTL_S,
                                 download_name=file_name(r["project_id"]))
            exp = datetime.now(timezone.utc) + timedelta(seconds=DOWNLOAD_TTL_S)
        return ExportJob(
            job_id=r["job_id"], project_id=r["project_id"], status=r["status"], export_version=r["export_version"],
            created_at=r["created_at"], started_at=r["started_at"], finished_at=r["finished_at"],
            buckets_total=r["buckets_total"], buckets_done=r["buckets_done"], rows=r["rows"], bytes=r["bytes"],
            error=r["error"], file_name=file_name(r["project_id"]) if r["status"] == "done" else None,
            download_url=url, download_expires_at=exp)

    # ------------------------------------------------------------------ the job
    async def _beat(self, job_id: UUID) -> None:
        while True:
            await asyncio.sleep(self.beat_s)
            try:
                await self.pools.identity.execute(
                    "UPDATE export_jobs SET heartbeat_at = now() WHERE job_id = $1 AND status = 'running'", job_id)
            except Exception:  # noqa: BLE001 — a missed beat only makes the stale rule fire later
                log.warning("export heartbeat failed", exc_info=True)

    async def _read_bucket(self, bucket: int, project_id: UUID) -> list[str]:
        """Every exported line of one bucket, page by page; each page is its own snapshot on whichever
        shard owns the bucket right then."""
        lines: list[str] = []
        after: UUID | None = None
        while True:
            async def page(pool: asyncpg.Pool, _sid: str, after=after):
                async with bucket_read(pool, bucket) as conn:
                    return await export_page(conn, bucket, project_id, after, self.page_size)
            rows, after, _n = await self.router.with_bucket(bucket, page)
            lines += [export_line(r) for r in rows]
            if after is None:
                return lines

    async def _run(self, job_id: UUID, project_id: UUID) -> None:
        ident = self.pools.identity
        sink = self._sink_factory(project_id, job_id)
        beat = None
        rows = nbytes = 0
        try:
            await ident.execute(
                "UPDATE export_jobs SET status = 'running', started_at = now(), heartbeat_at = now() "
                "WHERE job_id = $1 AND status = 'queued'", job_id)
            beat = asyncio.ensure_future(self._beat(job_id))
            buckets = list(range(N_BUCKETS))
            await ident.execute("UPDATE export_jobs SET buckets_total = $2 WHERE job_id = $1", job_id, len(buckets))
            done = 0
            for i in range(0, len(buckets), READ_AHEAD):
                chunk = buckets[i:i + READ_AHEAD]
                got = await asyncio.gather(*(self._read_bucket(b, project_id) for b in chunk))
                for lines in got:
                    if lines:
                        data = ("\n".join(lines) + "\n").encode()
                        await sink.write(data)
                        rows += len(lines)
                        nbytes += len(data)
                done += len(chunk)
                n = await ident.fetchval(
                    "UPDATE export_jobs SET buckets_done = $2, rows = $3, bytes = $4, heartbeat_at = now() "
                    "WHERE job_id = $1 AND status = 'running' RETURNING 1", job_id, done, rows, nbytes)
                if n is None:                # the stale rule failed this job: stop writing
                    await sink.abort()
                    return
            total = await sink.finish()
            await ident.execute(
                "UPDATE export_jobs SET status = 'done', finished_at = now(), s3_key = $2, bytes = $3, rows = $4 "
                "WHERE job_id = $1 AND status = 'running'", job_id, export_key(project_id, job_id), total, rows)
            await self._announce(job_id, project_id, "done", rows, total, None)
        except asyncio.CancelledError:
            await sink.abort()
            await self._fail(job_id, project_id, "interrupted: the export process stopped", rows, nbytes)
            raise
        except BaseException as e:  # noqa: BLE001
            log.exception("export %s failed", job_id)
            await sink.abort()
            await self._fail(job_id, project_id, f"{type(e).__name__}: {e}"[:MAX_ERROR], rows, nbytes)
        finally:
            if beat is not None:
                beat.cancel()

    async def _fail(self, job_id: UUID, project_id: UUID, error: str, rows: int, nbytes: int) -> None:
        try:
            n = await self.pools.identity.fetchval(
                "UPDATE export_jobs SET status = 'failed', finished_at = now(), error = $2 "
                "WHERE job_id = $1 AND status IN ('queued','running') RETURNING 1", job_id, error)
            if n is not None:
                await self._announce(job_id, project_id, "failed", rows, nbytes, error)
        except Exception:  # noqa: BLE001
            log.warning("could not record the failure of export %s", job_id, exc_info=True)

    async def _announce(self, job_id: UUID, project_id: UUID, status: str, rows: int, nbytes: int,
                        error: str | None) -> None:
        if self.publisher is None:
            return
        payload: dict[str, Any] = {"job_id": str(job_id), "project_id": str(project_id), "status": status,
                                   "export_version": EXPORT_VERSION, "rows": rows, "bytes": nbytes}
        if error:
            payload["error"] = error
        env = EventEnvelope(event_id=uuid.uuid5(EXPORT_NS, f"finished:{job_id}"), event_type="ExportFinished",
                            occurred_at=datetime.now(timezone.utc), shard_id="identity", bucket=-1,
                            aggregate_id=job_id, payload=payload)
        try:
            await self.publisher(env)
        except Exception:  # noqa: BLE001 — the job row is the truth
            log.warning("publishing ExportFinished for %s failed", job_id, exc_info=True)
