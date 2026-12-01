"""Task-type payload schemas (behavior.md §4 step 4). v0 types: bbox, classify, segment, freeform.

These shapes are the CONTRACT the comparers (corpus/core/consensus) are written against. Gold answers
(`assets.gold_answer`) use exactly the same shape as a labeler's payload for that type.

bbox@1      {"boxes": [{"x": 10, "y": 20, "w": 30.5, "h": 40, "cls": "cow"}, ...]}
            Pixel coordinates in the source image, origin top-left; x,y >= 0, w,h > 0.
            `boxes` may be empty (nothing to label). At most 1000 boxes. No extra keys.
classify@1  {"cls": "healthy"}
            Exactly one class label (non-empty string, <= 200 chars). No extra keys.
segment@1   {"segments": [{"start_ms": 0, "end_ms": 1500, "label": "grazing"}, ...]}
            Video time segments in integer milliseconds; start_ms >= 0, end_ms > start_ms.
            `segments` may be empty. At most 1000 segments. No extra keys.
freeform@1  {"text": "free text answer"}
            String up to 10 000 chars. No extra keys.

`validate_payload(schema_id, version, payload)` raises `InvalidPayload` for an unknown
(schema_id, version) or a payload that does not match. Beyond the JSON schema it also rejects
anything Postgres jsonb cannot store or that would break hashing: NUL characters in any string
or key, non-finite floats (NaN/Infinity), integers outside +-2**53, nesting deeper than 32.
Coordinates are bounded by MAX_COORD, times by MAX_MS.
"""
from __future__ import annotations

import math

from typing import Any

from jsonschema import Draft202012Validator

from corpus.common.errors import InvalidPayload

_CLS = {"type": "string", "minLength": 1, "maxLength": 200}
MAX_COORD = 1_000_000          # pixels; far beyond any real image
MAX_MS = 2**31 - 1             # ~24.8 days of video
_NUM_GE0 = {"type": "number", "minimum": 0, "maximum": MAX_COORD}
_NUM_GT0 = {"type": "number", "exclusiveMinimum": 0, "maximum": MAX_COORD}

SCHEMAS: dict[tuple[str, int], dict[str, Any]] = {
    ("bbox", 1): {
        "type": "object",
        "required": ["boxes"],
        "additionalProperties": False,
        "properties": {
            "boxes": {
                "type": "array",
                "maxItems": 1000,
                "items": {
                    "type": "object",
                    "required": ["x", "y", "w", "h", "cls"],
                    "additionalProperties": False,
                    "properties": {"x": _NUM_GE0, "y": _NUM_GE0, "w": _NUM_GT0, "h": _NUM_GT0,
                                   "cls": _CLS},
                },
            }
        },
    },
    ("classify", 1): {
        "type": "object",
        "required": ["cls"],
        "additionalProperties": False,
        "properties": {"cls": _CLS},
    },
    ("segment", 1): {
        "type": "object",
        "required": ["segments"],
        "additionalProperties": False,
        "properties": {
            "segments": {
                "type": "array",
                "maxItems": 1000,
                "items": {
                    "type": "object",
                    "required": ["start_ms", "end_ms", "label"],
                    "additionalProperties": False,
                    "properties": {"start_ms": {"type": "integer", "minimum": 0,
                                                "maximum": MAX_MS},
                                   "end_ms": {"type": "integer", "minimum": 1, "maximum": MAX_MS},
                                   "label": _CLS},
                },
            }
        },
    },
    ("freeform", 1): {
        "type": "object",
        "required": ["text"],
        "additionalProperties": False,
        "properties": {"text": {"type": "string", "maxLength": 10000}},
    },
}

_VALIDATORS = {k: Draft202012Validator(v) for k, v in SCHEMAS.items()}
for _s in SCHEMAS.values():
    Draft202012Validator.check_schema(_s)


def known_schemas() -> list[tuple[str, int]]:
    return sorted(SCHEMAS)


_MAX_INT = 2**53


def check_storable(value: Any, path: str = "<root>", depth: int = 0) -> None:
    """Reject values jsonb / orjson cannot round-trip (raises InvalidPayload)."""
    if depth > 32:
        raise InvalidPayload(f"payload nested too deeply at {path}")
    if isinstance(value, str):
        if "\x00" in value:
            raise InvalidPayload(f"NUL character not allowed at {path}")
    elif isinstance(value, bool) or value is None:
        pass
    elif isinstance(value, int):
        if not -_MAX_INT <= value <= _MAX_INT:
            raise InvalidPayload(f"integer out of range at {path}")
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise InvalidPayload(f"non-finite number at {path}")
    elif isinstance(value, dict):
        for k, x in value.items():
            if not isinstance(k, str) or "\x00" in k:
                raise InvalidPayload(f"bad key at {path}")
            check_storable(x, f"{path}/{k}", depth + 1)
    elif isinstance(value, (list, tuple)):
        for i, x in enumerate(value):
            check_storable(x, f"{path}/{i}", depth + 1)
    else:
        raise InvalidPayload(f"unsupported value type {type(value).__name__} at {path}")


def validate_payload(schema_id: str, version: int, payload: Any) -> None:
    v = _VALIDATORS.get((schema_id, version))
    if v is None:
        raise InvalidPayload(f"unknown task schema {schema_id}@{version}")
    check_storable(payload)
    err = next(iter(sorted(v.iter_errors(payload), key=lambda e: list(e.path))), None)
    if err is not None:
        loc = "/".join(str(p) for p in err.path) or "<root>"
        raise InvalidPayload(f"{schema_id}@{version} payload invalid at {loc}: {err.message}")
    if schema_id == "segment":
        for i, seg in enumerate(payload["segments"]):
            if seg["end_ms"] <= seg["start_ms"]:
                raise InvalidPayload(f"segment@{version} payload invalid at segments/{i}: "
                                     "end_ms must be > start_ms")
