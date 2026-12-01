"""Comparer properties (Hypothesis) + worked examples."""
from __future__ import annotations

import copy

import pytest
from hypothesis import given, settings, strategies as st

from corpus.common.errors import InvalidPayload
from corpus.core.consensus.comparers import get_comparer

# Small integer grids make ties, duplicates and zero sizes likely, which is where greedy matching
# and symmetry break if they are going to.
coord = st.one_of(st.integers(0, 6).map(float), st.floats(0, 100, allow_nan=False, allow_infinity=False))
size = st.one_of(st.integers(0, 4).map(float), st.floats(0, 50, allow_nan=False, allow_infinity=False))
cls = st.sampled_from(["cow", "horse", "sheep"])

box = st.fixed_dictionaries({"x": coord, "y": coord, "w": size, "h": size, "cls": cls})
bbox_payload = st.fixed_dictionaries({"boxes": st.lists(box, max_size=5)})

seg = st.tuples(st.integers(0, 10), st.integers(0, 6), st.sampled_from(["walk", "eat"])).map(
    lambda t: {"start_ms": t[0] * 100, "end_ms": t[0] * 100 + t[1] * 100, "label": t[2]})
segment_payload = st.fixed_dictionaries({"segments": st.lists(seg, max_size=5)})

classify_payload = st.fixed_dictionaries({"cls": st.sampled_from(["a", "b", "c", "A"])})
freeform_payload = st.fixed_dictionaries(
    {"text": st.text(alphabet=st.sampled_from(list("abAB \t\n")), max_size=8)})

params_for = {
    "bbox_iou": st.one_of(st.just({}), st.fixed_dictionaries({"iou_min": st.sampled_from([0.0, 0.5, 0.9, 1.0])})),
    "segment_overlap": st.one_of(st.just({}),
                                 st.fixed_dictionaries({"overlap_min": st.sampled_from([0.0, 0.5, 0.8, 1.0])})),
    "classify_exact": st.just({}),
    "freeform_exact": st.just({}),
}
payload_for = {
    "bbox_iou": bbox_payload,
    "segment_overlap": segment_payload,
    "classify_exact": classify_payload,
    "freeform_exact": freeform_payload,
}
NAMES = list(payload_for)


def _pair_strategy(name):
    p = payload_for[name]
    # Half the time, b is a perturbation/shuffle of a (more interesting than independent draws).
    related = p.flatmap(lambda a: st.tuples(st.just(a), st.permutations(
        a.get("boxes") or a.get("segments") or []).map(
        lambda items: {**a, **({"boxes": list(items)} if "boxes" in a else
                              {"segments": list(items)} if "segments" in a else {})})))
    return st.one_of(st.tuples(p, p), related)


@pytest.mark.parametrize("name", NAMES)
def test_registered(name):
    c = get_comparer(name)
    assert c.name == name


def test_unknown_comparer():
    with pytest.raises(KeyError):
        get_comparer("nope")


@pytest.mark.parametrize("name", NAMES)
def test_properties(name):
    c = get_comparer(name)

    @settings(max_examples=400, deadline=None)
    @given(pair=_pair_strategy(name), params=params_for[name])
    def prop(pair, params):
        a, b = pair
        a0, b0 = copy.deepcopy(a), copy.deepcopy(b)
        s1, ok1 = c.compare(a, b, params)
        s2, ok2 = c.compare(b, a, params)
        # symmetry (bit-identical)
        assert (s1, ok1) == (s2, ok2)
        # range
        assert 0.0 <= s1 <= 1.0
        assert isinstance(ok1, bool)
        # determinism + purity
        assert c.compare(a, b, params) == (s1, ok1)
        assert a == a0 and b == b0
        # identical payload => agreed, score exactly 1
        assert c.compare(a, copy.deepcopy(a), params) == (1.0, True)
        # agreed implies a perfect-ish score for exact comparers
        if name in ("classify_exact", "freeform_exact"):
            assert s1 == (1.0 if ok1 else 0.0)

    prop()


# --------------------------------------------------------------------------- bbox examples

bbox = get_comparer("bbox_iou")


def B(x, y, w, h, c="cow"):
    return {"x": x, "y": y, "w": w, "h": h, "cls": c}


def test_bbox_examples():
    a = {"boxes": [B(0, 0, 10, 10), B(20, 20, 10, 10, "horse")]}
    # same boxes, different order
    assert bbox.compare(a, {"boxes": list(reversed(a["boxes"]))}, {}) == (1.0, True)
    # one box shifted by 1 px: IoU = 90/110 ~ 0.818 < 0.9 => disagree, but score high
    b = {"boxes": [B(1, 0, 10, 10), B(20, 20, 10, 10, "horse")]}
    s, ok = bbox.compare(a, b, {})
    assert not ok and s == pytest.approx((90 / 110 + 1.0) / 2)
    assert bbox.compare(a, b, {"iou_min": 0.8})[1] is True
    # class mismatch => disagree, score unaffected (cls decides agreement only)
    c = {"boxes": [B(0, 0, 10, 10, "sheep"), B(20, 20, 10, 10, "horse")]}
    assert bbox.compare(a, c, {}) == (1.0, False)
    # missing box => penalised and disagree
    d = {"boxes": [B(0, 0, 10, 10)]}
    assert bbox.compare(a, d, {}) == (0.5, False)
    # both empty
    assert bbox.compare({"boxes": []}, {"boxes": []}, {}) == (1.0, True)
    assert bbox.compare({"boxes": []}, d, {}) == (0.0, False)
    # disjoint
    assert bbox.compare(d, {"boxes": [B(50, 50, 5, 5)]}, {}) == (0.0, False)
    # zero-area identical boxes
    z = {"boxes": [B(3, 3, 0, 0)]}
    assert bbox.compare(z, copy.deepcopy(z), {}) == (1.0, True)


