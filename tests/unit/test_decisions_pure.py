"""Pure parts of the decision cards: the choice -> resolution table, card typing, suggest(),
the audit sample and reviewer grading (decisions.md #57-#63). No database."""
from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

from corpus.common.errors import InvalidPayload
from corpus.common.ids import card_ref, parse_card_ref, unit_hash
from corpus.contracts.interfaces import (CardType, DecisionCard, DecisionChoice as C, Resolution as R)
from corpus.core.review.decisions import (AUDIT_RATE, BULK_DISAGREEMENT_CHOICES, CHOICES, card_type_of,
                                          check_choice, choices_for, is_audit_sampled,
                                          resolution_for, reviewer_call_upheld, suggest)

EX = json.loads((Path(__file__).resolve().parents[2] / "docs/contracts/decisions-examples.json").read_text())["cards"]


def card(kind: str, **patch) -> DecisionCard:
    d = json.loads(json.dumps(EX[kind]))
    d["suggestion"] = None
    for k, v in patch.items():
        d[k] = v
    return DecisionCard.model_validate(d)


# --------------------------------------------------------------------------- the table, every row

TABLE = [
    (CardType.DISAGREEMENT, C.A_RIGHT, "A", R.APPROVE, False), (CardType.DISAGREEMENT, C.A_RIGHT, "B", R.REJECT, False),
    (CardType.DISAGREEMENT, C.B_RIGHT, "A", R.REJECT, False), (CardType.DISAGREEMENT, C.B_RIGHT, "B", R.APPROVE, False),
    (CardType.DISAGREEMENT, C.BOTH_FINE, "A", R.APPROVE, False), (CardType.DISAGREEMENT, C.BOTH_FINE, "B", R.APPROVE, False),
    (CardType.DISAGREEMENT, C.BOTH_WRONG, "A", R.REJECT, False), (CardType.DISAGREEMENT, C.BOTH_WRONG, "B", R.REJECT, False),
    (CardType.REVIEW_REJECT, C.UPHOLD, None, R.REJECT, False), (CardType.REVIEW_REJECT, C.OVERTURN, None, R.APPROVE, False),
    (CardType.MAJOR_FIX, C.USE_CORRECTION, None, R.ACCEPT_CORRECTION, False),
    (CardType.MAJOR_FIX, C.KEEP_ORIGINAL, None, R.APPROVE, False), (CardType.MAJOR_FIX, C.BOTH_WRONG, None, R.REJECT, False),
    (CardType.RECHECK_FAIL, C.UPHOLD, None, R.REJECT, False), (CardType.RECHECK_FAIL, C.OVERTURN, None, R.APPROVE, False),
    (CardType.GOLD_FAIL, C.FAIL_STANDS, None, R.REJECT, False), (CardType.GOLD_FAIL, C.PASS_THEM, None, R.APPROVE, False),
    (CardType.GOLD_FAIL, C.GOLD_WRONG, None, R.APPROVE, True),
]


@pytest.mark.parametrize("ctype,choice,side,res,gold_wrong", TABLE)
def test_choice_to_resolution_every_row(ctype, choice, side, res, gold_wrong):
    assert resolution_for(ctype, choice, side) == (res, gold_wrong)


def test_the_table_covers_every_offered_choice_once():
    offered = {(t, c) for t, rows in CHOICES.items() for c, *_ in rows}
    assert offered == {(t, c) for t, c, *_ in TABLE}
    for t, rows in CHOICES.items():
        keys = [k for _, k, _, _ in rows]
        assert len(set(keys)) == len(keys) and len(rows) <= 4
    assert [(c.key, c.id.value) for c in choices_for(CardType.DISAGREEMENT)] == [
        ("1", "a_right"), ("2", "b_right"), ("3", "both_fine"), ("4", "both_wrong")]
    assert [c.key for c in choices_for(CardType.GOLD_FAIL)] == ["R", "A", "G"]


def test_notes_only_where_required():
    need = {(t, c) for t, rows in CHOICES.items() for c, _, _, n in rows if n}
    assert need == {(CardType.DISAGREEMENT, C.BOTH_WRONG), (CardType.MAJOR_FIX, C.BOTH_WRONG),
                    (CardType.GOLD_FAIL, C.GOLD_WRONG)}
    for t, c in need:
        with pytest.raises(InvalidPayload):
            check_choice(t, c, None)
        with pytest.raises(InvalidPayload):
            check_choice(t, c, "  ")
        check_choice(t, c, "because")


@pytest.mark.parametrize("ctype", list(CardType))
def test_foreign_choices_are_refused(ctype):
    own = {c for c, *_ in CHOICES[ctype]}
    for c in C:
        if c not in own:
            with pytest.raises(InvalidPayload):
                check_choice(ctype, c, "note")


def test_bulk_on_disagreement_is_only_the_symmetric_choices():
    assert set(BULK_DISAGREEMENT_CHOICES) == {C.BOTH_FINE, C.BOTH_WRONG}


