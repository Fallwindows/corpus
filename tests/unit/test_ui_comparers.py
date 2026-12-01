"""Comparers vs interfaces.Comparer + behavior.md 4/12 (defaults iou_min 0.9, overlap_min 0.8)."""
import random

import pytest

from corpus.common.errors import InvalidPayload
from corpus.contracts.interfaces import Comparer
from corpus.core.consensus.comparers import get_comparer


def box(x, y, w, h, cls="cow"):
    return {"x": x, "y": y, "w": w, "h": h, "cls": cls}


def bb(*boxes):
    return {"boxes": list(boxes)}


def seg(s, e, label="graze"):
    return {"start_ms": s, "end_ms": e, "label": label}


def sg(*segs):
    return {"segments": list(segs)}


BBOX = get_comparer("bbox_iou")
CLS = get_comparer("classify_exact")
SEGC = get_comparer("segment_overlap")
FREE = get_comparer("freeform_exact")


def test_registry_and_protocol():
    for n in ("bbox_iou", "classify_exact", "segment_overlap", "freeform_exact"):
        c = get_comparer(n)
        assert isinstance(c, Comparer) and c.name == n
    with pytest.raises(KeyError):
        get_comparer("nope")


# ------------------------------------------------------------------ bbox
def test_bbox_identical_and_empty():
    assert BBOX.compare(bb(box(0, 0, 10, 10)), bb(box(0, 0, 10, 10)), {}) == (1.0, True)
    assert BBOX.compare(bb(), bb(), {}) == (1.0, True)


def test_bbox_one_empty_other_not():
    s, ok = BBOX.compare(bb(), bb(box(0, 0, 10, 10)), {})
    assert (s, ok) == (0.0, False)


def test_bbox_iou_threshold_boundary_default_09():
    a = bb(box(0, 0, 10, 10))
    # IoU exactly 0.9: second box 10 x 9 inside the first -> 90/100
    exact = bb(box(0, 0, 10, 9))
    s, ok = BBOX.compare(a, exact, {})
    assert s == pytest.approx(0.9) and ok is True
    s, ok = BBOX.compare(a, bb(box(0, 0, 10, 8.9)), {})
    assert s == pytest.approx(0.89) and ok is False
    assert BBOX.compare(a, bb(box(0, 0, 10, 8.9)), {"iou_min": 0.8})[1] is True


def test_bbox_class_mismatch_disagrees_even_with_perfect_overlap():
    s, ok = BBOX.compare(bb(box(0, 0, 10, 10, "cow")), bb(box(0, 0, 10, 10, "horse")), {})
    assert ok is False


def test_bbox_disjoint_and_touching_edges():
    s, ok = BBOX.compare(bb(box(0, 0, 10, 10)), bb(box(10, 0, 10, 10)), {})
    assert (s, ok) == (0.0, False)
    assert BBOX.compare(bb(box(0, 0, 1, 1)), bb(box(100, 100, 1, 1)), {}) == (0.0, False)


def test_bbox_count_mismatch_disagrees():
    two = bb(box(0, 0, 10, 10), box(50, 50, 10, 10))
    one = bb(box(0, 0, 10, 10))
    s, ok = BBOX.compare(two, one, {})
    assert ok is False and s == pytest.approx(0.5)


def test_bbox_order_independent():
    a = bb(box(0, 0, 10, 10), box(50, 50, 10, 10, "calf"))
    b = bb(box(50, 50, 10, 10, "calf"), box(0, 0, 10, 10))
    assert BBOX.compare(a, b, {}) == (1.0, True)


def test_bbox_zero_area_identical_boxes_and_contained():
    z = bb(box(5, 5, 0, 0))
    assert BBOX.compare(z, z, {}) == (1.0, True)
    assert BBOX.compare(bb(box(0, 0, 10, 10)), bb(box(2, 2, 2, 2)), {})[1] is False


def test_bbox_tiny_and_huge_coordinates_finite_in_range():
    s, ok = BBOX.compare(bb(box(1e-9, 1e-9, 1e-9, 1e-9)), bb(box(1e-9, 1e-9, 2e-9, 2e-9)), {})
    assert 0.0 <= s <= 1.0
    s, _ = BBOX.compare(bb(box(0, 0, 1e6, 1e6)), bb(box(1, 1, 1e6, 1e6)), {})
    assert 0.0 <= s <= 1.0


def test_bbox_threshold_param_edge_values():
    a, b = bb(box(0, 0, 10, 10)), bb(box(0, 0, 10, 5))
    assert BBOX.compare(a, b, {"iou_min": 0.0})[1] is True
    assert BBOX.compare(a, b, {"iou_min": 1.0})[1] is False
    with pytest.raises(InvalidPayload):
        BBOX.compare(a, b, {"iou_min": float("nan")})
    with pytest.raises(InvalidPayload):
        BBOX.compare(a, b, {"iou_min": "high"})


