"""Review fix scoring (decisions.md #52): ONE function used by `decide(fix)` and `preview-fix`, so
the reviewer's live badge and the server can never disagree.

A fix is scored with the project's comparer against the label it corrects: agreed => minor (the
labeler still passes; approve path), not agreed => major (reject path: goes to an admin).
Thresholds are the project's (`comparer_params` over the comparer defaults), e.g. classify@2 at
jaccard 0.8 by default: 4 of 5 tags kept is minor, 3 of 5 is major.
"""
from __future__ import annotations

from typing import Any, Literal

from corpus.common.errors import InvalidPayload
from corpus.contracts.interfaces import ProjectConfig
from corpus.core.consensus.comparers import get_comparer
from corpus.core.tasks.schemas import fix_allowed, validate_for_project, validate_payload

Severity = Literal["minor", "major"]


def comparer_params(project: ProjectConfig) -> dict[str, Any]:
    from corpus.core.tasks.engine import comparer_params as _cp   # one definition of the merge
    return _cp(project)


def validate_correction(project: ProjectConfig, corrected: Any) -> None:
    """The corrected payload must be a valid payload of the project's schema and classes."""
    if not isinstance(corrected, dict):
        raise InvalidPayload("corrected_payload must be a JSON object")
    validate_payload(project.schema_id, project.schema_version, corrected)
    validate_for_project(project, corrected)


def score_correction(project: ProjectConfig, original: Any, corrected: Any) -> tuple[float, bool]:
    """(score, agreed) of the project comparer on (original label, correction). Validates first."""
    validate_correction(project, corrected)
    if isinstance(original, (str, bytes)):    # a connection without the jsonb codec
        import json
        original = json.loads(original)
    return get_comparer(project.comparer).compare(original, corrected, comparer_params(project))


def score_fix(project: ProjectConfig, original: Any, corrected: Any) -> tuple[Severity, float]:
    """(severity, score) of a reviewer fix. Refused (InvalidPayload) on single-choice
    classification, where every fix would be major: reject with the correct class instead
    (decisions.md #47)."""
    if not fix_allowed(project):
        raise InvalidPayload(f"{project.schema_id}@{project.schema_version} projects have no fix: "
                             "reject and name the correct class")
    score, agreed = score_correction(project, original, corrected)
    return ("minor" if agreed else "major"), score
