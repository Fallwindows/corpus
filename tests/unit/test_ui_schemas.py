"""Payload validation for all 4 task types (corpus/core/tasks/schemas.py, behavior.md 4.4)."""
import pytest

from corpus.common.errors import InvalidPayload
from corpus.core.tasks.schemas import known_schemas, validate_payload

BOX = {"x": 10, "y": 20, "w": 30.5, "h": 40, "cls": "cow"}
SEG = {"start_ms": 0, "end_ms": 1500, "label": "grazing"}

GOOD = [
    ("bbox", {"boxes": [BOX]}), ("bbox", {"boxes": []}), ("bbox", {"boxes": [{**BOX, "x": 0, "y": 0}]}),
    ("classify", {"cls": "healthy"}), ("classify", {"cls": "é" * 200}),
    ("segment", {"segments": [SEG]}), ("segment", {"segments": []}),
    ("freeform", {"text": ""}), ("freeform", {"text": "x" * 10000}), ("freeform", {"text": "ñ\n\t😀"}),
]

BAD = [
    ("bbox", {}), ("bbox", {"boxes": None}), ("bbox", {"boxes": {}}), ("bbox", {"boxes": [1]}),
    ("bbox", {"boxes": [{**BOX, "w": 0}]}), ("bbox", {"boxes": [{**BOX, "h": -1}]}),
    ("bbox", {"boxes": [{**BOX, "x": -0.1}]}), ("bbox", {"boxes": [{**BOX, "cls": ""}]}),
    ("bbox", {"boxes": [{**BOX, "cls": 3}]}), ("bbox", {"boxes": [{**BOX, "x": "1"}]}),
    ("bbox", {"boxes": [{**BOX, "x": True}]}),
    ("bbox", {"boxes": [{k: v for k, v in BOX.items() if k != "h"}]}),
    ("bbox", {"boxes": [{**BOX, "extra": 1}]}), ("bbox", {"boxes": [], "extra": 1}),
    ("bbox", {"boxes": [{**BOX, "x": float("nan")}]}), ("bbox", {"boxes": [{**BOX, "w": float("inf")}]}),
    ("bbox", {"boxes": [{**BOX, "x": 1_000_001}]}), ("bbox", {"boxes": [BOX] * 1001}),
    ("bbox", {"boxes": [{**BOX, "cls": "a\x00b"}]}),
    ("classify", {}), ("classify", {"cls": ""}), ("classify", {"cls": "x" * 201}),
    ("classify", {"cls": None}), ("classify", {"cls": ["a"]}), ("classify", {"cls": "a", "z": 1}),
    ("classify", {"cls": "a\x00"}), ("classify", {"cls\x00": "a"}),
    ("segment", {}), ("segment", {"segments": [{**SEG, "end_ms": 0}]}),
    ("segment", {"segments": [{**SEG, "start_ms": 1500, "end_ms": 1500}]}),
    ("segment", {"segments": [{**SEG, "start_ms": 2000}]}),
    ("segment", {"segments": [{**SEG, "start_ms": -1}]}), ("segment", {"segments": [{**SEG, "start_ms": 1.5}]}),
    ("segment", {"segments": [{**SEG, "label": ""}]}), ("segment", {"segments": [{**SEG, "end_ms": 2**31}]}),
    ("segment", {"segments": [SEG] * 1001}), ("segment", {"segments": [{"start_ms": 0, "end_ms": 5}]}),
    ("freeform", {}), ("freeform", {"text": 1}), ("freeform", {"text": "x" * 10001}),
    ("freeform", {"text": "a\x00"}), ("freeform", {"text": "a", "b": 1}),
]


def test_registry_has_four_v0_types():
    assert known_schemas() == [("bbox", 1), ("classify", 1), ("classify", 2), ("freeform", 1), ("segment", 1)]


@pytest.mark.parametrize("sid,payload", GOOD)
def test_valid_payloads_accepted(sid, payload):
    validate_payload(sid, 1, payload)


@pytest.mark.parametrize("sid,payload", BAD)
def test_invalid_payloads_rejected_as_422(sid, payload):
    with pytest.raises(InvalidPayload) as ei:
        validate_payload(sid, 1, payload)
    assert ei.value.http_status == 422


@pytest.mark.parametrize("payload", [None, [], "x", 1, 1.5, True, [{"cls": "a"}]])
@pytest.mark.parametrize("sid", ["bbox", "classify", "segment", "freeform"])
def test_non_object_payload(sid, payload):
    with pytest.raises(InvalidPayload):
        validate_payload(sid, 1, payload)


@pytest.mark.parametrize("sid,ver", [("bbox", 2), ("bbox", 0), ("nope", 1), ("", 1), ("BBOX", 1)])
def test_unknown_schema(sid, ver):
    with pytest.raises(InvalidPayload):
        validate_payload(sid, ver, {"boxes": []})


def test_deep_nesting_and_huge_ints_rejected():
    deep = cur = {}
    for _ in range(40):
        cur["a"] = {}
        cur = cur["a"]
    with pytest.raises(InvalidPayload):
        validate_payload("freeform", 1, deep)
    with pytest.raises(InvalidPayload):
        validate_payload("segment", 1, {"segments": [{**SEG, "end_ms": 2**60}]})


def test_unsupported_value_types_rejected():
    with pytest.raises(InvalidPayload):
        validate_payload("freeform", 1, {"text": b"bytes"})
    with pytest.raises(InvalidPayload):
        validate_payload("freeform", 1, {"text": {1, 2}})
