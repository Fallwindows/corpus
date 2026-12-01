"""AuditSink: JSONL batches of every event into LocalStack S3 `{prefix}-audit` (behavior.md §9).

One object per polled batch, key `events/dt=YYYY-MM-DD/{first_event_id}.jsonl` (date of the first
event). Each line is the full envelope (so it carries `event_id`). The consumer commits Kafka
offsets only after the object is written, so a crash can duplicate at most one batch in a later
object; duplicates inside one process are skipped via an in-memory event_id set. The invariant
checker must therefore count audit lines distinct by `event_id` (duplicates across restarts are
detectable, never lost)."""
from __future__ import annotations

import asyncio
import json
import os
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from corpus.common.config import Settings, settings as _settings
from corpus.contracts.interfaces import EventEnvelope
from corpus.events.consumer import ConsumerRunner

GROUP = "audit"


def make_s3(cfg: Settings):
    return boto3.client(
        "s3", endpoint_url=cfg.aws_endpoint, region_name=os.environ.get("AWS_DEFAULT_REGION", "us-east-1"),
        aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_ID", "test"),
        aws_secret_access_key=os.environ.get("AWS_SECRET_ACCESS_KEY", "test"),
        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 3}))


class AuditSink:
    def __init__(self, settings: Settings | None = None, s3: Any = None, max_seen: int = 2_000_000):
        self.cfg = settings or _settings()
        self.s3 = s3 or make_s3(self.cfg)
        self.bucket = f"{self.cfg.resource_prefix}-audit"
        self.max_seen = max_seen
        self._buf: list[tuple[str, str, str]] = []   # (event_id, date, line)
        self._seen: set[str] = set()
        self.objects_written = 0
        self.lines_written = 0
        self.duplicates_skipped = 0

    async def ensure_bucket(self) -> None:
        def _mk() -> None:
            try:
                self.s3.head_bucket(Bucket=self.bucket)
            except ClientError:
                self.s3.create_bucket(Bucket=self.bucket)
        await asyncio.to_thread(_mk)

    async def handle(self, ev: EventEnvelope) -> None:
        eid = str(ev.event_id)
        if eid in self._seen:
            self.duplicates_skipped += 1
            return
        self._seen.add(eid)
        self._buf.append((eid, ev.occurred_at.date().isoformat(), ev.model_dump_json()))

    async def flush(self) -> None:
        if not self._buf:
            return
        buf = self._buf
        key = f"events/dt={buf[0][1]}/{buf[0][0]}.jsonl"
        body = ("\n".join(line for _, _, line in buf) + "\n").encode()
        # on failure the buffer is kept: the runner retries flush() before committing offsets
        await asyncio.to_thread(lambda: self.s3.put_object(Bucket=self.bucket, Key=key, Body=body,
                                                           ContentType="application/x-ndjson"))
        self._buf = []
        self.objects_written += 1
        self.lines_written += len(buf)
        if len(self._seen) > self.max_seen:
            self._seen.clear()

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        await self.ensure_bucket()
        await ConsumerRunner(GROUP, self.handle, self.cfg, on_batch_end=self.flush).run_forever(stop_event)


def read_audit_lines(s3: Any, bucket: str) -> list[dict[str, Any]]:
    """Helper for the invariant checker / tests: every line of every audit object."""
    out: list[dict[str, Any]] = []
    token = None
    while True:
        kw: dict[str, Any] = {"Bucket": bucket}
        if token:
            kw["ContinuationToken"] = token
        r = s3.list_objects_v2(**kw)
        for o in r.get("Contents", []):
            body = s3.get_object(Bucket=bucket, Key=o["Key"])["Body"].read().decode()
            out.extend(json.loads(l) for l in body.splitlines() if l.strip())
        if not r.get("IsTruncated"):
            return out
        token = r["NextContinuationToken"]
