# Corpus backend: stress-test report

Date: 2026-11-30 to 2026-12-01 (UTC). Machine: one M1 Max laptop (10 cores, 64 GB RAM). Docker was capped at 8 cores.

Production would run on Aurora, EKS, S3 and MSK. Here every piece was replaced by a local stand-in: Postgres 16 containers for the shards and the identity database, LocalStack, Redpanda, OpenSearch and Redis. Kubernetes autoscaling (HPA and KEDA) ran in k3d.

**How to read this report.** Every number in a table was **measured on the laptop**, unless the row says **projected**. Raw sources:
- `stress/results/summary/` (`headline.json` records the source file and line of every value).
- `stress/results/BREAKER_PROGRESS.md`.
- `findings/`.

The experiments were run by a separate adversarial agent (the "breaker") that did not write the code.

**Background load.** Other jobs shared the machine throughout: Blender and simulation renders, and other agents' work. This mattered most for C, as explained in that section.

## Headline numbers

| # | What | Result |
|---|---|---|
| A | Capacity of 1 shard (6 API pods, 1 Postgres) | **310–323 acknowledged actions/s with p99 under 300 ms**, 0 errors, 0 lost or duplicated writes. The ramp stopped at 140 users, where p99 reached 310 ms. A 5-minute hold at 50 users ran at 223.6 acks/s with p99 120 ms and 0 errors. |
| A → labelers | At 1 action per 30 s per labeler | **≈ 9,600 labelers working at once per shard** (320 × 30). The first run, before the keep-alive fix, gave ≈ 6,400. This is a lower bound on a shared laptop. |
| B | Self-scaling demo, 1,567 s | Load went 6 → 60 → 6 users. API pods scaled **1 → 8 → 2** and shards split **1 → 2 → 3 → 4** without any manual step, with **3,584 bucket moves**. Result: **0 errors**, including 0 during the 296 s when moves were in flight. Write fence during moves: p50 184 ms, p99 466 ms, max 1.7 s. The invariant checker found **0 violations** over 226,916 acks. |
| C | Metadata at about petabyte size (17.8M assets, 53.4M tasks, 70 GB shard) | **Measured but confounded, not quotable as capacity.** Throughput fell to 23.6 acks/s (p99 2.8 s), against 223.6 acks/s on the small shard. The claim query itself takes **1.9 ms** at 53M tasks (EXPLAIN ANALYZE, index-ordered). The slowdown came from a cold cache (70 GB of data, 1 GB shared_buffers) and other heavy jobs on the machine (load average 32–43, against 12.7 for the baseline). The checker over all 53.4M tasks found 0 real violations. Details below. |
| D | Races | **1,200 rounds × 1,000 workers grabbing the same task: exactly 1 winner each round** (1.2M claims). Duplicate submits and submits after a lease expired were also covered; 9/9 race tests pass. |
| E | Chaos under load | **13 faults injected and 104 SIGKILLs of the bucket mover. Over 240,626 acks, 0 acknowledged writes were lost.** Faults included killed, paused and stopped Postgres containers, killed API pods, a stopped Redpanda, and Toxiproxy latency, reset and timeout faults. Clients recovered in ≤ 24 s, except a shard-0 kill at 73 s; FINDING-304 is the cause and is now fixed. |
| F | Double labeling | **9.955% of labels were double-labeled** (95% CI 9.75–10.17%; target 10%). **1,587 of 1,587 disagreements (100%) went to admin review.** Agreement rate on random synthetic labels: 79.6%. |
| G | Ingest (LocalStack + ffmpeg thumbnails) | **40.8 files/s for 1 worker**, plateauing at about 52 files/s with 2–4 workers. The plateau comes from LocalStack and the host, not the worker. 0 messages went to the dead-letter queue. |

## Experiment C in detail

| | Baseline (shard with 200k assets + 300k backlog) | C (17.8M assets / 53.4M tasks) |
|---|---|---|
| Hold, 50 users, 5 min | 223.6 acks/s | 23.6 acks/s |
| p50 / p95 / p99 | 50 / 95 / 120 ms | 930 / 1,800 / 2,800 ms (max 10.4 s) |
| Errors | 0 | 16 × submit 409 in the first 5 s (stale leases left by the warm-up) |
| Ramp | reached 140 users before p99 > 300 ms | stopped at the first step (40 users), p99 8.1 s |
| Host load average | 12.7 | 32.5 (15-minute: 43) |

**What it shows:**
- The data model and indexes hold at this size: the claim query runs in 1.9 ms with an index scan.
- Correctness holds: the checker found 0 real violations over 53.4M tasks. Three I9 flags come from the seeder's mix of double labels, not the platform.

**What it does not show** is the latency to expect in production. Two separate effects were in play, and they can't be separated without a rerun:
- The cache was cold: 70 GB of data against 1 GB of shared_buffers, on a laptop with no tuning.
- The host was overloaded by renders unrelated to Corpus.

