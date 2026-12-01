"""Runs last (file name sorts after the others): every outbox event written by the whole session conforms to events.json."""
import json
from pathlib import Path

import pytest

from it_helpers import until

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def test_outbox_fully_relayed_and_envelope_matches_contract(stack):
    await until(lambda: _drained(stack), what="outbox drained")
    rows = await stack.rows("SELECT event_type, payload FROM outbox")
    import json
    from pathlib import Path
    ev = json.loads((Path(__file__).resolve().parents[2] / "docs/contracts/events.json").read_text())["events"]
    for _, r in rows:
        assert r["event_type"] in ev, r["event_type"]
        assert set(r["payload"]) == set(ev[r["event_type"]]), (r["event_type"], sorted(r["payload"]))
    types = {r["event_type"] for _, r in rows}
    assert {"TaskCreated", "TaskLeased", "LabelSubmitted", "ConsensusCompared", "DisputeOpened",
            "DisputeResolved", "GoldScored", "ReviewRecorded", "WorkApproved", "AssetIngested"} <= types


async def _drained(stack):
    return await stack.unpublished() == 0
