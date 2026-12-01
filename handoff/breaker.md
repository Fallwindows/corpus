# Handoff: breaker (phase 4)

Detailed, step-by-step log with every run dir: `stress/results/BREAKER_PROGRESS.md`. Breaker tools: `stress/attacks/`.
Findings this phase: `findings/300`–`findings/306` (+ any added below).

## Environment for every number below
- Mac M1 Max (10 cores), Docker Desktop capped at **8 CPUs / 32 GB**, shared with other agents. Background load is
  stated per run (load average from the recorder; a Blender process at up to 490 % CPU was seen during B1).
- Postgres = the real compose shards (`cpx-shard-N`, fsync=on, synchronous_commit=on, Docker Desktop virtual disk) for
  A, B, C, E, F, G and all attacks. D (races) uses the RAM `cpx-testpg` — correctness only, never durability.
- API = k3d `cpx-api` Deployment behind Traefik on 127.0.0.1:16880 (1 uvicorn worker/pod, CPU limit 1), pods reach
  host services via host.k3d.internal. Load generator = locust on the host (4 processes, `nice -n 5`).
- Every load run under `stress.diskguard`; checker = `python -m tests.invariants.check --run <dir> --metrics <epoch metrics.json>`
  at quiescence and **at ladder consumer lag 0** (see checker note below).

## Experiments
(TBD sections are filled at the end of the run; see BREAKER_PROGRESS.md for the live state.)

### A — single-shard capacity
- Runs: ramp `stress/results/A/20261130T154512Z` (+3 diagnostic ramps), 5-min hold `stress/results/F/20261130T155620Z`.
- Config: 1 shard, **6 API pods pinned** (HPA min=max=6), DB pool default 10, project lease 6 s, 90/9/1 labeler/reviewer/admin
  users, think ≤ 100 ms, 5 % replays, 1 % late submits, 2 % double submits, 2 % releases.
- **Headline: 1 shard sustained 214 acknowledged actions/s (mean over 297 s, 50 users) at request p99 150 ms with 0 lost /
  duplicated writes → ≈ 6,400 labelers per shard at 1 action / 30 s.** Lower bound: the shard used ~1.0 of 8 CPUs
  (xact 1,232/s, 3.6 active backends); the limiter is the request path on this Mac (Python API + Docker Desktop port
  forwarding/hairpin; host load avg 14–18). Host-run API (8 uvicorn workers, diagnostic) reached ≈ 350 acks/s (≈ 10,500 labelers).
- Ramp stop: p99 > 300 ms at 60–80 users (locust sliding window).
- Checker over all 191,924 epoch-A acks: 0 violations.
- **Re-baseline on the post-fix image** (keep-alive 120 s, graceful drain; same 6 pods; shard holding a 200k-asset seed +
  300k backlog): ramp `A/20261130T19*` (see BREAKER_PROGRESS step 8) 100u → 310 acks/s, 120u → 323 acks/s, stop at 140u
  (p99 310 ms); hold 50u × 296 s = 223.6 acks/s, p99 120 ms, 0 errors. **Updated headline: ≈ 320 acks/s per shard at
  p99 < 300 ms ≈ 9,600 labelers per shard at 1 action / 30 s** (still a lower bound — shard not saturated).

### B — self-scaling demo
- Final run `stress/results/B/20261130T170252Z` (fixes for 300/301 deployed; image built with the FINDING-302 workaround).
- Config: fresh reset, 1 shard, 1 API pod, HPA 1..8 @ 60 % CPU, rebalancer env `stress/results/epoch-B2/rebalancer.env`
  (xact_capacity_tps 600 → split at > 480 xact/s sustained 30 s; p95/inflight components neutralised; move batch 256 ×
  concurrency 8; throttle knobs from the 301 fix), load 6 → 60 users in 5 × 60 s, 900 s peak, 300 s drop.