In production, an Aurora writer would be sized to keep its working set in memory (an r7g.4xlarge has 128 GB). That is a **projection**, not something measured here.

**Next step to make C quotable:** rerun only the C hold on a quiet machine, after a warm-up pass and with shared_buffers at 8–16 GB. That takes about 15 minutes and writes almost nothing to the SSD, because the seed already exists.

The shard reached **17.8M assets, ≈ 89% of the 20M-asset target**. The last 2.2M were skipped to save time (decision #41).

## Projections to AWS (not measured)

| Quantity | Projection | Assumption |
|---|---|---|
| Labelers per Aurora shard | ≥ 9,600 working at once | Laptop A result. An Aurora writer has more cores and RAM than the 8 Docker cores here. |
| Shards for 50k labelers working at once | ≈ 6 shards | 9,600 each; the rebalancer adds them on its own, as B shows. |
| Ingest for 10 TB/day of 2 MB images | ≈ 2 workers, run 3 for headroom | 5M files/day ≈ 58 files/s, against 40.8 files/s per worker. KEDA scales them. |
| Media storage at 1 PB | S3 + CloudFront, outside our databases | Never stored in Postgres. |

## Bugs found by the breaker and their status

23 findings in total, in `findings/`.
- **Found while building (001–253):** fixed and covered by tests, except 102 (worker status changes not published), which is fixed only in the standalone ladder process; the ladder inside the API still has no publisher, so its test stays a known failure (xfail).
- **Found by the live stress runs (300–307):**

| # | Finding | Severity | Status |
|---|---|---|---|
| 300 | API returned 502 during scale-down (keep-alive race) | medium | Fixed; verified in B (0 errors) |
| 301 | Rebalancer throttle stalled the shard split under load | high | Fixed; verified in B (split 1 → 2 at 171 s) |
| 302 | `api.Dockerfile` CMD did not parse | high (deploy) | Fixed |
| 303 | Split policy chose a near-arbitrary shard | low | Fixed and wired into the rebalancer |
| 304 | One recovering shard made every API pod unready | high | Fixed with unit tests; **not checked live** (needs ≥ 2 shards; C ran on 1) |
| 305 | Shard crash mid-transaction returned HTTP 500 | medium | Fixed (now 503 + Retry-After) with unit tests; **not checked live** |
| 306 | Metrics consumer rewrote its file every 2 s (SSD wear) | medium | Fixed (append-only journal) |
| 307 | Seeder wrote ~110 KB/asset to the SSD | high (SSD) | Fixed (device-write tripwire) |

## Decisions I made on the user's behalf

These are in `docs/decisions.md`; please confirm or overrule them.
- **#9** Probation rechecks the labels created before probation. Labels submitted during probation are already 100% reviewed.
- **#10** "Additional bad" counts both recheck failures and confirmed rejections during probation.
- **#11** Gold-answer labels are not rechecked on probation or cut-off, because they were already scored against the answers.
- **#12** Cut-off rechecks everything, including labels probation already rechecked (the user asked for ALL work).
- **#13** An approval that lands after a cut-off saga has finished still queues a recheck.
- **#33** For a labeler on probation, a blind double label that agrees counts as a passed check.
- **#37** The rebalancer's minimum-progress guarantee may move buckets even while it is throttled, so a split can never stall forever.

User rulings: **#39** pause heavy compute; **#40** "Yes, go past 3 TB"; **#41** "the time is the bigger issue you can go up to 10 tb".

## SSD writes

The disk guard measures the **device-wide** write counter, so the totals include every other program on the Mac.
- **3.679 TB written since the baseline**, device-wide.
- About **0.77 TB of that came from programs other than Corpus**, measured while the Corpus stack was frozen.
- The final steps added:
  - Index build: +153.6 GB.
  - Load runs for C: +25.7 GB.
  - Seed resume before them: ≈ +0.2 TB.
- Free space at the end: 240 GB. Final verdict: ok.

The original budget was 3 TB. The user raised it to 10 TB because time mattered more (decision #41).

## Not done, or not verified

- **C is confounded** (see above). A quiet-machine rerun has not been done.
- **304/305 not checked live**, only in unit tests.
- **Router `map_db_error`** does not yet use the new `is_connection_death` check, and identity pool creation is serialised behind one lock. Both are follow-ups.
- **Frontends** (labeler PWA, admin dashboard) run against fake APIs. Each needs backend endpoints that don't exist yet; the gaps are listed in `web/labeler/` and `web/admin/` handoffs. The labeler sign-in is development-only.
- **Not tested on real AWS:** Aurora failover, Serverless v2 scaling, Karpenter, CloudFront signed URLs and AWS FIS chaos. These need a staging environment.
- `docker kill` simulates a process crash, not a power loss.
