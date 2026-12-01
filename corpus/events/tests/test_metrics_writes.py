"""MetricsCounter SSD-write behaviour (FINDING-306): no broker/DB needed."""
import asyncio
import json
import uuid
from types import SimpleNamespace

from corpus.common.config import settings
from corpus.events.metrics import MetricsCounter


def _ev(t="TaskCreated"):
    return SimpleNamespace(event_id=uuid.uuid4(), event_type=t)


def _run(coro):
    return asyncio.run(coro)


def test_bytes_written_bounded_over_many_intervals(tmp_path):
    async def go():
        m = MetricsCounter(tmp_path / "m.json", settings(), write_interval=0, compact_interval=3600)
        n = 0
        for _ in range(500):                      # 500 "2 s intervals", 20 new events each
            for _ in range(20):
                await m.handle(_ev())
                n += 1
            await m.flush()
        return m, n
    m, n = _run(go())
    # ids: ~40 B/event in the journal; snapshot: a small constant per interval. Never O(all ids) per interval.
    assert m.bytes_written < n * 50 + 500 * 300
    on_disk = sum(p.stat().st_size for p in tmp_path.iterdir() if p.is_file())
    assert on_disk < n * 50 + 1000
    assert not (tmp_path / "m.json").exists()     # no full rewrite happened without compaction


def test_crash_recovery_exact_id_set_and_counts(tmp_path):
    async def go():
        m = MetricsCounter(tmp_path / "m.json", settings(), write_interval=0, compact_interval=3600)
        sent = []
        for i in range(30):
            e = _ev("A" if i % 2 else "B")
            sent.append(e)
            await m.handle(e)
            if i in (9, 19):
                await m.flush()                  # sidecar mid-way
        await m.flush()
        m.write_state()
        extra = _ev("C")
        await m.handle(extra)
        await m.flush()                          # journal only after the last sidecar, then "crash"
        sent.append(extra)
        with open(m.journal_path, "ab") as f:
            f.write(b"torn-id-no-newline\tA")    # torn tail from a crash mid-append
        return sent
    sent = _run(go())
    m2 = MetricsCounter(tmp_path / "m.json", settings())
    assert m2.ids == {str(e.event_id) for e in sent}
    assert m2.counts == {"A": 15, "B": 15, "C": 1}
    # appends after recovery keep the journal well-formed
    _run(m2.handle(_ev("A")))
    _run(m2.flush())
    m3 = MetricsCounter(tmp_path / "m.json", settings())
    assert len(m3.ids) == 32 and m3.counts["A"] == 16


def test_compaction_and_checker_format(tmp_path):
    async def go():
        m = MetricsCounter(tmp_path / "m.json", settings(), write_interval=0, compact_interval=3600)
        evs = [_ev() for _ in range(10)]
        for e in evs:
            await m.handle(e)
        await m.flush()
        m.write()
        await m.handle(evs[0])                    # duplicate
        more = _ev()
        await m.handle(more)
        await m.flush()
        return m, evs, more
    m, evs, more = _run(go())
    d = json.loads((tmp_path / "m.json").read_text())
    assert set(d["event_ids"]) == {str(e.event_id) for e in evs}      # checker reads base + journal
    assert (tmp_path / "m.json.journal").read_text().split("\t")[0] == str(more.event_id)
    m2 = MetricsCounter(tmp_path / "m.json", settings())
    assert len(m2.ids) == 11 and m2.counts == {"TaskCreated": 11}


def test_crash_between_compaction_steps(tmp_path):
    async def go():
        m = MetricsCounter(tmp_path / "m.json", settings(), write_interval=0, compact_interval=3600)
        for _ in range(5):
            await m.handle(_ev())
        await m.flush()
        m.write_state()
        return m
    m = _run(go())
    journal = m.journal_path.read_text()
    old_state = m.state_path.read_text()
    m.write()
    m.journal_path.write_text(journal)           # crash after base replace, before truncate/sidecar
    m.state_path.write_text(old_state)
    m2 = MetricsCounter(tmp_path / "m.json", settings())
    assert len(m2.ids) == 5 and m2.counts == {"TaskCreated": 5}
