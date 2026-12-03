"""Comparer.explain(): same matching code as compare() (decisions.md #58)."""
from __future__ import annotations

import pytest
from hypothesis import given, settings, strategies as st

from corpus.core.consensus.comparers import get_comparer
from corpus.core.consensus.tests.test_comparers import (
    NAMES, _pair_strategy, params_for)

ALL = [*NAMES, "tags_jaccard"]
tags_payload = st.fixed_dictionaries({"tags": st.lists(st.sampled_from("abcde"), max_size=5)})
_PAIRS = {**{n: _pair_strategy(n) for n in NAMES}, "tags_jaccard": st.tuples(tags_payload, tags_payload)}
_PARAMS = {**params_for, "tags_jaccard": st.one_of(
    st.just({}), st.fixed_dictionaries({"jaccard_min": st.sampled_from([0.0, 0.5, 0.8, 1.0])}))}


def _items(name, payload):
    return payload.get("boxes") if name == "bbox_iou" else payload.get("segments")


@pytest.mark.parametrize("name", ALL)
@settings(max_examples=150, deadline=None)
@given(data=st.data())
def test_explain_matches_compare(name, data):
    a, b = data.draw(_PAIRS[name])
    p = data.draw(_PARAMS[name])
    c = get_comparer(name)
    score, agreed = c.compare(a, b, p)
    d = c.explain(a, b, p)
    assert (d.score, d.agreed) == (score, agreed)       # bit-identical, not approximately
    assert d.comparer == name and d.version == c.version
    # symmetric: the same picture with the sides swapped
    r = c.explain(b, a, p)
    assert (r.score, r.agreed) == (d.score, d.agreed)
    assert sorted(m.score for m in r.matched) == sorted(m.score for m in d.matched)
    assert len(r.unmatched_a) == len(d.unmatched_b) and len(r.unmatched_b) == len(d.unmatched_a)
    assert sorted((x.a_cls, x.b_cls) for x in r.class_mismatches) == \
        sorted((x.b_cls, x.a_cls) for x in d.class_mismatches)
    if name in ("bbox_iou", "segment_overlap"):
        n_a, n_b = len(_items(name, a)), len(_items(name, b))
        # every item is accounted for exactly once on each side
        assert sorted([m.a for m in d.matched] + [m.a for m in d.class_mismatches] + d.unmatched_a) \
            == list(range(n_a))
        assert sorted([m.b for m in d.matched] + [m.b for m in d.class_mismatches] + d.unmatched_b) \
            == list(range(n_b))
        thr = d.threshold
        assert all(m.ok == (m.score >= thr) for m in d.matched)
        # agreed <=> everything matched in-class and above the threshold
        assert d.agreed == (n_a == n_b and not d.class_mismatches and not d.unmatched_a
                            and not d.unmatched_b and all(m.ok for m in d.matched))


def test_bbox_indices_follow_payload_order():
    """matched/unmatched indices point into each payload's own list order."""
    a = {"boxes": [{"x": 500, "y": 500, "w": 10, "h": 10, "cls": "cow"},
                   {"x": 0, "y": 0, "w": 100, "h": 100, "cls": "cow"}]}
    b = {"boxes": [{"x": 0, "y": 0, "w": 100, "h": 100, "cls": "cow"},
                   {"x": 900, "y": 900, "w": 10, "h": 10, "cls": "calf"},
                   {"x": 500, "y": 500, "w": 10, "h": 10, "cls": "calf"}]}
    d = get_comparer("bbox_iou").explain(a, b, {})
    assert [(m.a, m.b, m.score) for m in d.matched] == [(1, 0, 1.0)]
    # a[0] (cow) overlaps b[2] (calf) exactly: a class mismatch; b[1] has no partner
    assert [(m.a, m.b, m.a_cls, m.b_cls) for m in d.class_mismatches] == [(0, 2, "cow", "calf")]
    assert d.unmatched_a == [] and d.unmatched_b == [1]
    assert d.agreed is False


def _bb(w):
    return {"boxes": [{"x": 0, "y": 0, "w": w, "h": 1, "cls": "cow"}]}


@pytest.mark.parametrize("w,agreed", [(90, True), (89.999999, False), (100, True)])
def test_bbox_threshold_is_inclusive_in_explain(w, agreed):
    c = get_comparer("bbox_iou")
    d = c.explain(_bb(100), _bb(w), {})            # IoU = w/100; the default threshold is 0.9
    assert d.agreed is agreed and c.compare(_bb(100), _bb(w), {})[1] is agreed
    assert d.matched[0].ok is agreed
    assert d.threshold == 0.9 and d.threshold_name == "iou_min"


def test_segment_threshold_exact():
    c = get_comparer("segment_overlap")
    seg = lambda e: {"segments": [{"start_ms": 0, "end_ms": e, "label": "walk"}]}   # noqa: E731
    assert c.explain(seg(100), seg(80), {}).agreed is True           # 80/100 = 0.8 = overlap_min
    assert c.explain(seg(100), seg(79), {}).agreed is False


def test_tags_threshold_and_diff():
    c = get_comparer("tags_jaccard")
    d = c.explain({"tags": ["a", "b", "c", "d"]}, {"tags": ["a", "b", "c", "d", "e"]}, {})
    assert d.agreed is True and d.score == 0.8                       # 4/5 at the 0.8 threshold
    assert d.tags.common == ["a", "b", "c", "d"] and d.tags.only_b == ["e"] and d.tags.only_a == []
    d2 = c.explain({"tags": ["a", "b", "c"]}, {"tags": ["a", "b", "c", "d", "e"]}, {})
    assert d2.agreed is False and d2.tags.only_b == ["d", "e"]


def test_classify_and_freeform():
    c = get_comparer("classify_exact")
    assert c.explain({"cls": "cow"}, {"cls": "cow"}, {}).agreed is True
    d = c.explain({"cls": "cow"}, {"cls": "calf"}, {})
    assert d.agreed is False and (d.class_mismatches[0].a_cls, d.class_mismatches[0].b_cls) == ("cow", "calf")
    f = get_comparer("freeform_exact")
    assert f.explain({"text": "Hi  there"}, {"text": "hi there"}, {}).agreed is True
    assert f.explain({"text": "a"}, {"text": "b"}, {}).agreed is False


def test_explain_on_identical_and_empty():
    c = get_comparer("bbox_iou")
    d = c.explain({"boxes": []}, {"boxes": []}, {})
    assert (d.score, d.agreed, d.matched) == (1.0, True, [])
    x = {"boxes": [{"x": 1, "y": 1, "w": 5, "h": 5, "cls": "cow"}] * 2}
    d = c.explain(x, x, {})
    assert d.agreed and sorted((m.a, m.b) for m in d.matched) == [(0, 0), (1, 1)]
