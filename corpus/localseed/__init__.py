"""Local-mode bootstrap and seed (`make local`, scripts/local.sh, deploy/local/compose.yaml).

Runs inside the `tools` container against the local stack. Everything is idempotent (safe to re-run):

    python -m corpus.localseed bootstrap --shards 1   # schemas + routing + demo project (corpus.cli.bootstrap)
    python -m corpus.localseed seed                   # projects, workers, photos via ingest, pre-made labels
    python -m corpus.localseed sim-prep --labelers 4  # project + worker pool + synthetic images for make local-sim

Fixed ids shared with the websites (web/labeler/lib/demo/session.ts, web/admin/src/lib/demo/session.ts):
the sign-in accounts test / reviewer / admin act as TEST_ID / REVIEWER_ID / ADMIN_ID, and the labeler's
default project (NEXT_PUBLIC_CORPUS_PROJECT_ID fallback) is BOX_PROJECT_ID.
"""
from __future__ import annotations

from uuid import UUID

TEST_ID = UUID("22222222-2222-4222-8222-222222222222")       # account test: standard labeler
REVIEWER_ID = UUID("33333333-3333-4333-8333-333333333333")   # account reviewer: reviewer
ADMIN_ID = UUID("00000000-0000-4000-8000-0000000000ad")      # account admin (admin app DEFAULT_ADMIN_ID)
ADMIN2_ID = UUID("00000000-0000-4000-8000-0000000000bb")     # account admin2 (a second admin: card collisions, audits)

# Seed-only workers that make the pre-made labels, so test/reviewer start with fresh queues.
SEED_LABELER_A = UUID("5eed0000-0000-4000-8000-00000000000a")
SEED_LABELER_B = UUID("5eed0000-0000-4000-8000-00000000000b")
SEED_REVIEWER = UUID("5eed0000-0000-4000-8000-0000000000c0")
SEED_LABELER_C = UUID("5eed0000-0000-4000-8000-000000000010")   # Gus: approved work, then probation -> recheck cards
SEED_TRIAL_FAILED = UUID("5eed0000-0000-4000-8000-0000000000d0")   # Tom: fails one gold photo -> trial_failed (admin: Reinstate)
SEED_TRIAL = UUID("5eed0000-0000-4000-8000-0000000000e0")   # Fay: in her trial, nothing answered yet
SEED_CUTOFF = UUID("5eed0000-0000-4000-8000-0000000000f0")   # a cut_off worker (admin: Reinstate)

BOX_PROJECT_ID = UUID("00000000-0000-4000-8000-000000000001")
CLASSIFY_PROJECT_ID = UUID("00000000-0000-4000-8000-000000000002")
MULTI_PROJECT_ID = UUID("00000000-0000-4000-8000-000000000004")   # multi-tag classification (classify@2)
SIM_PROJECT_ID = UUID("00000000-0000-4000-8000-000000000003")
