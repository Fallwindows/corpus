"""Configuration and numeric defaults (behavior.md §12). Env vars override, prefix CORPUS_."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str) -> str:
    return os.environ.get(f"CORPUS_{name}", default)


STATUS_CACHE_TTL_S = 5
MAX_ACTIVE_LEASES = 3
PROMOTION_MIN_CHECKS = 200
PROMOTION_MAX_FAIL_RATE = 0.01
CUTOFF_MIN_ADDITIONAL_BAD = 1
WRONG_SHARD_MAX_RETRIES = 5          # minimum attempts
WRONG_SHARD_RETRY_BUDGET_S = 7.0      # keep retrying until this deadline (> 5 s fence budget, decisions #17)
ROUTING_POLL_S = 1.0

DEFAULT_COMPARER_PARAMS = {
    "bbox_iou": {"iou_min": 0.9},
    "classify_exact": {},
    "segment_overlap": {"overlap_min": 0.8},
    "freeform_exact": {},
    "tags_jaccard": {"jaccard_min": 0.8},     # classify@2 (decisions.md #48)
}


@dataclass(frozen=True)
class Settings:
    identity_dsn: str = field(default_factory=lambda: _env(
        "IDENTITY_DSN", "postgresql://corpus:corpus@127.0.0.1:16530/corpus_identity"))
    redis_url: str = field(default_factory=lambda: _env("REDIS_URL", "redis://127.0.0.1:16379/0"))
    kafka_bootstrap: str = field(default_factory=lambda: _env("KAFKA", "127.0.0.1:16092"))
    aws_endpoint: str = field(default_factory=lambda: _env("AWS_ENDPOINT", "http://127.0.0.1:16566"))
    # Endpoint the BROWSER reaches S3 at, used only to presign URLs. Empty = same as aws_endpoint. Local mode
    # (deploy/local): the API container reaches LocalStack at http://localstack:4566 but presigned URLs must say
    # http://127.0.0.1:16832, so server-side S3 calls (sidecar writes) and presigning use different endpoints.
    aws_public_endpoint: str = field(default_factory=lambda: _env("AWS_PUBLIC_ENDPOINT", ""))
    opensearch_url: str = field(default_factory=lambda: _env("OPENSEARCH", "http://127.0.0.1:16920"))
    events_topic: str = field(default_factory=lambda: _env("EVENTS_TOPIC", "corpus.events"))
    redis_prefix: str = field(default_factory=lambda: _env("REDIS_PREFIX", "cpx:"))
    resource_prefix: str = field(default_factory=lambda: _env("RESOURCE_PREFIX", "cpx"))
    redis_max_connections: int = field(default_factory=lambda: int(_env("REDIS_MAX_CONNECTIONS", "64")))
    pool_min: int = field(default_factory=lambda: int(_env("POOL_MIN", "1")))
    pool_max: int = field(default_factory=lambda: int(_env("POOL_MAX", "10")))


def settings() -> Settings:
    return Settings()
