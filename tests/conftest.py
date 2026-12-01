"""Shared pytest setup for tests/invariants, tests/property, tests/race (kept deliberately small;
fixtures live in tests/invariants/harness.py)."""
from __future__ import annotations

import logging
import os

# Test databases on the RAM-backed Postgres (decisions.md #19) unless the caller overrides.
os.environ.setdefault("CORPUS_TEST_PG", "postgresql://corpus:corpus@127.0.0.1:16531/postgres")

# The services log a warning per failed best-effort cache op; under 1,000-way races that floods
# the output without adding signal (errors that matter surface as test failures).
logging.getLogger("corpus.identity.cache").setLevel(logging.ERROR)
