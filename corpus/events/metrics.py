"""MetricsCounter: per-event_type counts + the set of seen event_ids, persisted to a JSON file
(used by the invariant checker for I7: every outbox event_id reached the topic).

File: {"counts": {type: n}, "deliveries": n, "duplicates": n, "event_ids": [...], "generation": g, "updated_at": ts}
`counts` counts DISTINCT events (first sighting); `deliveries` counts every message incl. redeliveries.

SSD budget (FINDING-306): write cost is O(new events). New ids are appended to `<path>.journal` at the end of
every polled batch (before Kafka offsets are committed), so a crash never loses an id the broker thinks was
consumed. Every `write_interval` seconds only a tiny sidecar `<path>.state` (counts + journal offset) is rewritten.
The big `<path>` (all ids) is rewritten, and the journal truncated, only at compaction: every `compact_interval`
seconds (default 600) and at clean stop. The invariant checker reads `<path>` + `<path>.journal` (ids), unchanged.
Startup reloads JSON + sidecar + journal, so counts accumulate across restarts."""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

from corpus.common.config import Settings, settings as _settings
from corpus.contracts.interfaces import EventEnvelope
from corpus.events.consumer import ConsumerRunner

GROUP = "metrics"


class MetricsCounter:
    def __init__(self, path: str | os.PathLike, settings: Settings | None = None,
                 write_interval: float = 2.0, compact_interval: float = 600.0):
        self.cfg = settings or _settings()
        self.path = Path(path)
        self.journal_path = Path(str(path) + ".journal")
        self.state_path = Path(str(path) + ".state")
        self.write_interval = write_interval
        self.compact_interval = compact_interval
        self.counts: dict[str, int] = {}
        self.ids: set[str] = set()
        self.deliveries = 0
        self.duplicates = 0
        self.generation = 0           # bumped at every compaction; ties the sidecar to its base file
        self.bytes_written = 0        # instrumentation (tests / SSD-budget audits)
        self._pending: list[str] = []
        self._journal_bytes = 0       # bytes of complete lines in the journal
        self._last_write = 0.0
        self._last_compact = time.monotonic()
        self._dirty = False
        self._load()

    def _load(self) -> None:
        offset = 0
        if self.path.exists():
            d = json.loads(self.path.read_text())
            self.counts = {k: int(v) for k, v in d.get("counts", {}).items()}
            self.ids = set(d.get("event_ids", []))
            self.deliveries = int(d.get("deliveries", 0))
            self.duplicates = int(d.get("duplicates", 0))
            self.generation = int(d.get("generation", 0))
        if self.state_path.exists():
            try:
                st = json.loads(self.state_path.read_text())
                if int(st.get("generation", 0)) == self.generation:
                    self.counts = {k: int(v) for k, v in st.get("counts", {}).items()}
                    self.deliveries = int(st.get("deliveries", 0))
                    self.duplicates = int(st.get("duplicates", 0))
                    offset = int(st.get("journal_offset", 0))
            except (ValueError, TypeError):
                pass                                  # torn/foreign sidecar: fall back to the base file
        if self.journal_path.exists():
            raw = self.journal_path.read_bytes()
            good = raw.rfind(b"\n") + 1                # drop a torn trailing line
            if good < len(raw):
                with open(self.journal_path, "r+b") as f:
                    f.truncate(good)
            self._journal_bytes = good
            pos = 0
            for line in raw[:good].decode(errors="replace").splitlines(keepends=True):
                start, pos = pos, pos + len(line.encode())
                parts = line.rstrip("\n").split("\t")
                if len(parts) != 2 or parts[0] in self.ids:
                    continue
                self.ids.add(parts[0])
                if start >= offset:                   # sidecar counts already cover lines before offset
                    self.counts[parts[1]] = self.counts.get(parts[1], 0) + 1

    async def handle(self, ev: EventEnvelope) -> None:
        self.deliveries += 1
        self._dirty = True
        eid = str(ev.event_id)
        if eid in self.ids:
            self.duplicates += 1
            return
        self.ids.add(eid)
        self.counts[ev.event_type] = self.counts.get(ev.event_type, 0) + 1
        self._pending.append(f"{eid}\t{ev.event_type}")

    def snapshot(self) -> dict:
        return {"counts": dict(self.counts), "deliveries": self.deliveries, "duplicates": self.duplicates,
                "event_ids": sorted(self.ids), "generation": self.generation, "updated_at": time.time()}

    def _atomic(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(text)
        os.replace(tmp, path)
        self.bytes_written += len(text.encode())

    def _journal_flush(self) -> None:
        if self._pending:
            self.journal_path.parent.mkdir(parents=True, exist_ok=True)
            data = ("\n".join(self._pending) + "\n").encode()
            with open(self.journal_path, "ab") as f:
                f.write(data)
            self._journal_bytes += len(data)
            self.bytes_written += len(data)
            self._pending = []

    def _state_text(self) -> str:
        return json.dumps({"counts": self.counts, "deliveries": self.deliveries, "duplicates": self.duplicates,
                           "generation": self.generation, "journal_offset": self._journal_bytes,
                           "updated_at": time.time()})

    def write_state(self) -> None:
        """Small periodic snapshot (counts only). Ids stay in the base file + journal."""
        self._journal_flush()
        self._atomic(self.state_path, self._state_text())
        self._dirty = False
        self._last_write = time.monotonic()

    def write(self) -> None:
        """Full compaction: atomically rewrite the base JSON with every id, then truncate the journal.
        A crash between the steps is harmless (journal ids are already in the base; the generation bump
        makes a stale sidecar be ignored)."""
        self._journal_flush()
        self.generation += 1
        self._atomic(self.path, json.dumps(self.snapshot()))
        self.journal_path.write_text("")
        self._journal_bytes = 0
        self._atomic(self.state_path, self._state_text())
        self._dirty = False
        self._last_write = self._last_compact = time.monotonic()

    async def flush(self) -> None:
        """Called at the end of every polled batch, before offsets are committed."""
        self._journal_flush()
        now = time.monotonic()
        if now - self._last_compact >= self.compact_interval:
            await asyncio.to_thread(self.write)
        elif self._dirty and now - self._last_write >= self.write_interval:
            await asyncio.to_thread(self.write_state)

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        try:
            await ConsumerRunner(GROUP, self.handle, self.cfg, on_batch_end=self.flush).run_forever(stop_event)
        finally:
            self.write()
