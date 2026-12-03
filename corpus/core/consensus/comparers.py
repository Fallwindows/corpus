"""Comparer registry and the v0 comparers (behavior.md §4 step 6, §12).

The function signature `get_comparer(name) -> Comparer` is FROZEN (core/tasks calls it inside the
submit transaction for double-label and gold scoring).

Every comparer is pure, deterministic and symmetric: `compare(a, b, p) == compare(b, a, p)` exactly
(bit-identical floats), with the score in [0, 1]. Symmetry is guaranteed structurally: both payloads
are canonicalised (items sorted by a total order), the PAIR is ordered by canonical form, and the
computation runs once on that ordered pair. Identical payloads short-circuit to (1.0, True).

Payload shapes (defined by corpus/core/tasks/schemas.py; assumed here, see handoff):
  bbox     {"boxes": [{"x": float, "y": float, "w": float, "h": float, "cls": str}, ...]}
  classify {"cls": str}                 (classify@1, classify_exact)
  classify {"tags": [str, ...]}         (classify@2, tags_jaccard)
  segment  {"segments": [{"start_ms": int, "end_ms": int, "label": str}, ...]}
  freeform {"text": str}

Params are merged over `DEFAULT_COMPARER_PARAMS[name]`, so `{}` (the projects-table default) works.
Malformed payloads raise `InvalidPayload` (422), never KeyError/TypeError.
"""
from __future__ import annotations

import math
import unicodedata
from typing import Any, Callable, Sequence

from corpus.common.config import DEFAULT_COMPARER_PARAMS
from corpus.common.errors import InvalidPayload
from corpus.contracts.interfaces import ClassMismatch, Comparer, MatchDetail, MatchPair, TagDiff

# --------------------------------------------------------------------------- helpers


def _params(name: str, params: dict[str, Any] | None) -> dict[str, Any]:
    merged = dict(DEFAULT_COMPARER_PARAMS.get(name, {}))
    if params:
        merged.update(params)
    return merged


def _threshold(p: dict[str, Any], key: str) -> float:
    try:
        v = float(p[key])
    except (KeyError, TypeError, ValueError) as e:
        raise InvalidPayload(f"comparer param {key!r} missing or not a number") from e
    if not math.isfinite(v):
        raise InvalidPayload(f"comparer param {key!r} must be finite")
    return v


def _num(item: dict[str, Any], key: str, what: str) -> float:
    try:
        v = item[key]
    except (KeyError, TypeError) as e:
        raise InvalidPayload(f"{what}: missing {key!r}") from e
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise InvalidPayload(f"{what}: {key!r} must be a number")
    v = float(v)
    if not math.isfinite(v):
        raise InvalidPayload(f"{what}: {key!r} must be finite")
    return v


def _str(item: dict[str, Any], key: str, what: str) -> str:
    try:
        v = item[key]
    except (KeyError, TypeError) as e:
        raise InvalidPayload(f"{what}: missing {key!r}") from e
    if not isinstance(v, str):
        raise InvalidPayload(f"{what}: {key!r} must be a string")
    return v


def _list(payload: Any, key: str, what: str) -> list[Any]:
    if not isinstance(payload, dict):
        raise InvalidPayload(f"{what}: payload must be an object")
    v = payload.get(key)
    if not isinstance(v, list):
        raise InvalidPayload(f"{what}: {key!r} must be a list")
    return v


def _clamp01(x: float) -> float:
    return 0.0 if x <= 0.0 else 1.0 if x >= 1.0 else x


def _greedy_match(a: Sequence[Any], b: Sequence[Any],
                  sim: Callable[[Any, Any], float]) -> list[tuple[int, int, float]]:
    """Greedy one-to-one matching by descending similarity (ties by index). Pairs with sim <= 0 are
    never matched. Inputs must already be canonically ordered so ties are deterministic."""
    cands = []
    for i, x in enumerate(a):
        for j, y in enumerate(b):
            s = sim(x, y)
            if s > 0.0:
                cands.append((-s, i, j, s))
    cands.sort()
    used_a: set[int] = set()
    used_b: set[int] = set()
    out: list[tuple[int, int, float]] = []
    for _, i, j, s in cands:
        if i in used_a or j in used_b:
            continue
        used_a.add(i)
        used_b.add(j)
        out.append((i, j, s))
    return out


class _Matched:
    """Result of the shared matching core, over CANONICAL indices of the (lo, hi) ordered pair."""
    __slots__ = ("score", "agreed", "same", "cross", "un_lo", "un_hi")

    def __init__(self, score: float, agreed: bool, same: list[tuple[int, int, float]],
                 cross: list[tuple[int, int, float]], un_lo: list[int], un_hi: list[int]):
        self.score, self.agreed, self.same, self.cross = score, agreed, same, cross
        self.un_lo, self.un_hi = un_lo, un_hi


