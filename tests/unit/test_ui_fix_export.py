"""Pure units for UI stage step 5: fix severity thresholds (decisions.md #52), the single-choice
rule (#47) and the export rule (#56)."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from corpus.common.errors import InvalidPayload
from corpus.contracts.interfaces import ProjectClass, ProjectConfig
from corpus.core.review.export_rule import CorrectionFact, pick_export
from corpus.core.review.fix import score_fix

TAGS = [ProjectClass(id=c, label_en=c, label_es=c, color="#000000") for c in "abcdefghij"]


def proj(schema_id, version, comparer, **kw):
    return ProjectConfig(project_id=uuid.uuid4(), name="p", schema_id=schema_id,
                         schema_version=version, comparer=comparer, **kw)


TAGS2 = proj("classify", 2, "tags_jaccard", multi_label=True, classes=TAGS)
BBOX = proj("bbox", 1, "bbox_iou")
SEG = proj("segment", 1, "segment_overlap")


@pytest.mark.parametrize("orig,fixed,want", [
    ("abcde", "abcd", "minor"),          # 4/5 = 0.8 = jaccard_min
    ("abcde", "abcdef", "minor"),        # 5/6
    ("abcde", "abc", "major"),           # 3/5
    ("abcde", "abcdf", "major"),         # 4/6
    ("abcdefghij", "abcdefgh", "minor"),  # 8/10
    ("abcdefghij", "abcdefg", "major"),  # 7/10
    ("a", "a", "minor"),
    ("a", "b", "major"),
])
def test_classify2_threshold(orig, fixed, want):
    sev, score = score_fix(TAGS2, {"tags": list(orig)}, {"tags": list(fixed)})
    assert sev == want
    assert (score >= 0.8) == (want == "minor")


def test_classify2_threshold_is_per_project():
    p = TAGS2.model_copy(update={"comparer_params": {"jaccard_min": 0.6}})
    assert score_fix(p, {"tags": list("abcde")}, {"tags": list("abc")})[0] == "minor"


def test_bbox_threshold_exact():
    o = {"boxes": [{"x": 0, "y": 0, "w": 10, "h": 10, "cls": "c"}]}
    at = {"boxes": [{"x": 0, "y": 0, "w": 9, "h": 10, "cls": "c"}]}
    below = {"boxes": [{"x": 0, "y": 0, "w": 8.99, "h": 10, "cls": "c"}]}
    assert score_fix(BBOX, o, at)[0] == "minor" and score_fix(BBOX, o, below)[0] == "major"
    assert score_fix(BBOX, o, o) == ("minor", 1.0)


def test_segment_threshold():
    o = {"segments": [{"start_ms": 0, "end_ms": 1000, "label": "g"}]}
    assert score_fix(SEG, o, {"segments": [{"start_ms": 0, "end_ms": 800, "label": "g"}]})[0] == "minor"
    assert score_fix(SEG, o, {"segments": [{"start_ms": 0, "end_ms": 790, "label": "g"}]})[0] == "major"


def test_fix_validation_and_single_choice():
    with pytest.raises(InvalidPayload, match="no fix"):
        score_fix(proj("classify", 1, "classify_exact"), {"cls": "a"}, {"cls": "b"})
    with pytest.raises(InvalidPayload):
        score_fix(TAGS2, {"tags": ["a"]}, {"tags": ["zz"]})          # not a project class
    with pytest.raises(InvalidPayload):
        score_fix(BBOX, {"boxes": []}, {"tags": ["a"]})                # wrong schema
    with pytest.raises(InvalidPayload):
        score_fix(BBOX, {"boxes": []}, "not an object")
    single = proj("classify", 2, "tags_jaccard", multi_label=False, classes=TAGS)
    with pytest.raises(InvalidPayload, match="single-choice"):
        score_fix(single, {"tags": ["a"]}, {"tags": ["a", "b"]})


# --------------------------------------------------------------------------- export rule

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)
L = uuid.uuid4()
ORIG = {"text": "orig"}


def fact(payload, applied, dt=0):
    return CorrectionFact(uuid.uuid4(), payload, T0 + timedelta(seconds=dt), applied)


def test_export_rule():
    assert pick_export("disputed", L, ORIG, False, []) is None
    assert pick_export("rejected", L, ORIG, False, [fact({"x": 1}, True)]) is None
    p = pick_export("approved", L, ORIG, False, [])
    assert (p.source, p.payload, p.label_id, p.correction_id) == ("original", ORIG, L, None)
    assert pick_export("approved", L, ORIG, True, []) is None              # excluded original
    # an overruled correction ("keep original") is not applied
    assert pick_export("approved", L, ORIG, False, [fact({"x": 1}, False)]).source == "original"
    # an applied correction wins even over an excluded original
    c = fact({"x": 2}, True)
    p = pick_export("approved", L, ORIG, True, [c])
    assert (p.source, p.payload, p.correction_id) == ("correction", {"x": 2}, c.correction_id)
    # the latest applied correction wins; unapplied later ones are ignored
    old, new, later_unapplied = fact({"v": 1}, True, 1), fact({"v": 2}, True, 2), fact({"v": 3}, False, 3)
    assert pick_export("approved", L, ORIG, False, [new, later_unapplied, old]).payload == {"v": 2}
