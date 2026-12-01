"""Pure unit tests: schemas, sampling determinism, refs, permission matrix."""
from __future__ import annotations

import uuid

import pytest

from corpus.common.errors import InvalidPayload, WorkerNotAllowed
from corpus.common.ids import parse_task_ref, task_ref, unit_hash
from corpus.contracts.interfaces import Role, WorkerStatus
from corpus.core.tasks import claim_pool, validate_payload
from corpus.core.tasks.gold import gold_order_key

VALID = [
    ("bbox", {"boxes": []}),
    ("bbox", {"boxes": [{"x": 0, "y": 1.5, "w": 10, "h": 3, "cls": "cow"}]}),
    ("classify", {"cls": "healthy"}),
    ("segment", {"segments": [{"start_ms": 0, "end_ms": 10, "label": "grazing"}]}),
    ("segment", {"segments": []}),
    ("freeform", {"text": ""}),
]
INVALID = [
    ("bbox", {}),
    ("bbox", {"boxes": [{"x": -1, "y": 0, "w": 1, "h": 1, "cls": "a"}]}),
    ("bbox", {"boxes": [{"x": 0, "y": 0, "w": 0, "h": 1, "cls": "a"}]}),
    ("bbox", {"boxes": [{"x": 0, "y": 0, "w": 1, "h": 1}]}),
    ("bbox", {"boxes": [{"x": 0, "y": 0, "w": 1, "h": 1, "cls": "a", "z": 1}]}),
    ("bbox", {"boxes": [{"x": True, "y": 0, "w": 1, "h": 1, "cls": "a"}]}),
    ("classify", {"cls": ""}),
    ("classify", {"cls": "a", "extra": 1}),
    ("segment", {"segments": [{"start_ms": 5, "end_ms": 5, "label": "a"}]}),
    ("segment", {"segments": [{"start_ms": 0.5, "end_ms": 5, "label": "a"}]}),
    ("segment", {"segments": [{"start_ms": 0, "end_ms": 5, "cls": "a"}]}),   # key is "label"
    ("segment", {"segments": [{"start_ms": 0, "end_ms": 2**40, "label": "a"}]}),
    # poison values Postgres jsonb / orjson cannot store
    ("freeform", {"text": "a\x00b"}),
    ("bbox", {"boxes": [{"x": float("nan"), "y": 0, "w": 1, "h": 1, "cls": "a"}]}),
    ("bbox", {"boxes": [{"x": 0, "y": 0, "w": float("inf"), "h": 1, "cls": "a"}]}),
    ("bbox", {"boxes": [{"x": 2**70, "y": 0, "w": 1, "h": 1, "cls": "a"}]}),
    ("bbox", {"boxes": [{"x": 0, "y": 0, "w": 1, "h": 1, "cls": "a\x00"}]}),
    ("freeform", {"text": "x" * 10001}),
    ("freeform", {"text": 3}),
    ("freeform", []),
]


@pytest.mark.parametrize("sid,payload", VALID)
def test_valid_payloads(sid, payload):
    validate_payload(sid, 1, payload)


@pytest.mark.parametrize("sid,payload", INVALID)
def test_invalid_payloads(sid, payload):
    with pytest.raises(InvalidPayload):
        validate_payload(sid, 1, payload)


def test_unknown_schema():
    with pytest.raises(InvalidPayload):
        validate_payload("bbox", 2, {"boxes": []})
    with pytest.raises(InvalidPayload):
        validate_payload("polygon", 1, {})


def test_sampling_is_deterministic_and_uniformish():
    lid = uuid.uuid4()
    assert unit_hash(lid.bytes) == unit_hash(lid.bytes)
    assert unit_hash(lid.bytes) != unit_hash(lid.bytes + b"spot")
    xs = [unit_hash(uuid.UUID(int=i).bytes) for i in range(20000)]
    assert all(0 <= x < 1 for x in xs)
    frac = sum(x < 0.1 for x in xs) / len(xs)
    assert abs(frac - 0.1) < 3 * (0.1 * 0.9 / len(xs)) ** 0.5


def test_gold_order_deterministic_and_per_worker():
    assets = [uuid.uuid4() for _ in range(50)]
    w1, w2 = uuid.uuid4(), uuid.uuid4()
    o1 = sorted(assets, key=lambda a: gold_order_key(w1, a))
    assert o1 == sorted(assets, key=lambda a: gold_order_key(w1, a))
    assert o1 != sorted(assets, key=lambda a: gold_order_key(w2, a))


def test_task_ref_round_trip():
    for b in (0, 1, 0xABC, 4095):
        tid = uuid.uuid4()
        ref = task_ref(b, tid)
        assert len(ref) == 36 and ref[0] == "t"
        assert parse_task_ref(ref) == (b, tid)


def test_claim_pool_matrix():
    S, R = WorkerStatus, Role
    assert claim_pool(S.TRIAL, R.LABELER) == "gold"
    for s in (S.STANDARD, S.FLAGGED, S.PROBATION, S.REVIEWER):
        assert claim_pool(s, R.LABELER) == "label"
    assert claim_pool(S.REVIEWER, R.REVIEWER) == "review"
    for s in (S.TRIAL, S.STANDARD, S.FLAGGED, S.PROBATION):
        with pytest.raises(WorkerNotAllowed):
            claim_pool(s, R.REVIEWER)
    for s in (S.TRIAL_FAILED, S.CUT_OFF):
        for r in R:
            with pytest.raises(WorkerNotAllowed):
                claim_pool(s, r)