def _matched_core(a: list[tuple], b: list[tuple], sim: Callable[[tuple, tuple], float],
                  label_of: Callable[[tuple], str], min_sim: float) -> _Matched:
    """Shared core for bbox/segment, used by BOTH compare() and explain() (so the picture never
    disagrees with the score). `a`, `b` are canonical sorted tuples; the caller has ordered the
    pair. score = sum(matched sim) / max(n_a, n_b) (unmatched items count 0); agreed iff equal count,
    every item matched, every matched pair sim >= min_sim; items are matched within the same label only."""
    if a == b:
        return _Matched(1.0, True, [(i, i, 1.0) for i in range(len(a))], [], [], [])
    n = max(len(a), len(b))
    if n == 0:  # unreachable (a == b above), kept for clarity
        return _Matched(1.0, True, [], [], [], [])
    # Match within each class only (a cross-class overlap must never steal a same-class match).
    # Groups are visited in sorted label order; indices stay canonical, so the result is
    # independent of input item order.
    groups_a: dict[str, list[int]] = {}
    groups_b: dict[str, list[int]] = {}
    for i, x in enumerate(a):
        groups_a.setdefault(label_of(x), []).append(i)
    for j, y in enumerate(b):
        groups_b.setdefault(label_of(y), []).append(j)
    matches: list[tuple[int, int, float]] = []
    same_count = True
    for lab in sorted(groups_a.keys() | groups_b.keys()):
        ia, ib = groups_a.get(lab, []), groups_b.get(lab, [])
        if len(ia) != len(ib):
            same_count = False
        for i, j, s in _greedy_match([a[k] for k in ia], [b[k] for k in ib], sim):
            matches.append((ia[i], ib[j], s))
    same = list(matches)
    n_same = len(same)
    # Leftover items are paired across classes for the SCORE only (cls decides agreement, not score).
    used_a = {i for i, _, _ in matches}
    used_b = {j for _, j, _ in matches}
    ra = [i for i in range(len(a)) if i not in used_a]
    rb = [j for j in range(len(b)) if j not in used_b]
    cross = [(ra[i], rb[j], s) for i, j, s in _greedy_match([a[k] for k in ra], [b[k] for k in rb], sim)]
    matches.extend(cross)
    score = _clamp01(math.fsum(sorted(s for _, _, s in matches)) / n)
    agreed = (same_count and len(a) == len(b) and n_same == len(a)
              and all(s >= min_sim for _, _, s in matches[:n_same]))
    ca, cb = {i for i, _, _ in cross}, {j for _, j, _ in cross}
    un_lo = [i for i in ra if i not in ca]
    un_hi = [j for j in rb if j not in cb]
    return _Matched(score, agreed, same, cross, un_lo, un_hi)


def _matched_compare(a: list[tuple], b: list[tuple], sim: Callable[[tuple, tuple], float],
                     label_of: Callable[[tuple], str], min_sim: float) -> tuple[float, bool]:
    m = _matched_core(a, b, sim, label_of, min_sim)
    return m.score, m.agreed


def _canonical(items: list[Any], conv: Callable[[Any], tuple]) -> tuple[list[tuple], list[int]]:
    """(canonical sorted tuples, original index of each)."""
    tup = [conv(x) for x in items]
    order = sorted(range(len(tup)), key=lambda i: tup[i])
    return [tup[i] for i in order], order


def _explain_matched(name: str, version: int, kind: str, thr_name: str, min_sim: float,
                     a_items: list[Any], b_items: list[Any], conv: Callable[[Any], tuple],
                     sim: Callable[[tuple, tuple], float], label_of: Callable[[tuple], str]) -> MatchDetail:
    ca, oa = _canonical(a_items, conv)
    cb, ob = _canonical(b_items, conv)
    swapped = not ca <= cb
    (lo, olo), (hi, ohi) = (((ca, oa), (cb, ob)) if not swapped else ((cb, ob), (ca, oa)))
    m = _matched_core(lo, hi, sim, label_of, min_sim)

    def to_ab(i: int, j: int) -> tuple[int, int]:       # canonical (lo, hi) -> original (a, b)
        ia, ib = olo[i], ohi[j]
        return (ib, ia) if swapped else (ia, ib)

    matched = []
    for i, j, s in sorted(m.same, key=lambda t: (-t[2], t[0], t[1])):
        x, y = to_ab(i, j)
        matched.append(MatchPair(a=x, b=y, score=s, ok=s >= min_sim))
    mism = []
    for i, j, s in sorted(m.cross, key=lambda t: (-t[2], t[0], t[1])):
        x, y = to_ab(i, j)
        src_a, src_b = (hi[j], lo[i]) if swapped else (lo[i], hi[j])
        mism.append(ClassMismatch(a=x, b=y, a_cls=label_of(src_a), b_cls=label_of(src_b), score=s))
    ua, ub = (m.un_hi, m.un_lo) if swapped else (m.un_lo, m.un_hi)
    oua, oub = (ohi, olo) if swapped else (olo, ohi)
    return MatchDetail(comparer=name, version=version, kind=kind, score=m.score, agreed=m.agreed,
                       threshold=min_sim, threshold_name=thr_name, matched=matched,
                       class_mismatches=mism, unmatched_a=sorted(oua[i] for i in ua),
                       unmatched_b=sorted(oub[j] for j in ub))