def test_card_type_of():
    assert card_type_of("consensus_disagreement", False) == CardType.DISAGREEMENT
    assert card_type_of("review_rejected", False) == CardType.REVIEW_REJECT
    assert card_type_of("review_rejected", True) == CardType.MAJOR_FIX
    assert card_type_of("recheck_failed", True) == CardType.RECHECK_FAIL      # no use_correction on a recheck
    assert card_type_of("gold_failed", False) == CardType.GOLD_FAIL


def test_card_ref_roundtrip():
    k = uuid.uuid4()
    assert parse_card_ref(card_ref(0x1a3, k)) == (0x1a3, k)
    assert card_ref(5, k).startswith("c005") and len(card_ref(5, k)) == 36
    for bad in ("d" + "0" * 35, "c" + "0" * 34, "x" * 36, ""):
        with pytest.raises(ValueError):
            parse_card_ref(bad)


# --------------------------------------------------------------------------- suggest()


def gold(score: float, threshold: float | None = 0.9, agreed=False) -> DecisionCard:
    c = json.loads(json.dumps(EX["gold_fail"]))
    d = c["comparison"]["detail"]
    d["score"], d["threshold"], d["agreed"] = score, threshold, agreed
    c["suggestion"] = None
    return DecisionCard.model_validate(c)


@pytest.mark.parametrize("score,expect", [
    (0.88, True), (0.85, True), (0.8500001, True), (0.8499, False), (0.0, False), (0.899999, True)])
def test_rule1_gold_near_miss_is_within_0_05_below_the_threshold(score, expect):
    s = suggest(gold(score))
    assert (s is not None) is expect
    if expect:
        assert s[0] == C.PASS_THEM and s[1].startswith("Near miss: ") and "against 0.90" in s[1]


def test_rule1_needs_a_threshold_and_a_failed_gold():
    assert suggest(gold(0.88, threshold=None)) is None             # comparers without a threshold
    assert suggest(gold(0.88, agreed=True)) is None
    c = json.loads(json.dumps(EX["gold_fail"]))
    c["comparison"] = None
    assert suggest(DecisionCard.model_validate(c)) is None


def rr(calls: int, upheld: int, kind="review_reject") -> DecisionCard:
    c = json.loads(json.dumps(EX[kind]))
    r = c["review"]["reviewer"]
    r["calls"], r["upheld"], r["overturned"] = calls, upheld, calls - upheld
    r["upheld_rate"] = upheld / calls if calls else None
    c["suggestion"] = None
    return DecisionCard.model_validate(c)


@pytest.mark.parametrize("calls,upheld,expect", [
    (50, 48, True), (50, 47, False), (49, 49, False), (200, 190, True), (200, 189, False), (0, 0, False)])
def test_rule2_trusted_reviewer(calls, upheld, expect):
    s = suggest(rr(calls, upheld))
    assert (s is not None) is expect
    if expect:
        assert s[0] == C.UPHOLD and "upheld" in s[1] and f"{calls} calls" in s[1]


def test_no_suggestion_on_other_types_or_without_a_reviewer():
    assert suggest(rr(100, 100, kind="major_fix")) is None
    assert suggest(rr(100, 100, kind="recheck_fail")) is None
    for kind in ("disagreement", "major_fix", "recheck_fail"):
        assert suggest(card(kind)) is None
    c = json.loads(json.dumps(EX["review_reject"]))
    c["review"]["reviewer"] = None
    assert suggest(DecisionCard.model_validate(c)) is None


def test_suggest_is_pure():
    c = rr(120, 118)
    assert suggest(c) == suggest(c) and c == rr(120, 118)


# --------------------------------------------------------------------------- audit sample, grading


def test_audit_sample_is_deterministic_and_about_5_percent():
    refs = [card_ref(i % 4096, uuid.UUID(int=i * 7919 + 13)) for i in range(20000)]
    hits = [is_audit_sampled(r) for r in refs]
    assert hits == [is_audit_sampled(r) for r in refs]
    assert is_audit_sampled(refs[0]) == (unit_hash((refs[0] + "audit").encode()) < AUDIT_RATE)
    rate = sum(hits) / len(hits)
    assert 0.04 < rate < 0.06 and AUDIT_RATE == 0.05


@pytest.mark.parametrize("res,choice,corr,upheld", [
    ("reject", "uphold", None, True), ("approve", "overturn", None, False),
    ("accept_correction", "use_correction", "c", True), ("approve", "keep_original", "c", False),
    ("reject", "both_wrong", "c", False),
    # events without a choice (the plain dispute route)
    ("accept_correction", None, "c", True), ("reject", None, None, True),
    ("reject", None, "c", False), ("approve", None, None, False), ("approve", None, "c", False)])
def test_reviewer_call_upheld(res, choice, corr, upheld):
    assert reviewer_call_upheld(res, choice, corr) is upheld
