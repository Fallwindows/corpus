"""corpus.common.ids against behavior.md section 0."""
import hashlib
import os
import random
import uuid

import pytest

from corpus.common import ids


def test_bucket_of_is_first_12_bits():
    assert ids.bucket_of("000" + "f" * 61) == 0
    assert ids.bucket_of("fff" + "0" * 61) == 4095
    assert ids.bucket_of("abc" + "0" * 61) == 0xABC


def test_bucket_of_range_and_uniformity_100k():
    rnd = random.Random(1234)
    counts = [0] * ids.N_BUCKETS
    n = 100_000
    for _ in range(n):
        h = hashlib.sha256(rnd.randbytes(16)).hexdigest()
        b = ids.bucket_of(h)
        assert 0 <= b < 4096
        counts[b] += 1
    assert sum(1 for c in counts if c) > 4000
    exp = n / 4096
    chi = sum((c - exp) ** 2 / exp for c in counts)
    assert abs(chi - 4095) < 6 * (2 * 4095) ** 0.5
    per = [sum(counts[b] for b in range(4096) if b % 4 == s) for s in range(4)]
    assert max(per) - min(per) < 0.03 * n


@pytest.mark.parametrize("bad", ["", "abc", "a" * 63, "a" * 65])
def test_bucket_of_rejects_wrong_length(bad):
    with pytest.raises(ValueError):
        ids.bucket_of(bad)


def test_bucket_of_rejects_non_hex():
    with pytest.raises(ValueError):
        ids.bucket_of("zzz" + "0" * 61)


@pytest.mark.parametrize("prefix", ["-01", "+01", "0x1", " 01", "0_1"])
def test_bucket_of_never_returns_noncanonical(prefix):
    h = prefix + "0" * 61
    try:
        b = ids.bucket_of(h)
    except ValueError:
        return
    assert 0 <= b < 4096 and prefix == f"{b:03x}"


def test_task_ref_roundtrip_and_shape():
    rnd = random.Random(7)
    for _ in range(500):
        b, t = rnd.randrange(4096), uuid.UUID(int=rnd.getrandbits(128))
        ref = ids.task_ref(b, t)
        assert len(ref) == 36 and ref[0] == "t"
        assert ref == f"t{b:03x}{t.hex}"
        assert ids.parse_task_ref(ref) == (b, t)


def test_dispute_ref_roundtrip():
    t = uuid.uuid4()
    ref = ids.dispute_ref(4095, t)
    assert ref.startswith("dfff") and len(ref) == 36
    assert ids.parse_dispute_ref(ref) == (4095, t)


def test_prefix_not_interchangeable():
    t = uuid.uuid4()
    with pytest.raises(ValueError):
        ids.parse_task_ref(ids.dispute_ref(1, t))
    with pytest.raises(ValueError):
        ids.parse_dispute_ref(ids.task_ref(1, t))


@pytest.mark.parametrize("b", [-1, 4096, 10**6])
def test_ref_rejects_out_of_range_bucket(b):
    with pytest.raises(ValueError):
        ids.task_ref(b, uuid.uuid4())
    with pytest.raises(ValueError):
        ids.dispute_ref(b, uuid.uuid4())


@pytest.mark.parametrize("bad", [
    "", "t", "t" + "0" * 34, "t" + "0" * 36, "x" + "0" * 35, "tzzz" + "0" * 32,
    "t000" + "g" * 32, "T000" + "0" * 32,
])
def test_parse_rejects_bad_refs(bad):
    with pytest.raises(ValueError):
        ids.parse_task_ref(bad)


@pytest.mark.parametrize("bucket_field", ["-01", "+01", "0x1", " 01", "0_1"])
def test_parse_rejects_noncanonical_bucket_field(bucket_field):
    with pytest.raises(ValueError):
        ids.parse_task_ref("t" + bucket_field + "a" * 32)


def test_parse_rejects_uppercase_ref():
    with pytest.raises(ValueError):
        ids.parse_task_ref("t00A" + "ABCDEF" * 5 + "AB")


def test_unit_hash_deterministic_uniform():
    assert ids.unit_hash(b"x") == ids.unit_hash(b"x")
    assert ids.unit_hash(b"x") != ids.unit_hash(b"y")
    assert ids.unit_hash(b"abc") == int(hashlib.sha256(b"abc").hexdigest()[:8], 16) / 2**32
    vals = [ids.unit_hash(os.urandom(16)) for _ in range(20000)]
    assert all(0.0 <= v < 1.0 for v in vals)
    assert abs(sum(vals) / len(vals) - 0.5) < 0.02
    assert abs(sum(v < 0.1 for v in vals) / len(vals) - 0.1) < 0.015


def test_sampling_matches_behavior_formula():
    """behavior.md 4.6: u = sha256(label_id.bytes)[:8]/2**32; u2 uses label_id.bytes + b'spot'."""
    lid = uuid.uuid4()
    assert ids.unit_hash(lid.bytes) == int(hashlib.sha256(lid.bytes).hexdigest()[:8], 16) / 2**32
    assert ids.unit_hash(lid.bytes + b"spot") == \
        int(hashlib.sha256(lid.bytes + b"spot").hexdigest()[:8], 16) / 2**32