# --------------------------------------------------------------------------- bbox_iou


def _box(item: Any) -> tuple[float, float, float, float, str]:
    what = "bbox box"
    if not isinstance(item, dict):
        raise InvalidPayload(f"{what}: must be an object")
    x, y = _num(item, "x", what), _num(item, "y", what)
    w, h = _num(item, "w", what), _num(item, "h", what)
    if w < 0 or h < 0:
        raise InvalidPayload(f"{what}: w and h must be >= 0")
    return (x, y, w, h, _str(item, "cls", what))


def _iou(p: tuple, q: tuple) -> float:
    if p[:4] == q[:4]:
        return 1.0  # also defines identical zero-area boxes as a perfect match
    px1, py1, px2, py2 = p[0], p[1], p[0] + p[2], p[1] + p[3]
    qx1, qy1, qx2, qy2 = q[0], q[1], q[0] + q[2], q[1] + q[3]
    iw = min(px2, qx2) - max(px1, qx1)
    ih = min(py2, qy2) - max(py1, qy1)
    if iw <= 0.0 or ih <= 0.0:
        return 0.0
    inter = iw * ih
    # Areas from the same edges as the intersection (consistent rounding).
    union = (px2 - px1) * (py2 - py1) + (qx2 - qx1) * (qy2 - qy1) - inter
    if union <= 0.0 or not math.isfinite(union):
        return 0.0
    return _clamp01(inter / union)


class BBoxIoU:
    name = "bbox_iou"
    version = 2

    def compare(self, a: dict[str, Any], b: dict[str, Any], params: dict[str, Any]) -> tuple[float, bool]:
        p = _params(self.name, params)
        iou_min = _threshold(p, "iou_min")
        ca = sorted(_box(x) for x in _list(a, "boxes", "bbox"))
        cb = sorted(_box(x) for x in _list(b, "boxes", "bbox"))
        lo, hi = (ca, cb) if ca <= cb else (cb, ca)
        return _matched_compare(lo, hi, _iou, lambda t: t[4], iou_min)

    def explain(self, a: dict[str, Any], b: dict[str, Any], params: dict[str, Any]) -> MatchDetail:
        p = _params(self.name, params)
        iou_min = _threshold(p, "iou_min")
        return _explain_matched(self.name, self.version, "boxes", "iou_min", iou_min,
                                _list(a, "boxes", "bbox"), _list(b, "boxes", "bbox"), _box, _iou,
                                lambda t: t[4])


# --------------------------------------------------------------------------- segment_overlap


def _segment(item: Any) -> tuple[float, float, str]:
    what = "segment"
    if not isinstance(item, dict):
        raise InvalidPayload(f"{what}: must be an object")
    s, e = _num(item, "start_ms", what), _num(item, "end_ms", what)
    if e < s:
        raise InvalidPayload(f"{what}: end_ms must be >= start_ms")
    return (s, e, _str(item, "label", what))


def _tiou(p: tuple, q: tuple) -> float:
    """Temporal overlap ratio = |intersection| / |union| of the two intervals."""
    if p[:2] == q[:2]:
        return 1.0
    inter = min(p[1], q[1]) - max(p[0], q[0])
    if inter <= 0.0:
        return 0.0
    union = max(p[1], q[1]) - min(p[0], q[0])
    if union <= 0.0:
        return 0.0
    return _clamp01(inter / union)


class SegmentOverlap:
    name = "segment_overlap"
    version = 2

    def compare(self, a: dict[str, Any], b: dict[str, Any], params: dict[str, Any]) -> tuple[float, bool]:
        p = _params(self.name, params)
        overlap_min = _threshold(p, "overlap_min")
        ca = sorted(_segment(x) for x in _list(a, "segments", "segment"))
        cb = sorted(_segment(x) for x in _list(b, "segments", "segment"))
        lo, hi = (ca, cb) if ca <= cb else (cb, ca)
        return _matched_compare(lo, hi, _tiou, lambda t: t[2], overlap_min)

    def explain(self, a: dict[str, Any], b: dict[str, Any], params: dict[str, Any]) -> MatchDetail:
        p = _params(self.name, params)
        overlap_min = _threshold(p, "overlap_min")
        return _explain_matched(self.name, self.version, "segments", "overlap_min", overlap_min,
                                _list(a, "segments", "segment"), _list(b, "segments", "segment"),
                                _segment, _tiou, lambda t: t[2])


