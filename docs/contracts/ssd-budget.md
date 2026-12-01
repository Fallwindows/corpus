# SSD write budget (HARD RULE from the user)

> **Updated 2026-11-30 by the user: "just don't go over 3 TB".** Caps are now: soft 2.5 TB (pause +
> ask), hard 2.9 TB (stop everything), free-space floor 100 GB. The full 20M-asset seed is allowed.
> The table below keeps the original numbers for history; the values above win.

RAM, CPU and GPU may be used freely. SSD writes may not.

| Level | Cumulative bytes written to disk0 since the budget baseline | Action |
|---|---|---|
| Target | ≤ 300 GB for the whole effort | — |
| Soft cap | 500 GB | `diskguard` sends SIGTERM to registered load generators/seeders, writes `stress/results/DISKGUARD_PAUSED`, and exits non-zero. The orchestrator must ask the user before continuing. |
| Hard ceiling | 1 TB (never get near 1–2 TB) | `diskguard` runs `docker compose -p corpusplat stop` and stops everything we started. |
| Free space floor | < 100 GB free on `/` | Same as hard ceiling. |

## Mechanics
- Baseline file: `stress/results/disk_baseline.json` = `{"taken_at":..., "ssd_bytes_written": N, "free_bytes": F}`,
  written ONCE by `python -m stress.diskguard baseline` and never overwritten (the guard refuses).
- Reading: **write bytes only** from `ioreg -rc IOBlockStorageDriver -d 1` → the largest
  `"Bytes (Write)"` value (the internal SSD; verified 2026-11-30 — a separate read counter exists, so
  reads, e.g. experiment C's scans, do NOT count). Device-wide, so other agents' writes are included
  (conservative). Free space from `df -k /`.
- Ledger: `stress/results/disk_ledger.csv` (`ts, cumulative_bytes_since_baseline, free_bytes, phase`),
  one line per 10 s while any guarded process runs.
- Every stress run and seeder runs as `python -m stress.diskguard run --phase <name> -- <command...>`.

## Keeping writes low
- Synthetic media: KB-sized thumbnails and a handful of short clips reused by hash. Never generate
  large media.
- Postgres: `max_wal_size=2GB`, `checkpoint_timeout=15min`, `wal_compression=on`, `log_min_duration_statement=-1`,
  `logging_collector=off`. `fsync=on` and `synchronous_commit=on` stay ON (durability is measured).
- Redpanda retention 1 h / 2 GB per topic; LocalStack non-persistent; logs rotated (json-file max-size 20m, max-file 2).
- Redis, OpenSearch data, scratch dirs: `tmpfs`.
- The 20M-asset seed (experiment C) is generated ONCE and kept as a stopped, labelled volume snapshot
  (`cpx-seed-*`), reused across runs.
- Cleanup between phases ONLY via `docker compose -p corpusplat down -v` or label-filtered prune
  (see coexistence.md) — never a global prune.
