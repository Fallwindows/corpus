"""Identifier helpers. The ONLY implementation of bucket_of / task_ref (behavior.md §0)."""
from __future__ import annotations

import hashlib
import re
from uuid import UUID

_SHA_RE = re.compile(r"[0-9a-f]{64}")
_REF_RE = re.compile(r"[tdc][0-9a-f]{35}")

N_BUCKETS = 4096


def bucket_of(sha256_hex: str) -> int:
    """First 12 bits of the asset's SHA-256 → 0..4095."""
    if not isinstance(sha256_hex, str) or not _SHA_RE.fullmatch(sha256_hex):
        raise ValueError("sha256_hex must be 64 lowercase hex chars")
    return int(sha256_hex[:3], 16)


def _ref(prefix: str, bucket: int, ident: UUID) -> str:
    if not 0 <= bucket < N_BUCKETS:
        raise ValueError(f"bucket out of range: {bucket}")
    return f"{prefix}{bucket:03x}{ident.hex}"


def _parse(prefix: str, ref: str) -> tuple[int, UUID]:
    if not isinstance(ref, str) or not _REF_RE.fullmatch(ref) or not ref.startswith(prefix):
        raise ValueError(f"bad {prefix}-ref: {ref!r}")
    try:
        return int(ref[1:4], 16), UUID(hex=ref[4:])
    except ValueError as e:
        raise ValueError(f"bad {prefix}-ref: {ref!r}") from e


def task_ref(bucket: int, task_id: UUID) -> str:
    return _ref("t", bucket, task_id)


def parse_task_ref(ref: str) -> tuple[int, UUID]:
    return _parse("t", ref)


def dispute_ref(bucket: int, dispute_id: UUID) -> str:
    return _ref("d", bucket, dispute_id)


def parse_dispute_ref(ref: str) -> tuple[int, UUID]:
    return _parse("d", ref)


def card_ref(bucket: int, key: UUID) -> str:
    """Decision card ref (decisions.md #57): `c` + bucket + the card key, which is the dispute's
    `ref_id` (pair / review) or, when that is NULL (gold), the dispute id."""
    return _ref("c", bucket, key)


def parse_card_ref(ref: str) -> tuple[int, UUID]:
    return _parse("c", ref)


def unit_hash(data: bytes) -> float:
    """Deterministic uniform [0,1) from bytes (used for sampling decisions, behavior.md §4)."""
    return int(hashlib.sha256(data).hexdigest()[:8], 16) / 2**32