# --------------------------------------------------------------------------- classify / freeform


class ClassifyExact:
    name = "classify_exact"
    version = 1

    def compare(self, a: dict[str, Any], b: dict[str, Any], params: dict[str, Any]) -> tuple[float, bool]:
        for x in (a, b):
            if not isinstance(x, dict):
                raise InvalidPayload("classify: payload must be an object")
        same = _str(a, "cls", "classify") == _str(b, "cls", "classify")
        return (1.0 if same else 0.0), same

    def explain(self, a: dict[str, Any], b: dict[str, Any], params: dict[str, Any]) -> MatchDetail:
        score, same = self.compare(a, b, params)
        ca, cb = a["cls"], b["cls"]
        if same:
            return MatchDetail(comparer=self.name, version=self.version, kind="class", score=score,
                               agreed=True, matched=[MatchPair(a=0, b=0, score=1.0, ok=True)])
        return MatchDetail(comparer=self.name, version=self.version, kind="class", score=score,
                           agreed=False,
                           class_mismatches=[ClassMismatch(a=0, b=0, a_cls=ca, b_cls=cb, score=0.0)])


def _tags(payload: Any) -> frozenset[str]:
    what = "classify@2"
    tags = _list(payload, "tags", what)
    for t in tags:
        if not isinstance(t, str):
            raise InvalidPayload(f"{what}: every tag must be a string")
    return frozenset(tags)


class TagsJaccard:
    """classify@2 multi-tag agreement (decisions.md #48): score = |A ∩ B| / |A ∪ B| over the two tag
    SETS (order and duplicates ignored); agreed iff score >= jaccard_min (default 0.8). Symmetric by
    construction (set intersection/union are), the division is a single correctly rounded float op,
    so a ratio that equals the threshold as a decimal (4/5 vs 0.8) compares equal. Two empty sets
    (not a valid classify@2 payload) count as identical."""
    name = "tags_jaccard"
    version = 1

    def compare(self, a: dict[str, Any], b: dict[str, Any], params: dict[str, Any]) -> tuple[float, bool]:
        p = _params(self.name, params)
        jmin = _threshold(p, "jaccard_min")
        ta, tb = _tags(a), _tags(b)
        union = len(ta | tb)
        score = 1.0 if union == 0 else len(ta & tb) / union
        return score, score >= jmin

    def explain(self, a: dict[str, Any], b: dict[str, Any], params: dict[str, Any]) -> MatchDetail:
        p = _params(self.name, params)
        jmin = _threshold(p, "jaccard_min")
        ta, tb = _tags(a), _tags(b)
        score, agreed = self.compare(a, b, params)
        return MatchDetail(comparer=self.name, version=self.version, kind="tags", score=score,
                           agreed=agreed, threshold=jmin, threshold_name="jaccard_min",
                           tags=TagDiff(common=sorted(ta & tb), only_a=sorted(ta - tb),
                                        only_b=sorted(tb - ta)))


def normalise_text(s: str) -> str:
    """NFKC, case-folded, whitespace runs collapsed to one space, trimmed."""
    return " ".join(unicodedata.normalize("NFKC", s).casefold().split())


class FreeformExact:
    name = "freeform_exact"
    version = 1

    def compare(self, a: dict[str, Any], b: dict[str, Any], params: dict[str, Any]) -> tuple[float, bool]:
        for x in (a, b):
            if not isinstance(x, dict):
                raise InvalidPayload("freeform: payload must be an object")
        same = normalise_text(_str(a, "text", "freeform")) == normalise_text(_str(b, "text", "freeform"))
        return (1.0 if same else 0.0), same

    def explain(self, a: dict[str, Any], b: dict[str, Any], params: dict[str, Any]) -> MatchDetail:
        score, same = self.compare(a, b, params)
        return MatchDetail(comparer=self.name, version=self.version, kind="text", score=score,
                           agreed=same)


# --------------------------------------------------------------------------- registry

_REGISTRY: dict[str, Comparer] = {}


def get_comparer(name: str) -> Comparer:
    try:
        return _REGISTRY[name]
    except KeyError as e:
        raise KeyError(f"unknown comparer {name!r}") from e


def register(c: Comparer) -> None:
    _REGISTRY[c.name] = c


for _c in (BBoxIoU(), ClassifyExact(), SegmentOverlap(), FreeformExact(), TagsJaccard()):
    register(_c)
