"""Task-type payload schemas (behavior.md §4 step 4). v0 types: bbox, classify, segment, freeform.

These shapes are the CONTRACT the comparers (corpus/core/consensus) are written against. Gold answers
(`assets.gold_answer`) use exactly the same shape as a labeler's payload for that type.

bbox@1      {"boxes": [{"x": 10, "y": 20, "w": 30.5, "h": 40, "cls": "cow"}, ...]}
            Pixel coordinates in the source image, origin top-left; x,y >= 0, w,h > 0.
            `boxes` may be empty (nothing to label). At most 1000 boxes. No extra keys.
classify@1  {"cls": "healthy"}
            Exactly one class label (non-empty string, <= 200 chars). No extra keys.
classify@2  {"tags": ["healthy", "calf"]}
            Multi-tag classification: 1..50 distinct class labels (each as for classify@1).
            No extra keys. Compared with `tags_jaccard` (decisions.md #48).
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

`validate_for_project(project, payload)` adds the project's own rules on top (call it AFTER
`validate_payload`): every class a payload names must be one of `project.classes` ids (when the
project defines classes), and a single-choice project (`multi_label` false) gets exactly one tag.
"""
from __future__ import annotations

import math

from typing import Any

from jsonschema import Draft202012Validator

from corpus.common.errors import InvalidPayload
from corpus.contracts.interfaces import ProjectConfig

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
    ("classify", 2): {
        "type": "object",
        "required": ["tags"],
        "additionalProperties": False,
        "properties": {"tags": {"type": "array", "minItems": 1, "maxItems": 50,
                                "uniqueItems": True, "items": _CLS}},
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


def payload_classes(schema_id: str, payload: Any) -> list[tuple[str, str]]:
    """(path, class id) for every class a schema-valid payload names, in payload order."""
    if schema_id == "bbox":
        return [(f"boxes/{i}/cls", b["cls"]) for i, b in enumerate(payload["boxes"])]
    if schema_id == "segment":
        return [(f"segments/{i}/label", s["label"]) for i, s in enumerate(payload["segments"])]
    if schema_id == "classify":
        if "tags" in payload:
            return [(f"tags/{i}", t) for i, t in enumerate(payload["tags"])]
        return [("cls", payload["cls"])]
    return []


def validate_for_project(project: ProjectConfig, payload: Any) -> None:
    """Project rules on a payload that already passed `validate_payload` for the project's schema
    (decisions.md #48). Raises InvalidPayload. Used on submit, on review fixes and on gold ingest.

    * classes: when the project defines classes, every class the payload names must be one of
      their ids (an empty class list accepts any class, as before the UI stage).
    * single choice: a classify@2 project without `multi_label` accepts exactly one tag.
    """
    where = f"{project.schema_id}@{project.schema_version}"
    if project.classes:
        allowed = {c.id for c in project.classes}
        for path, cls in payload_classes(project.schema_id, payload):
            if cls not in allowed:
                raise InvalidPayload(f"{where} payload invalid at {path}: {cls!r} is not a class "
                                     "of this project")
    if (project.schema_id, project.schema_version) == ("classify", 2) and not project.multi_label:
        if len(payload["tags"]) != 1:
            raise InvalidPayload(f"{where} payload invalid at tags: this project is single-choice "
                                 "(exactly one tag)")


def check_project_config(project: ProjectConfig) -> None:
    """Config rules `create_project` enforces (raises InvalidPayload): the schema exists, and
    `multi_label` matches the classification schema (classify@1 single, classify@2 multi)."""
    key = (project.schema_id, project.schema_version)
    if key not in SCHEMAS:
        raise InvalidPayload(f"unknown task schema {key[0]}@{key[1]}")
    if key == ("classify", 1) and project.multi_label:
        raise InvalidPayload("classify@1 is single-choice: multi_label must be false")
    if key == ("classify", 2) and not project.multi_label:
        raise InvalidPayload("classify@2 is multi-tag: multi_label must be true")
    if project.multi_label and project.schema_id != "classify":
        raise InvalidPayload("multi_label applies to classification projects only")
    for cid in project.class_examples:
        if project.classes and cid not in {c.id for c in project.classes}:
            raise InvalidPayload(f"class_examples names unknown class {cid!r}")


# The comparer each schema is scored with (an admin-created project may not pick another one:
# the comparers are written against these payload shapes).
DEFAULT_COMPARER: dict[tuple[str, int], str] = {
    ("bbox", 1): "bbox_iou",
    ("classify", 1): "classify_exact",
    ("classify", 2): "tags_jaccard",
    ("segment", 1): "segment_overlap",
    ("freeform", 1): "freeform_exact",
}


def class_containment(schema_id: str, schema_version: int, cls: str) -> dict[str, Any] | None:
    """A jsonb containment pattern (`payload @> pattern`) matching any payload of the schema that
    names class `cls`; None for schemas without classes (freeform)."""
    if schema_id == "bbox":
        return {"boxes": [{"cls": cls}]}
    if schema_id == "segment":
        return {"segments": [{"label": cls}]}
    if (schema_id, schema_version) == ("classify", 1):
        return {"cls": cls}
    if (schema_id, schema_version) == ("classify", 2):
        return {"tags": [cls]}
    return None


def fix_allowed(project: ProjectConfig) -> bool:
    """Reviewers may submit a corrected label (Fix) except on single-choice classification, where
    every fix would be a major one (classify_exact scores 1 or 0): there a reviewer approves or
    rejects, and a reject names the correct class (decisions.md #47)."""
    return (project.schema_id, project.schema_version) != ("classify", 1)