@pytest.mark.parametrize("bad", [
    {}, {"boxes": 1}, {"boxes": [1]}, {"boxes": [{"x": 1}]}, {"boxes": [box(0, 0, -1, 1)]},
    {"boxes": [{**box(0, 0, 1, 1), "x": "a"}]}, {"boxes": [{**box(0, 0, 1, 1), "x": True}]},
    {"boxes": [{**box(0, 0, 1, 1), "cls": 1}]}, {"boxes": [{**box(0, 0, 1, 1), "w": float("nan")}]},
])
def test_bbox_malformed_raises_invalid_payload_not_keyerror(bad):
    with pytest.raises(InvalidPayload):
        BBOX.compare(bad, bb(box(0, 0, 1, 1)), {})
    with pytest.raises(InvalidPayload):
        BBOX.compare(bb(box(0, 0, 1, 1)), bad, {})


def test_bbox_symmetry_and_determinism_random():
    rnd = random.Random(5)

    def rb():
        return bb(*[box(rnd.uniform(0, 50), rnd.uniform(0, 50), rnd.uniform(1, 30), rnd.uniform(1, 30),
                        rnd.choice(["a", "b"])) for _ in range(rnd.randint(0, 5))])
    for _ in range(300):
        a, b = rb(), rb()
        r = BBOX.compare(a, b, {})
        assert r == BBOX.compare(b, a, {}) == BBOX.compare(a, b, {})
        assert 0.0 <= r[0] <= 1.0
        if r[1]:
            assert r[0] > 0


def test_bbox_does_not_mutate_inputs():
    a = bb(box(3, 3, 5, 5), box(0, 0, 1, 1))
    snap = repr(a)
    BBOX.compare(a, bb(box(0, 0, 1, 1)), {})
    assert repr(a) == snap


# ------------------------------------------------------------------ classify
def test_classify():
    assert CLS.compare({"cls": "a"}, {"cls": "a"}, {}) == (1.0, True)
    assert CLS.compare({"cls": "a"}, {"cls": "b"}, {}) == (0.0, False)
    assert CLS.compare({"cls": "a"}, {"cls": "A"}, {}) == (0.0, False)   # exact, case sensitive
    for bad in ({}, {"cls": 1}, {"cls": None}):
        with pytest.raises(InvalidPayload):
            CLS.compare(bad, {"cls": "a"}, {})
    with pytest.raises(InvalidPayload):
        CLS.compare([], {"cls": "a"}, {})


# ------------------------------------------------------------------ segment
def test_segment_identical_empty_and_default_threshold():
    assert SEGC.compare(sg(), sg(), {}) == (1.0, True)
    assert SEGC.compare(sg(seg(0, 1000)), sg(seg(0, 1000)), {}) == (1.0, True)
    # overlap 800/1000 = 0.8 exactly -> agree
    s, ok = SEGC.compare(sg(seg(0, 1000)), sg(seg(0, 800)), {})
    assert s == pytest.approx(0.8) and ok is True
    s, ok = SEGC.compare(sg(seg(0, 1000)), sg(seg(0, 799)), {})
    assert ok is False
    assert SEGC.compare(sg(seg(0, 1000)), sg(seg(0, 799)), {"overlap_min": 0.5})[1] is True


def test_segment_label_mismatch_disjoint_and_adjacent():
    assert SEGC.compare(sg(seg(0, 10, "a")), sg(seg(0, 10, "b")), {})[1] is False
    assert SEGC.compare(sg(seg(0, 10)), sg(seg(10, 20)), {}) == (0.0, False)
    assert SEGC.compare(sg(seg(0, 10)), sg(), {}) == (0.0, False)


def test_segment_order_independent_symmetric_and_zero_length():
    a = sg(seg(0, 100), seg(200, 300, "run"))
    b = sg(seg(200, 300, "run"), seg(0, 100))
    assert SEGC.compare(a, b, {}) == (1.0, True)
    z = sg(seg(5, 5))
    assert SEGC.compare(z, z, {}) == (1.0, True)
    assert SEGC.compare(a, sg(seg(0, 90)), {}) == SEGC.compare(sg(seg(0, 90)), a, {})


@pytest.mark.parametrize("bad", [
    {}, {"segments": 3}, {"segments": [seg(10, 5)]}, {"segments": [{"start_ms": 0, "end_ms": 5}]},
    {"segments": [{**seg(0, 5), "start_ms": "0"}]}, {"segments": ["x"]},
])
def test_segment_malformed(bad):
    with pytest.raises(InvalidPayload):
        SEGC.compare(bad, sg(seg(0, 1)), {})


# ------------------------------------------------------------------ freeform
def test_freeform_normalisation():
    assert FREE.compare({"text": "Hello  World"}, {"text": " hello world\n"}, {}) == (1.0, True)
    assert FREE.compare({"text": "ﬁne"}, {"text": "FINE"}, {}) == (1.0, True)     # NFKC + casefold
    assert FREE.compare({"text": "a"}, {"text": "b"}, {}) == (0.0, False)
    assert FREE.compare({"text": ""}, {"text": "  "}, {}) == (1.0, True)
    for bad in ({}, {"text": 1}):
        with pytest.raises(InvalidPayload):
            FREE.compare(bad, {"text": "a"}, {})