- **Headline: 0 errors in 1,556 s while API pods went 1→8→2 and shards split 1→2→3→4 under load (3,584 bucket moves,
  fence p50 184 / p99 466 / max 1,739 ms); 0 lost writes (checker 0 violations).** Chart data: `b_chart.csv`, `b_summary.json`.
- Caveats: throughput did not rise with shards (≈ 200 acks/s at peak in both B runs) — the box, not the shard, is the
  limit; final layout lopsided 1024/2048/512/512 (FINDING-303). Pre-fix run B1 (`B/20261130T161407Z`) stalled at 1→2 (301)
  and had 17 errors around pod scale-down (300).

### C — petabyte-sized metadata (≈17.8M assets / 53.4M tasks, ≈89 % of target; run by the user, decisions #40)
- 20M seed stopped twice for SSD (FINDING-307; resume ran at 133 assets/s and ~441 KB device writes/asset); finished
  as-is: indexes built + ANALYZE (no VACUUM), DB 70 GB, +153.6 GB device writes.
- **C hold (50 users, 290 s): 23.6 acks/s, p50 930 / p95 1,800 / p99 2,800 ms vs the 200k-seed baseline 223.6 acks/s,
  p50 50 / p95 95 / p99 120 ms.** Ramp stopped at its first step (40 users, p99 8.1 s).
- Label: CONFOUNDED (concurrent CPU load from other jobs + cold 70 GB vs 1 GB shared_buffers); claim query 1.9 ms by EXPLAIN ANALYZE. Machine load avg 32.5 (vs 12.7) from other agents' jobs during the run; claim query itself is
  1.9 ms at 53M tasks; shard cold (70 GB vs 1 GB shared_buffers). Needs a quiet-machine rerun before it is quoted.
- Checker over 53.4M tasks: only the known seed I9 mismatch; all other invariants clean.
- 304/305 live check not run (one shard only). Split of a PB-sized shard not attempted.

### D — races
- `CORPUS_RACE_ROUNDS=1200 pytest tests/race` (`stress/results/D/*/pytest.log`, cpx-testpg RAM Postgres, 4 temp shards):
  9 passed in 1,140 s. **1,200 rounds × 1,000 concurrent claimers on one task = 1.2 M claims → exactly 1 winner per round;
  0 double-applied submits** across duplicate floods, lease-expiry/sweeper races, review/admin double-decide and fence races.
  (10,000 rounds was not run: ≈ 2.5 h at 0.92 s/round; 1,200 fits the ≤ 60 min budget.)

### E — chaos under load
- `E/20261130T173112Z` (10 faults) + `E/20261130T174331Z` (7 pod deletions + Redpanda stopped 180 s) +
  `E/20261130T183623Z` (314 bucket moves with 104 SIGKILLed movers). 4 shards, 6 pods, 50 users.
- **Headline: 14 scheduled faults (13 executed) + 104 mover crashes, 0 acknowledged writes lost (240,626 acks), every task
  final, outbox drained, checker 0 violations; infrastructure back in ≤ 30 s; client-visible recovery ≤ 24 s except the
  shard-0 kill (73 s, FINDING-304).** `docker kill` is a process crash (SIGKILL), **not** power loss.
- Errors seen: full-fleet 503 outages (304), 6 × 500 on a shard crash (305), 26 × 409 lease expiry during DB stalls
  (verified not applied writes).

### F — double labeling
- `F/20261130T175718Z` (4 shards, 50 users, 600 s, 20 % injected disagreement), measured from the DBs (`f_db.json`):
  **9.955 % double-labeled (77,970 labels; Wilson 95 % CI 9.75–10.17 %), agreement 79.6 %, 1,587 / 1,587 = 100 % of
  disagreements opened a dispute on both tasks.** Checker 0 violations.

### G — ingest
- `G/20261130T181*` (LocalStack + ffmpeg, ~1 KB JPEG): **1 worker (8 in flight) = 40.8 files/s; 2 workers 52 total; 4 workers
  52.6 total** (LocalStack/host bound). 50 % video mix (dedup by hash): 38.6 messages/s, 19.4 new assets/s.
