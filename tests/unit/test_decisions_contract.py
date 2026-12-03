"""docs/contracts/decisions-examples.json stays valid against the models, and its comparisons are
exactly what the comparers' explain() computes (so the UI builder mirrors real numbers)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from corpus.contracts.interfaces import (BulkRequest, DecisionCard, DecisionHoldResult,
                                         DecisionResolveRequest, DecisionResolveResult)
from corpus.core.consensus.comparers import get_comparer

EX = json.loads((Path(__file__).parents[2] / "docs/contracts/decisions-examples.json").read_text())
TYPES = ["disagreement", "review_reject", "major_fix", "recheck_fail", "gold_fail"]


def test_one_example_per_card_type():
    assert sorted(EX["cards"]) == sorted(TYPES)


@pytest.mark.parametrize("kind", TYPES)
def test_card_examples_validate(kind):
    card = DecisionCard.model_validate(EX["cards"][kind])
    assert card.card_type == kind
    assert card.card_ref.startswith("c") and len(card.card_ref) == 36
    assert all(ref.startswith("d") for ref in card.dispute_refs)
    assert card.model_dump(mode="json", exclude_none=False)["card_type"] == kind


@pytest.mark.parametrize("kind", TYPES)
def test_comparison_is_what_explain_says(kind):
    c = EX["cards"][kind]
    if c["comparison"] is None:
        return
    slots = {lbl["slot"]: lbl["payload"] for lbl in c["labels"]}
    a, b = c["comparison"]["between"]
    det = get_comparer(c["project"]["comparer"]).explain(slots[a], slots[b], {})
    assert c["comparison"]["detail"] == det.model_dump(mode="json")
    assert c["score"] == det.score


def test_request_response_examples_validate():
    DecisionResolveRequest.model_validate(EX["resolve_request"])
    DecisionResolveResult.model_validate(EX["resolve_result"])
    BulkRequest.model_validate(EX["bulk_request"])
    DecisionHoldResult.model_validate(EX["hold_result"])