def test_bbox_greedy_prefers_best_iou():
    a = {"boxes": [B(0, 0, 10, 10), B(5, 0, 10, 10)]}
    b = {"boxes": [B(5, 0, 10, 10), B(0, 0, 10, 10)]}
    assert bbox.compare(a, b, {}) == (1.0, True)


@pytest.mark.parametrize("bad", [
    {}, {"boxes": None}, {"boxes": [{"x": 0}]}, {"boxes": [B(0, 0, -1, 1)]},
    {"boxes": [B(float("nan"), 0, 1, 1)]}, {"boxes": [B(0, 0, 1, 1, 7)]}, {"boxes": [B(True, 0, 1, 1)]},
    "notadict",
])
def test_bbox_invalid(bad):
    with pytest.raises(InvalidPayload):
        bbox.compare(bad, {"boxes": []}, {})


# --------------------------------------------------------------------------- others

seg_c = get_comparer("segment_overlap")


def S(s, e, l="walk"):
    return {"start_ms": s, "end_ms": e, "label": l}


def test_segment_examples():
    a = {"segments": [S(0, 1000), S(2000, 3000, "eat")]}
    assert seg_c.compare(a, {"segments": [a["segments"][1], a["segments"][0]]}, {}) == (1.0, True)
    b = {"segments": [S(0, 900), S(2000, 3000, "eat")]}
    s, ok = seg_c.compare(a, b, {})
    assert ok and s == pytest.approx((0.9 + 1.0) / 2)
    b2 = {"segments": [S(0, 700), S(2000, 3000, "eat")]}
    assert seg_c.compare(a, b2, {})[1] is False
    b3 = {"segments": [S(0, 1000, "eat"), S(2000, 3000, "eat")]}
    assert seg_c.compare(a, b3, {}) == (1.0, False)
    with pytest.raises(InvalidPayload):
        seg_c.compare({"segments": [S(10, 5)]}, a, {})


def test_classify_and_freeform():
    c = get_comparer("classify_exact")
    assert c.compare({"cls": "a"}, {"cls": "a"}, {}) == (1.0, True)
    assert c.compare({"cls": "a"}, {"cls": "A"}, {}) == (0.0, False)
    with pytest.raises(InvalidPayload):
        c.compare({}, {"cls": "a"}, {})
    f = get_comparer("freeform_exact")
    assert f.compare({"text": "  Hello\n  World "}, {"text": "hello world"}, {}) == (1.0, True)
    assert f.compare({"text": "ＨＥＬＬＯ"}, {"text": "hello"}, {}) == (1.0, True)  # NFKC
    assert f.compare({"text": "hello"}, {"text": "hell o"}, {}) == (0.0, False)
    with pytest.raises(InvalidPayload):
        f.compare({"text": 3}, {"text": "3"}, {})


# --------------------------------------------------------------------------- FINDING-204


def test_bbox_overlapping_classes_agree():
    a = {"boxes": [B(0, 0, 100, 100, "cow"), B(1.5, 0, 100, 100, "calf")]}
    b = {"boxes": [B(1, 0, 100, 100, "cow"), B(3, 0, 100, 100, "calf")]}
    c = get_comparer("bbox_iou")
    score, agreed = c.compare(a, b, {})
    assert agreed and 0.96 < score <= 1.0
    assert c.compare(b, a, {}) == (score, agreed)


def test_segment_overlapping_labels_agree():
    a = {"segments": [S(0, 1000, "graze"), S(15, 1015, "walk")]}
    b = {"segments": [S(10, 1010, "graze"), S(30, 1030, "walk")]}
    assert get_comparer("segment_overlap").compare(a, b, {})[1] is True


def test_class_count_mismatch_disagrees():
    a = {"boxes": [B(0, 0, 10, 10, "cow"), B(0, 0, 10, 10, "calf")]}
    b = {"boxes": [B(0, 0, 10, 10, "cow"), B(0, 0, 10, 10, "cow")]}
    assert get_comparer("bbox_iou").compare(a, b, {})[1] is False


@pytest.mark.parametrize("name", ["bbox_iou", "segment_overlap"])
@settings(max_examples=200, deadline=None)
@given(data=st.data(), rnd=st.randoms(use_true_random=False))
def test_item_order_never_changes_result(name, data, rnd):
    a = data.draw(payload_for[name])
    b = data.draw(payload_for[name])
    p = data.draw(params_for[name])
    key = "boxes" if name == "bbox_iou" else "segments"
    a2, b2 = {key: list(a[key])}, {key: list(b[key])}
    rnd.shuffle(a2[key])
    rnd.shuffle(b2[key])
    c = get_comparer(name)
    assert c.compare(a, b, p) == c.compare(a2, b2, p)
