"""Ingest worker (behavior.md §10): S3 vendor drop -> SQS -> verify, probe, thumbnail, content-
addressed copy, DynamoDB catalog, then asset + label task + outbox on the owning shard."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from enum import StrEnum
from typing import Any
from urllib.parse import unquote_plus
from uuid import UUID

from botocore.exceptions import ClientError

from corpus.common import outbox
from corpus.common.config import Settings, settings as default_settings
from corpus.common.db import Pools, bucket_tx
from corpus.common.errors import InvalidPayload, NotFound
from corpus.common.ids import bucket_of, task_ref
from corpus.common.projects import get_project
from corpus.core.tasks.schemas import validate_for_project, validate_payload
from corpus.contracts.interfaces import Router
from corpus.ingest import media
from corpus.ingest.aws import Names, client

log = logging.getLogger("corpus.ingest")
ASSET_NS = uuid.UUID("5d0e2f6e-0a54-4c0f-9d52-7a9b5f1c0001")
GOLD_SIDECAR_SUFFIX = ".gold.json"


class Outcome(StrEnum):
    INGESTED = "ingested"        # new asset (+ task unless gold)
    DUPLICATE = "duplicate"      # asset already existed; nothing written
    REJECTED = "rejected"        # permanent failure; sent to the DLQ
    IGNORED = "ignored"          # not an ingestible object (test event, sidecar)


_RANK = {Outcome.IGNORED: 0, Outcome.DUPLICATE: 1, Outcome.INGESTED: 2, Outcome.REJECTED: 3}


class Reject(Exception):
    """Permanent failure: message goes to the DLQ."""


def asset_id_for(project_id: UUID, sha256: str) -> UUID:
    """Deterministic, so DynamoDB, Postgres and replays always agree on the id."""
    return uuid.uuid5(ASSET_NS, f"{project_id}:{sha256}")


class IngestWorker:
    def __init__(self, pools: Pools, router: Router, settings: Settings | None = None, *,
                 concurrency: int = 8, gold_sidecar: bool = True):
        self.pools = pools
        self.router = router
        self.cfg = settings or default_settings()
        self.names = Names(self.cfg)
        self.concurrency = concurrency
        self.gold_sidecar = gold_sidecar
        self._s3 = client("s3", self.cfg)
        self._sqs = client("sqs", self.cfg)
        self._ddb = client("dynamodb", self.cfg)
        self._exec = ThreadPoolExecutor(max_workers=concurrency * 2 + 4, thread_name_prefix="ingest")
        self._queue_url: str | None = None
        self._dlq_url: str | None = None
        self.stats: dict[str, int] = {o.value: 0 for o in Outcome} | {"retried": 0}

    # ------------------------------------------------------------------ aws plumbing
    async def _aws(self, fn, /, *a, **kw):
        return await asyncio.get_running_loop().run_in_executor(self._exec, lambda: fn(*a, **kw))

    async def _urls(self) -> tuple[str, str]:
        if self._queue_url is None:
            self._queue_url = (await self._aws(self._sqs.get_queue_url, QueueName=self.names.queue))["QueueUrl"]
            self._dlq_url = (await self._aws(self._sqs.get_queue_url, QueueName=self.names.dlq))["QueueUrl"]
        return self._queue_url, self._dlq_url  # type: ignore[return-value]

    # ------------------------------------------------------------------ main loop
    async def run_forever(self, stop_event: asyncio.Event) -> None:
        queue_url, _ = await self._urls()
        inflight: set[asyncio.Task] = set()
        try:
            while not stop_event.is_set():
                free = self.concurrency - len(inflight)
                if free <= 0:
                    _, inflight = await asyncio.wait(inflight, return_when=asyncio.FIRST_COMPLETED)
                    continue
                try:
                    resp = await self._aws(
                        self._sqs.receive_message, QueueUrl=queue_url, MaxNumberOfMessages=min(10, free),
                        WaitTimeSeconds=1, AttributeNames=["ApproximateReceiveCount"])
                except Exception:
                    log.exception("receive_message failed")
                    await asyncio.sleep(1)
                    continue
                for m in resp.get("Messages", []):
                    t = asyncio.create_task(self._handle(queue_url, m))
                    inflight.add(t)
                    t.add_done_callback(inflight.discard)
        finally:
            if inflight:
                await asyncio.gather(*inflight, return_exceptions=True)
            self._exec.shutdown(wait=False)

    async def _handle(self, queue_url: str, msg: dict) -> None:
        try:
            await self.process_message(msg)
        except Exception:
            self.stats["retried"] += 1
            log.exception("ingest failed (will be redelivered; DLQ after 5 receives)")
            try:   # short backoff instead of the queue's 30 s visibility timeout
                await self._aws(self._sqs.change_message_visibility, QueueUrl=queue_url,
                                ReceiptHandle=msg["ReceiptHandle"], VisibilityTimeout=2)
            except Exception:
                pass
            return
        try:
            await self._aws(self._sqs.delete_message, QueueUrl=queue_url, ReceiptHandle=msg["ReceiptHandle"])
        except Exception:
            log.exception("delete_message failed (replay is harmless)")

    # ------------------------------------------------------------------ one message
    async def process_message(self, msg: dict[str, Any] | str) -> Outcome:
        """Process one SQS message (S3 notification, or {"bucket","key"}). Permanent failures are
        sent to the DLQ and return REJECTED. Transient failures raise (message is not deleted and
        SQS redelivers; after 5 receives the queue's redrive policy dead-letters it).
        The caller deletes the message unless this raises."""
        body = msg.get("Body", msg) if isinstance(msg, dict) else msg
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except ValueError:
                return await self._dead_letter({"raw": body}, "unparseable message body")
        records = _records(body)
        if records is None:
            return self._count(Outcome.IGNORED)
        worst = Outcome.IGNORED
        for bucket, key in records:
            try:
                out = await self._ingest_object(bucket, key)
            except Reject as e:
                out = await self._dead_letter({"bucket": bucket, "key": key}, str(e))
            self._count(out)
            if _RANK[out] > _RANK[worst]:
                worst = out
        return worst

    def _count(self, o: Outcome) -> Outcome:
        self.stats[o.value] += 1
        return o

    async def _dead_letter(self, record: dict, reason: str) -> Outcome:
        _, dlq = await self._urls()
        log.warning("dead-letter %s: %s", record, reason)
        await self._aws(self._sqs.send_message, QueueUrl=dlq,
                        MessageBody=json.dumps({"record": record, "reason": reason}))
        return Outcome.REJECTED

    # ------------------------------------------------------------------ one object
    async def _ingest_object(self, bucket: str, key: str) -> Outcome:
        if key.endswith(GOLD_SIDECAR_SUFFIX):
            return Outcome.IGNORED
        with tempfile.TemporaryDirectory(prefix="ingest-") as tmp:
            src = os.path.join(tmp, "src")
            try:
                sha, size, meta, ctype = await self._aws(self._download, bucket, key, src)
            except ClientError as e:
                code = e.response.get("Error", {}).get("Code")
                if code in ("NoSuchKey", "404", "NotFound"):
                    raise RuntimeError(f"object {bucket}/{key} not found (yet)") from e
                raise
            declared = (meta.get("sha256") or "").strip().lower()
            if not declared:
                raise Reject("missing sha256 metadata")
            if declared != sha:
                raise Reject(f"checksum mismatch: declared {declared} actual {sha}")
            pid = meta.get("project_id") or meta.get("project-id")
            try:
                project_id = UUID(pid or "")
            except ValueError:
                raise Reject(f"missing/invalid project_id metadata: {pid!r}") from None
            try:
                project = await get_project(self.pools.identity, project_id)
            except NotFound:
                raise Reject(f"unknown project {project_id}") from None
            gold = await self._gold_answer(bucket, key, meta)
            if gold is not None:
                # A gold answer is scored against labelers' payloads: it must be a valid payload
                # of the project's schema and use only the project's classes (decisions.md #48).
                try:
                    validate_payload(project.schema_id, project.schema_version, gold)
                    validate_for_project(project, gold)
                except InvalidPayload as e:
                    raise Reject(f"gold_answer rejected: {e}") from None

            try:
                pr = await media.probe(src, ctype)
                thumb_path = os.path.join(tmp, "thumb.jpg")
                if pr.media_type in ("image", "video"):
                    await media.thumbnail(src, thumb_path)
            except media.MediaError as e:
                raise Reject(str(e)) from e
            has_thumb = pr.media_type in ("image", "video")
            # decisions.md #55: phone-sized work image next to the thumbnail (images only). A
            # failure is not a Reject: the lease falls back to the original.
            work_path = os.path.join(tmp, "work.webp")
            has_work = pr.media_type == "image" and await media.work_rendition(src, work_path)

            orig_key, thumb_key = f"orig/{sha}", f"thumbs/{sha}.jpg"
            work_key = f"work/{sha}.webp"
            await self._put_original(bucket, key, orig_key)
            if has_thumb:
                await self._aws(self._put_file, self.names.media_bucket, thumb_key, thumb_path, "image/jpeg")
            if has_work:
                await self._aws(self._put_file, self.names.media_bucket, work_key, work_path, "image/webp")
            asset_id = asset_id_for(project_id, sha)
            await self._catalog(sha, project_id, asset_id, size, pr.media_type, orig_key)
            inserted = await self._insert_shard(
                sha=sha, project_id=project_id, asset_id=asset_id, size=size, pr=pr,
                orig_key=orig_key, thumb_key=thumb_key if has_thumb else None,
                work_key=work_key if has_work else None, gold=gold)
            return Outcome.INGESTED if inserted else Outcome.DUPLICATE

    def _download(self, bucket: str, key: str, path: str) -> tuple[str, int, dict, str | None]:
        r = self._s3.get_object(Bucket=bucket, Key=key)
        h, n = hashlib.sha256(), 0
        with open(path, "wb") as f:
            for chunk in r["Body"].iter_chunks(1 << 20):
                h.update(chunk)
                f.write(chunk)
                n += len(chunk)
        return h.hexdigest(), n, {k.lower(): v for k, v in r.get("Metadata", {}).items()}, r.get("ContentType")

    async def _gold_answer(self, bucket: str, key: str, meta: dict) -> Any | None:
        raw = meta.get("gold_answer")
        if raw is None and self.gold_sidecar:
            try:
                r = await self._aws(self._s3.get_object, Bucket=bucket, Key=key + GOLD_SIDECAR_SUFFIX)
                raw = await self._aws(lambda: r["Body"].read().decode())
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") not in ("NoSuchKey", "404"):
                    raise
        if raw is None:
            return None
        try:
            val = json.loads(raw)
        except ValueError:
            raise Reject("gold_answer is not valid JSON") from None
        if val is None:
            return None
        return val

    async def _put_original(self, bucket: str, key: str, orig_key: str) -> None:
        """Content-addressed copy; skipped when it already exists."""
        try:
            await self._aws(self._s3.head_object, Bucket=self.names.media_bucket, Key=orig_key)
            return
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") not in ("404", "NoSuchKey", "NotFound"):
                raise
        await self._aws(self._s3.copy_object, Bucket=self.names.media_bucket, Key=orig_key,
                        CopySource={"Bucket": bucket, "Key": key})

    def _put_file(self, bucket: str, key: str, path: str, ctype: str) -> None:
        with open(path, "rb") as f:
            self._s3.put_object(Bucket=bucket, Key=key, Body=f.read(), ContentType=ctype)

    async def _catalog(self, sha: str, project_id: UUID, asset_id: UUID, size: int,
                       media_type: str, orig_key: str) -> None:
        try:
            await self._aws(
                self._ddb.put_item, TableName=self.names.table,
                Item={"sha256": {"S": sha}, "project_id": {"S": str(project_id)},
                      "asset_id": {"S": str(asset_id)}, "bucket": {"N": str(bucket_of(sha))},
                      "bytes": {"N": str(size)}, "media_type": {"S": media_type},
                      "s3_key": {"S": orig_key}},
                ConditionExpression="attribute_not_exists(sha256) AND attribute_not_exists(project_id)")
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise

    async def _insert_shard(self, *, sha: str, project_id: UUID, asset_id: UUID, size: int,
                            pr: media.Probe, orig_key: str, thumb_key: str | None, gold: Any,
                            work_key: str | None = None) -> bool:
        bucket = bucket_of(sha)
        renditions = {"thumb": thumb_key} if thumb_key else {}
        if work_key:
            renditions["work"] = work_key

        async def write(pool, shard_id: str) -> bool:
            async with bucket_tx(pool, bucket) as conn:
                row = await conn.fetchrow(
                    "INSERT INTO assets (asset_id, sha256, bucket, project_id, s3_key, media_type, bytes,"
                    " width, height, duration_ms, renditions, gold_answer) "
                    "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12) "
                    "ON CONFLICT (project_id, sha256) DO NOTHING RETURNING asset_id",
                    asset_id, sha, bucket, project_id, orig_key, pr.media_type, size,
                    pr.width, pr.height, pr.duration_ms, renditions, gold)
                if row is None:
                    return False
                await outbox.emit(conn, bucket=bucket, event_type="AssetIngested", aggregate_id=asset_id,
                                  payload={"asset_id": asset_id, "sha256": sha, "project_id": project_id,
                                           "bytes": size, "media_type": pr.media_type})
                if gold is None:   # gold assets get per-worker gold tasks from the task engine
                    task_id = uuid.uuid4()
                    await conn.execute(
                        "INSERT INTO tasks (task_id, bucket, asset_id, project_id, kind, state) "
                        "VALUES ($1,$2,$3,$4,'label','queued')", task_id, bucket, asset_id, project_id)
                    await outbox.emit(conn, bucket=bucket, event_type="TaskCreated", aggregate_id=task_id,
                                      payload={"task_id": task_id, "task_ref": task_ref(bucket, task_id),
                                               "kind": "label", "project_id": project_id,
                                               "asset_id": asset_id, "parent_task_id": None})
                return True

        return await self.router.with_bucket(bucket, write)


def _records(body: Any) -> list[tuple[str, str]] | None:
    """(bucket, key) pairs from an S3 notification or a direct {"bucket","key"}; None = ignore."""
    if not isinstance(body, dict):
        return None
    if "Records" in body:
        out = []
        for r in body["Records"]:
            s3 = r.get("s3")
            if s3:
                out.append((s3["bucket"]["name"], unquote_plus(s3["object"]["key"])))
        return out or None
    if "bucket" in body and "key" in body:
        return [(body["bucket"], body["key"])]
    return None   # s3:TestEvent etc.
