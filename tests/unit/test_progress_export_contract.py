"""docs/contracts/progress-export-examples.json stays valid against the models (UI builders mirror it)."""
from __future__ import annotations

import json
from pathlib import Path

from corpus.contracts.interfaces import (TASK_STATES, BulkRequest, ExportJob, ExportRequest,
                                         ProgressReport)

EX = json.loads((Path(__file__).parents[2] / "docs/contracts/progress-export-examples.json").read_text())


def test_progress_example_validates_and_is_consistent():
    rep = ProgressReport.model_validate(EX["progress_report"])
    for v in rep.vendors:
        assert sum(p.assets for p in v.projects) == v.assets
        for p in v.projects:
            assert set(p.tasks) == set(TASK_STATES) and sum(p.tasks.values()) == p.tasks_total
            assert len(p.labels_per_day) == rep.window_days
    assert [v.vendor for v in rep.vendors] == ["Vendor A", None]


def test_export_examples_validate():
    ExportRequest.model_validate(EX["export_request"])
    for st, j in EX["export_jobs"].items():
        assert ExportJob.model_validate(j).status == st
    assert EX["export_line"]["export_version"] == 1
    assert set(EX["export_line"]) == {"export_version", "project_id", "task_id", "asset", "schema_id",
                                      "schema_version", "source", "label"}


def test_dry_run_request_needs_no_note_or_count():
    r = BulkRequest.model_validate(EX["bulk_dry_run_request"])
    assert r.dry_run and r.expected_count is None