- Projection (assumption: per-file cost dominates for files ≤ ~1 MB; byte costs not measured): 40 files/s/worker ≈ 3.5 M
  files/day/worker; 10 TB/day of 2 MB images = 5 M files/day ≈ 58 files/s ≈ 2 workers (+ headroom 3). For video (GB-sized
  files) the unit is bytes (download + SHA-256 + copy + MediaConvert), which this run does not measure.

## Findings (this phase)
| # | severity | one line |
|---|---|---|
| 300 | medium | API pod scale-down / keep-alive race → 502 (fixed: decisions #36; re-verified in B final + E2) |
| 301 | high | rebalancer throttle stalled the split under load (fixed: decisions #37; re-verified in B final) |
| 302 | high (deploy) | `deploy/api.Dockerfile` on main does not parse (CMD split without `\`) |
| 303 | low | split policy picks a near-arbitrary shard → 1024/2048/512/512 |
| 304 | high | one recovering shard / identity outage makes every API pod unready → full outage (38 s) |
| 305 | medium | shard crash mid-transaction → HTTP 500 instead of 503 |
| 306 | medium | metrics consumer rewrites its full JSON every 2 s → ~37 MB/s SSD writes |
| 307 | high (SSD) | 20M seed writes ~110 KB/asset to the SSD (≈ 8× estimate) → tripped the 2.5 TB soft cap |

## What held up
Poison payloads, duplicate-key floods, cross-bucket key reuse, lease-expiry edges (±300 ms), admin double-resolve storms,
empty-queue claim storms, slowloris, kill -9 of movers at every phase under load, cut-off during a rebalance, duplicated +
reordered event delivery, Kafka down 3 min, Redis/identity/shard kills, Toxiproxy latency/reset/timeout.

## Checker / harness notes (not product bugs)
- "quiescent" does not include consumer-group lag: I8 can report counter mismatches while the ladder is still consuming;
  rerun at `rpk group describe identity-ladder` TOTAL-LAG 0.
- Harness G hook passes flags `corpus.ingest synth` does not accept → `stress/attacks/g_ingest.py`.
- Harness E expects `chaos_events.jsonl`; chaos writes `faults.jsonl` → `stress/attacks/chaos_run.py` converts.
- metrics.json "duplicates" is only persisted when new ids arrive (stale counter).
- I2's OpenSearch/audit clauses untested: the admin and audit consumers were not running.

## Open risks
- Latency at PB-sized metadata and whether a 60k-row-per-bucket shard can split inside the 5 s fence budget are UNMEASURED.
- 304 (fleet-wide unready on one dependency) and 305 (500 on shard crash) are open; 302 blocks building the image from main.
- Throughput numbers are lower bounds dominated by this Mac's request path (Docker Desktop networking, Python API, host CPU
  shared with other agents); the shard itself never saturated (≤ ~2 of 8 CPUs).
- I2's OpenSearch/audit clauses never exercised (admin/audit consumers not running); clock skew between pods not testable
  in single-node k3d (only the best-effort lease cap uses the app clock; leases use DB now()).
- B's split policy (303) and the ladder consumer lag after outages (minutes) are untested at higher rates.

## SSD (disk ledger, device-wide incl. other agents)
- At breaker start: ~293 GB since baseline. Before the 20M seed: 639.6 GB (breaker phases A–G + attacks ≈ 347 GB, of which
  the metrics-consumer rewrite (306) was the largest share: phase averages exp-B 28, exp-E 31, exp-F 36 MB/s vs exp-D 2.8).
- 20M seed: +1,863.7 GB. **Now 2.512 TB since baseline; diskguard PAUSED at the 2.5 TB soft cap** (hard 2.9 TB, user's
  absolute limit 3 TB). Breaker phase total ≈ 2.22 TB.
- After the user's approvals (decisions #39/#40): idle gap +772 GB (not attributable), seed resume +68.9 GB,
  index build +153.6 GB, C runs +25.7 GB → **3.679 TB** at the end of C (device-wide, incl. other programs).
