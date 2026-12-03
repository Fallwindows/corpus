"""docs/contracts/workers-feedback-examples.json stays valid against the models (steps 7 and 8)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from corpus.common.ids import parse_task_ref
from corpus.contracts.interfaces import (FeedbackDetail, FeedbackPage, FeedbackSeenRequest,
                                         FeedbackSeenResult, HistoryPage, ReleaseRequest,
                                         ReviewerCalls, SubmitResult, TimezoneRequest,
                                         TimezoneResult, WorkerActionResult, WorkerDetail,
                                         WorkerMe, WorkerPage, WorkerStatusAction)

EX = json.loads((Path(__file__).parents[2] / "docs/contracts/workers-feedback-examples.json").read_text())

MODELS = {
    "worker_page": WorkerPage, "worker_detail": WorkerDetail, "history": HistoryPage,
    "status_action_request": WorkerStatusAction, "status_action_result_cut_off": WorkerActionResult,
    "status_action_result_reinstate_cut_off": WorkerActionResult, "me": WorkerMe,
    "timezone_request": TimezoneRequest, "timezone_result": TimezoneResult,
    "feedback_page": FeedbackPage, "feedback_detail_corrected": FeedbackDetail,
    "release_skip_request": ReleaseRequest, "submit_late_result": SubmitResult,
    "reviewer_calls": ReviewerCalls, "feedback_seen_request": FeedbackSeenRequest,
    "feedback_seen_result": FeedbackSeenResult,
}


@pytest.mark.parametrize("name", sorted(MODELS))
def test_example_validates(name):
    MODELS[name].model_validate(EX[name])


def test_every_example_is_checked():
    assert {k for k in EX if not k.startswith("_") and not k.startswith("error_")} == set(MODELS) | {"release_skip_result"}


def test_task_refs_are_well_formed():
    def refs(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k == "task_ref" and isinstance(v, str):
                    yield v
                yield from refs(v)
        elif isinstance(o, list):
            for v in o:
                yield from refs(v)
    for r in refs(EX):
        parse_task_ref(r)


def test_feedback_never_names_a_reviewer_or_gold_answer():
    blob = json.dumps({k: EX[k] for k in ("feedback_page", "feedback_detail_corrected")})
    assert "reviewer_id" not in blob and "gold_answer" not in blob


def test_error_example_uses_the_new_code():
    from corpus.common.errors import ErrorCode
    assert EX["error_not_enough_gold"]["error"]["code"] == ErrorCode.NOT_ENOUGH_GOLD.value
