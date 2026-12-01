# FINDING-307: the 20M-asset seed writes ~110 KB to the SSD per asset (≈ 8× the seeder's estimate) and tripped the 2.5 TB soft cap

**Severity:** high (user hard rule: SSD writes; the run is now paused at 2.51 TB of the 3 TB absolute limit).
**Component:** `stress/seed` (generate) on the compose shard under Docker Desktop (owner: seeder); `docs/contracts/ssd-budget.md`.

## Observed
- `python -m stress.diskguard run --phase seed-20M -- python -m stress.seed generate --assets 20000000 --tasks-per-asset 3
  --budget-gb 2500 --shards …16540… --identity …16530…` started 19:38:57Z at 639.6 GB since baseline.
- disk_ledger.csv, phase `seed-20M`: **1,863.7 GB written in 3,542 s = 526 MB/s, steady** (+5–6.6 GB every 10 s sample);
  before the seed the device averaged 3–40 MB/s. At 20:37:59Z diskguard hit the soft cap (delta 2,503,292,575,744 B),
  SIGTERMed the seeder (exit 3, resumable) and wrote `stress/results/DISKGUARD_PAUSED`.
- Progress at the stop: 16,953,632 assets / 50,858,196 tasks; database size 57 GB; the seeder's own WAL meter said
  ~7.95 KB WAL/asset (≈ 135 GB of WAL) — i.e. the device saw ~14× the WAL volume and ~33× the on-disk data.
- Seeder estimate (handoff/seeder-chaos.md): 240 GB generate (lower bound), "realistic 240–400 GB". Measured rate
  projects to ~2.2 TB for 20M.
- The amplification is below Postgres (WAL boost 24 GB, checkpoint 1 h, deferred indexes were all in effect): most likely
  Docker Desktop's virtual-disk layer (ext4 inside the VM image on APFS) and/or heap/index random writes + full-page images
  rewritten many times as the random-UUID btrees exceed shared_buffers. Not diagnosed further (no more writes allowed).

## Repro (do NOT run without the user's OK — costs ~2 TB)
Command above on a fresh 1-shard stack; watch `tail -f stress/results/disk_ledger.csv`.

## Expected
The seed's SSD cost must be predictable and bounded: measure device bytes (not just WAL) in the dry-run sample at a
size that exceeds shared_buffers, and abort when device-bytes/asset exceeds the estimate (the current tripwire only
looks at WAL/asset, which stayed under its 10.7 KB guard while the device wrote ~110 KB/asset).
