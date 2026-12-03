"""errors mapping + idem.request_hash canonicalisation."""
import datetime
import uuid

import pytest

from corpus.common import errors, idem

OPENAPI_STATUS = {
    "NOT_FOUND": 404, "INVALID_STATE": 409, "LEASE_EXPIRED": 409, "LEASE_MISMATCH": 409,
    "IDEMPOTENCY_CONFLICT": 409, "WORKER_NOT_ALLOWED": 403, "TOO_MANY_LEASES": 429,
    "INVALID_PAYLOAD": 422, "UNAVAILABLE": 503,
}


def test_http_mapping_complete():
    assert set(errors.HTTP_STATUS) == set(errors.ErrorCode)
    for code, st in errors.HTTP_STATUS.items():
        assert 400 <= st < 600, code


def test_http_mapping_matches_openapi():
    for name, st in OPENAPI_STATUS.items():
        assert errors.HTTP_STATUS[errors.ErrorCode(name)] == st
    assert errors.HTTP_STATUS[errors.ErrorCode.WRONG_SHARD] == 503


def test_every_exception_class_maps_to_its_code():
    classes = {
        errors.NotFound: "NOT_FOUND", errors.InvalidState: "INVALID_STATE",
        errors.LeaseExpired: "LEASE_EXPIRED", errors.LeaseMismatch: "LEASE_MISMATCH",
        errors.IdempotencyConflict: "IDEMPOTENCY_CONFLICT", errors.WorkerNotAllowed: "WORKER_NOT_ALLOWED",
        errors.TooManyLeases: "TOO_MANY_LEASES", errors.InvalidPayload: "INVALID_PAYLOAD",
        errors.WrongShard: "WRONG_SHARD", errors.Unavailable: "UNAVAILABLE",
        errors.ClassInUse: "CLASS_IN_USE", errors.NotEnoughGold: "NOT_ENOUGH_GOLD",
    }
    assert {c for c in classes.values()} == {c.value for c in errors.ErrorCode}
    for cls, code in classes.items():
        e = cls("boom")
        assert e.code.value == code and str(e) == "boom"
        assert e.http_status == errors.HTTP_STATUS[e.code]
        assert isinstance(e, errors.CorpusError)


def test_default_message_and_explicit_code():
    assert str(errors.NotFound()) == "NOT_FOUND"
    e = errors.CorpusError("x", errors.ErrorCode.TOO_MANY_LEASES)
    assert e.http_status == 429
    assert errors.CorpusError.code == errors.ErrorCode.INVALID_STATE


def test_request_hash_key_order_independent():
    a = idem.request_hash("submit", "t1", {"a": 1, "b": {"x": [1, 2], "y": None}})
    b = idem.request_hash("submit", "t1", {"b": {"y": None, "x": [1, 2]}, "a": 1})
    assert a == b and len(a) == 64


@pytest.mark.parametrize("o2,t2,body2", [
    ("review", "t1", {"a": 1}), ("submit", "t2", {"a": 1}), ("submit", "t1", {"a": 2}),
    ("submit", "t1", {"a": 1, "b": 1}), ("submit", "t1", {"a": "1"}), ("submit", "t1", {"a": True}),
])
def test_request_hash_sensitive_to_every_part(o2, t2, body2):
    assert idem.request_hash("submit", "t1", {"a": 1}) != idem.request_hash(o2, t2, body2)


def test_request_hash_list_order_matters():
    assert idem.request_hash("s", "t", {"l": [1, 2]}) != idem.request_hash("s", "t", {"l": [2, 1]})


def test_request_hash_no_ambiguity_between_fields():
    assert idem.request_hash("ab", "c", {}) != idem.request_hash("a", "bc", {})


def test_request_hash_handles_uuid_and_datetime_via_default():
    u = uuid.uuid4()
    assert idem.request_hash("o", "t", {"u": u}) == idem.request_hash("o", "t", {"u": str(u)})
    idem.request_hash("o", "t", {"d": datetime.datetime(2020, 1, 1)})


def test_request_hash_big_int_rejected_cleanly():
    with pytest.raises((TypeError, ValueError)):
        idem.request_hash("o", "t", {"n": 2**70})
