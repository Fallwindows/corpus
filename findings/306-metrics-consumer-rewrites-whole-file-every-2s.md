# FINDING-306: the `metrics` consumer rewrites its whole JSON (all event ids) every 2 s → tens of MB/s of SSD writes

**Severity:** medium (violates the SSD-budget hard rule's spirit: write amplification grows linearly with run length;
the breaker's device-wide write rate doubled because of it). No correctness impact.
**Clause:** docs/contracts/ssd-budget.md ("SSD writes may not [be used freely]"; "Keeping writes low").
**Code:** `corpus/events/metrics.py` `MetricsCounter.write()` (l.~70-76) is called from the batch-end hook whenever
`write_interval` (default 2.0 s) has elapsed (l.86-93); it serialises `sorted(self.ids)` — every event id ever seen —
to a temp file and renames it. `python -m corpus.events consume metrics` uses the default interval.

## Observed (epoch-B2, metrics file `stress/results/epoch-B2/metrics.json`)
- File size 71–75 MB (1.78 M event ids) and growing ~40 bytes/event.
- 30-min soak at 35 users: device writes ≈ 38–46 MB/s (disk_ledger.csv, 10 s samples). 75 MB / 2 s ≈ 37 MB/s, i.e.
  essentially all of it. Phase averages (disk_ledger.csv): exp-A 16.7 MB/s (file still small), exp-B 28.4, exp-E 31.1,
  exp-F 36.4 MB/s; exp-D (no events into this consumer) 2.8 MB/s. ≈ 130 GB/hour at the current size, growing.
- The journal (`metrics.json.journal`) already provides crash-safety for new ids, so the periodic full rewrite is
  redundant work.

## Repro
```
.venv/bin/python -m corpus.events consume metrics --out /tmp/m.json &   # with any load running
watch -n1 ls -la /tmp/m.json; tail -f stress/results/disk_ledger.csv
```

## Expected
Append-only journal for ids (already exists) and a small periodic counts snapshot; full compaction rarely (e.g.
every N minutes or at stop), or store ids in a compact binary/rotating form. Writes should be O(new events), not
O(all events) every 2 s.
