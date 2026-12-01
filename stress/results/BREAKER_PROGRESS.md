# Breaker progress log (append after every step)

Conventions: python = `.venv/bin/python`; KUBECONFIG=/tmp/cpx-kubeconfig; PIDs I start are recorded in
`stress/results/breaker_pids.txt` (stop ONLY those). Docker 8 CPUs / 32 GB. Shards = real compose Postgres (fsync on) unless stated.

## Step 0 — orientation (2026-11-30)
- Read SPEC, contracts, decisions, handoffs. Advisor consulted.
- Checks: I9 denominator = label tasks WITH a label_versions row (backlog of unclaimed tasks does not skew it).
  Seeder mix assumed denominator = all label tasks (incl. 5% queued backlog) -> on the 20M seed expect
  ~0.105 vs 0.10 → likely I9 flag on C's seed (seeder/checker note, not product bug).
- Ingest synth CLI is `--n/--project`, harness G hook default uses `--files/--workers` -> wrapper needed.
- Consumer auto_offset_reset=earliest -> metrics consumer may start any time after a reset.
- Redpanda data lives in the container layer (survives restart, not `down`).
- Next: reset to clean 1-shard, write stress/attacks/backlog.py (stress project lease 6 s + queued tasks), smoke run.

## Step 1 — reset (done 15:38Z)
- Removed cpx-shard-1 + volume (label verified), `compose down -v`, `up -d`, `corpus.cli bootstrap --shards 1`,
  `corpus.ingest setup`, rollout restart cpx-api/cpx-relay.
- `stress/attacks/backlog.py --tasks 200000` → stress project 8bfcff22-… (lease_seconds=6, dl 0.10, spot 0.10).
- Host services (svc.sh, PIDs in breaker_pids.txt): sweeper, ladder, metrics consumer → stress/results/epoch-A/.
- Smoke A (2 pods) + checker with acks+metrics: 0 violations, quiescent. Pipeline OK.

## Step 2 — A (in progress)
- Run A1 `A/20261130T154309Z` (HPA min6/max8): stopped at 40u by 22×502 when HPA scaled 8→6 → FINDING-300
  (findings/300-api-scale-down-returns-502.md). Pin HPA min=max for A.
- Run A2 `A/20261130T154512Z` (6 pods pinned, pool 10): STOP p99 450ms at 80u. 40u≈200 acks/s p99≈100ms; 60u≈240 acks/s.
- Run A3 `A/20261130T154920Z`-ish (6 pods, CORPUS_POOL_MAX=30): no better (stop at 60u) → reverted pool to default.
- Diagnostic A4 (host uvicorn 8 workers on 16800, not k3d): ~330-380 acks/s at 60-80u, p99/s < 100ms until collapse at 80u.
- Bottleneck evidence (sidecar + waitsample): shard-0 uses 1.2-2.2 cores of 8; active backends 3-9, ~16 idle-in-transaction,
  waits mostly ClientRead/WALWrite/WALSync → shard NOT saturated; limiter = request path (Python API + Docker Desktop
  port-forward/hairpin, pod→host.k3d.internal DB RTT 0.6 ms) and host CPU (load avg 12-18 on 10 cores during runs).
- Sustain hold: F-shaped constant 50u 300 s on k3d 6 pods (running).
- Sustain hold `F/20261130T155620Z` (constant 50u, 297 s, 6 API pods pinned, pool default 10): **214 acks/s mean**
  (median 219), 424 req/s, request p99 (whole hold) 150 ms, p50 55 ms; per-second p99 median 131 ms, 10/297 s > 300 ms;
  1 error = 502 keep-alive race (FINDING-300 2nd trigger). Shard-0 avg 1.04 CPU of 8, xact 1232/s, 3.6 active backends;
  k3d node 2.9 CPU. Load avg 14.1 mean (max 17.6). Double-label rate in run 0.1002 (49,968 label submits).
- Checker over ALL epoch-A acks (191,924 acks, 11 run dirs incl. smoke/warm-ups/diagnostic) + metrics.json: **0 violations, quiescent**.
- HEADLINE A: 1 shard ≥ 214 acked actions/s at p99 150 ms, 0 lost/dup → ≈ 6,400 labelers/shard at 1 action/30 s (lower
  bound: shard ~13% of the Docker CPUs; API path saturated first). Host-API diagnostic ≈ 350 acks/s (≈ 10,500 labelers).
- Next: B (fresh reset).

## Step 9a — API attacks on the epoch-A stack (run dir stress/results/attacks/api-20261130T160244Z, checker 0 violations, quiescent)
- poison (22 body + header + ref cases): no 5xx; invalid → 400/404/409/422. Note (low, not filed): pydantic lax mode
  accepts lease_token "1" (string) and duplicate JSON keys (last wins). Raw curl: unicode/control-char idem keys → 400/404, no 5xx.
- dupflood 60 rounds × 40 concurrent submits on one lease: same key → 1 effect, identical bodies; same key/different
  bodies → winner replays + IDEMPOTENCY_CONFLICT; distinct keys → exactly 1 winner (20/20). 0 violations.
- idemcross: one key reused across 150 tasks: first use per bucket 200, reuse in same bucket 409 IDEMPOTENCY_CONFLICT (decisions #16).
- lease-edge (project lease 1 s, 151 rounds, offsets −0.3..+0.3 s, thief claiming 3,213 times): every submit sent after
  client-observed expiry rejected (LEASE_EXPIRED / LEASE_MISMATCH / INVALID_STATE), none accepted late; boundary clean.
- resolve-storm: 80 disputes × 30 concurrent resolves (5 admins, distinct keys, mixed decisions + same-key replays):
  exactly 1 winning key per dispute (80/80), losers 409 INVALID_STATE. (All winners were 'approve' → reject path not exercised here.)
- empty-storm: 420 claimers (6 procs) on an empty project → ~340 empty claims/s, server-side mean 64 ms; canary on the
  real project p50 34 ms (unchanged), p99 437 ms. Client (python httpx) bound; no errors, DBs idle.
- slowloris: 3,000 half-open connections to the ingress for 60 s (2,489 alive at end): canary p50 30 ms / p99 53 ms, 0 errors.

## Step 3 — B run 1 (`B/20261130T161407Z`; fresh reset, backlog 800k, 1 shard, 1 pod, HPA 1..8, rebalancer env in epoch-B/rebalancer.env)
- Pods 1→8→3 by HPA. Split shard-0→shard-1 decided 16:18:04 (pressure 1.30), first 256 buckets in 16 s, then
  THROTTLED for the whole peak → FINDING-301 (baseline from last-writer-wins apistats). Moves finished only in the
  drop phase: 2048 moves, fence p50 175 / p95 334 / p99 483 / max 1297 ms. Never reached 4 shards.
- acks/s by stage: base 29, peak 210 (60u). 17 errors (13×502, 504, 2 conn, 1 submit 409) — 16 near pod-count changes → FINDING-300.
- Checker (acks + metrics): 0 violations, quiescent. Rebalancer stopped afterwards.
- ORCHESTRATOR: fixers on 300/301; DO NOT rerun B until told fixes are merged + image rebuilt. Continue D,E,F,G,C,attacks.

## Step 4 — D races (`stress/results/D/20261130T164126Z/pytest.log`; cpx-testpg RAM Postgres = correctness only, not durability; 4 temp shards)
- `CORPUS_RACE_ROUNDS=1200 pytest tests/race` under diskguard: **9 passed in 1,140 s**. Claim storm: 1,200 rounds × 1,000
  concurrent claimers (4 OS procs) on one task = 1.2M claims → exactly 1 winner + 1 leases row per round (1,101 s, 0.92 s/round).
  Duplicate-submit floods (200-way, same/different keys, conflicting bodies, strangers), submit vs 1 s lease expiry vs
  sweeper vs re-claimers, reviewer/admin double-decide races, fence races, double relay → each ends with the full checker: 0 violations.
  FINDING-002 regression now PASSES (was strict xfail).

## Step 3b — B final (fixes for 300/301 merged: decisions #36/#37)
- `docker build -f deploy/api.Dockerfile` FAILS on main (CMD split over 2 lines without `\`) → FINDING-302.
  Workaround: built cpx-api:dev from a scratchpad copy differing only by a trailing `\` on line 12; `k3d image import`,
  `kubectl apply -f deploy/k3d/manifests/api.yaml` (preStop sleep 10, grace 45 s; pod cmdline verified
  `--timeout-keep-alive 120 --timeout-graceful-shutdown 25`), rollout restart api+relay.
- Fresh reset (removed provisioned cpx-shard-1 + volume by label check, compose down -v/up), bootstrap 1 shard, backlog 800k,
  host services restarted (epoch-B2), rebalancer env = epoch-B2/rebalancer.env (B1 env + fixer's throttle knobs).
- B final running: start 6u → 60u, 5×60 s ramp, peak hold 900 s, drop 300 s.
- **B final RESULT `B/20261130T170252Z`: 0 errors in 1,556 s** (0 during 296 s of live migrations, 0 within ±5 s of the 10 pod-count
  changes). Pods 1→2→3→5→6→8 (t=36…213 s) and back 8→5→3→2 (t=1311…1488 s). Shards 1→2 (t=171), →3 (t=372), →4 (t=540);
  3,584 bucket moves, fence p50 184 / p95 315 / p99 466 / max 1,739 ms. acks/s: base 34.5 → peak 196.6 (peak 264), p99 by stage
  ≤ 287 ms (ramp4) / 176 ms at peak. Load avg mean 13.4, max 20.3. Checker: 0 violations, quiescent.
  FINDING-300 re-check: PASS (no 502/504/conn on scale-down). FINDING-301 re-check: PASS (split completes under load, 1→2 in ~3 min).
  Throughput did not grow with shards: the box (API path / host CPU) is the limit, not the shard — say so in the report.
  New: FINDING-303 (low) final layout 1024/2048/512/512 (split picks near-arbitrary shard). Rebalancer stopped after the run.

## Step 5 — E chaos (post-B2 4-shard stack; shard-0 routed via Toxiproxy 16640 for the run then restored; 6 pods pinned; 50 users; lease 6 s)
- E1 `E/20261130T173112Z` (plan stress/attacks/plan_E.yaml, 600 s): 10 faults scheduled, 9 executed + recovered (infra
  recovery max 30 s), `api_pods` FAILED "no ready API pods" because all pods were unready at that moment (FINDING-304).
  89,795 acks; 5,006 unexpected errors: 4,665 claim 503 = two full outages (38 s after shard-0 kill, ~20 s identity stop)
  → FINDING-304; 6×500 on shard-1 kill → FINDING-305; 26 submit 409 = lease (6 s) expired while DB slowed/paused (correct).
  Client recovery per fault (stress/attacks/recovery.py → recovery.json): shard-0 kill 73 s (61 s zero-ack), identity stop 24 s,
  shard-1 kill 10 s, shard-2 pause 13 s, redis kill 6 s, redpanda restart 23 s (0 errors), toxics 0–10 s.
  Checker #1: 2×I8 counter mismatch → rerun after ladder caught up: 0 violations. CHECKER NOTE: "quiescent" does not include
  consumer-group lag, so I8 can false-positive while the ladder is still consuming (not a product bug).
- E2 `E/20261130T174331Z` (plan_E2.yaml, 480 s): 3× api_pods delete (2,3,2 pods) + Redpanda STOPPED 180 s.
  **0 errors**, 90,550 acks (FINDING-300 fix verified for pod deletion). Ladder caught up ~4 min after Kafka returned
  (lag 7,208 → 0 at ~100 ev/s). Checker: 0 violations.
- HEADLINE E: 14 faults injected (13 executed), 0 acknowledged writes lost (180,345 acks), every task final, outbox drained,
  infra recovery ≤ 30 s (Kafka outage 180 s by design), worst client recovery 73 s (shard-0 kill, due to 304).
  `docker kill` = process crash (SIGKILL), NOT power loss: the OS page cache/fsync'd WAL survive; no torn-write test.

## Step 6 — F (`F/20261130T175718Z`; 4 shards, 6 pods, 50 users, 600 s, --disagree 0.2, admin approves)
- From the shard DBs (stress/attacks/f_db.py → f_db.json), label submits in the window n=77,970, with a double_label child
  k=7,762 → **9.955 % (Wilson 95 % CI 9.75–10.17 %; 3σ ±0.32 pp around 10 %)**. Client-side (acks) 9.95 %.
- 7,767 consensus pairs: 6,180 agreed (79.6 %; injected disagreement 20 %), 1,587 disagreed, **1,587/1,587 = 100 %** have a
  consensus_disagreement dispute on BOTH tasks (admin dashboard).
- 100,308 acks, 0 errors. Checker 0 violations (first pass showed 1 I8 false positive while ladder lag > 0; rerun at lag 0 clean).

## Step 7 — G ingest (`G/20261130T181*`; LocalStack S3/SQS/DynamoDB + ffprobe/ffmpeg thumbnails + 4 real shards; load avg ~15)
- 2,000 × ~0.97 KB JPEG (96×64) per run, `corpus.ingest run --concurrency 8` per worker, 0 DLQ, all ingested:
  1 worker **40.8 files/s** steady; 2 workers 52.0 total (26.0/worker); 4 workers 52.6 total (13.2/worker) → plateau =
  LocalStack (single container) + host CPU, not the worker. Video mix (50 % clips, ~9 KB, 3 distinct → dedup by hash):
  1 worker 38.6 messages/s, 19.4 new assets/s (497 duplicates correctly skipped).
- (Harness G hook passes unsupported flags → wrapper stress/attacks/g_ingest.py; first attempt failed in my wrapper:
  create_project needs the JSON codec pool — fixed by using backlog.ensure_project.)

## Step 9b — invented attacks on the 4-shard stack (each ends with the checker at ladder lag 0)
- Cut-off during a rebalance (`stress/attacks/ladder_attack.py`): run a1 (script bug: dispute list capped at 1000 oldest →
  W never failed; still 632 bucket moves of W's buckets, 210 movers SIGKILLed mid-saga and re-driven, 0 failures);
  run a2 `stress/results/attacks/ladder-20261130T183446Z`: W standard→probation→cut_off under churn (20 moves, 6 killed); probation saga queued 40 / passed 39 / failed 1,
  cut-off saga queued 39 / passed 39; both done. Checker (I8 replay incl. cut-off rule) 0 violations on both.
- Mover crash under load: `E/20261130T183623Z` = 50 users 360 s + 3 parallel churn loops (`<repo>/stress/results/attacks/churn-20261130T183623Z/move_churn.json`):
  **314 random bucket moves, 104 movers SIGKILLed at random phases, 0 failed re-drives, 0 client errors, 60,281 acks**,
  all 4,550 migrations `cleaned`. Checker 0 violations.
- Duplicate + reordered delivery (`stress/results/attacks/kafka-replay-20261130T184439Z`): re-produced the last 30,000 events (6 partitions) in reverse order, shuffled in
  blocks of 50 → ladder counters unchanged (workers checks_passed sum 126,008, score_events 126,144 before = after),
  checker 0 violations. (metrics.json "duplicates" counter is only persisted when new ids arrive → stale; cosmetic.)
- 409 verification (advisor): `stress/attacks/unacked_keys.py` lists idempotency_keys applied since E1 start whose
  (worker,key) is in no acks file: 277 rows, ALL at run-end instants (17:31:07, 18:07:23, 18:42:28 = locust stopped with
  requests in flight) or in-flight at the moment of the query (18:53:38-41, all later found in the soak acks).
  **None inside E1's error windows** → the 26 submit-409s (and 500/conn) of E1 were NOT applied writes (consistent with
  LEASE_EXPIRED after the 6 s lease ran out during DB slow-down/pause). B1's single 409 epoch was reset → unverifiable.
- FINDING-306 (medium, SSD): metrics consumer rewrites its full 71-75 MB JSON every 2 s → ~37 MB/s of device writes
  (exp-F 36.4 MB/s avg vs exp-D 2.8). Explains most of this phase's SSD usage. For C, run the metrics consumer with a
  long write_interval via a stress/attacks wrapper.
- Soak `F/20261130T184934Z` (+ `attacks/soak-*` before/after): 35 users × 1,807 s on 4 shards / 6 pods: **261,904 acks,
  0 errors, max per-second p99 273 ms**; acks/s per 5-min slice 148.8 / 150.9 / 146.3 / 147.0 / 147.3 / 133.4 (last slice load
  avg 17.3 from background). API pod RSS 82–83 MiB before = after (no leak), relays 51–62 → 54–62 MiB, Redis clients 58 = 58;
  shard connections 20 → 34–47 (pools grew to steady size), shard RSS +0.3 GB (buffer cache). Checker 0 violations.
- Next: commit summaries, then C (reset → empty 1-shard baseline on post-fix image → 200k pristine seed + checker → reset →
  20M seed → [snapshot if free space allows] → A-shape → split attempt).

## Step 8 — C
- Reset (removed cpx-shard-1..3 + volumes after label check; compose down -v/up; bootstrap 1 shard).
- 200k pristine seed (`stress.seed generate --assets 200000 --budget-gb 2500` — the seeder's own default budget is the
  obsolete 300 GB target; 2.5 TB = user's soft cap, decisions #23): 23.8 s, 597,300 tasks, verify OK, **870.8 MB on disk =
  4.35 KB/asset**, WAL ~5.2 KB/asset. Checker (no run dir): only **I9 ×3** — 0.1053–0.1068 vs 0.10 per seeded project:
  the seeder's mix assumes denominator = all label tasks (incl. the 5 % queued backlog); I9 counts label tasks WITH a
  label_versions row → 0.1/0.95 ≈ 0.105. Seeder/checker mismatch, NOT a product bug. No I8 flag on seed workers.
- 20M projection from the measured 4.35 KB/asset: ~87 GB data + ≤ 24 GB pg_wal → snapshot (+87 GB) only if free space
  after the seed leaves ≥ 120 GB above the 100 GB floor.
- C baseline on the POST-FIX image (1 shard holding the 200k seed + 300k stress backlog, 6 pods pinned):
  ramp `stress/results/A/20261130T192749Z/`: acks/s by step 40u 194, 60u 246, 80u 289, 100u 310, 120u 323, STOP at 140u
  (p99 310 ms; 330 acks/s). Hold `stress/results/F/20261130T193049Z/` 50u × 296 s: **223.6 acks/s, p99 120 ms,
  0 errors**, load avg 12.7. Checker: only the 3 seed I9 flags (above); stress project clean.
  → Updated A headline on the fixed image: ≈ 310–323 acks/s at 100–120 users with p99 < 300 ms (≈ 9,300–9,700 labelers/shard).
- **20M seed: DISKGUARD SOFT CAP HIT — STOPPED, ASKING THE USER.** Started 19:38:57Z at 639.6 GB; device wrote
  1,863.7 GB in 3,542 s (526 MB/s steady) → 2.503 TB at 20:37:59Z → seeder SIGTERMed (exit 3, resumable),
  `stress/results/DISKGUARD_PAUSED` written. Stopped at 16,953,632 assets / 50,858,196 tasks (57 GB DB). → FINDING-307.
  Cumulative now 2.512 TB (soft 2.5 TB, hard 2.9 TB, absolute 3 TB). Pause NOT cleared; caps NOT raised.
  C (load at PB-sized metadata, split attempt, snapshot) NOT run. No breaker processes running; HPA restored to 1/8.
  Resume options for the user: (a) stop here; (b) allow ~0.35 TB more to finish the seed (≈ 3M assets × ~110 KB) — would
  end ≈ 2.86 TB, too close to the 2.9 TB hard cap with any load run on top → not recommended; (c) run C on the 17M-asset
  (51M-task, 57 GB) shard as-is: a 5-min A-shaped hold writes ~10–20 GB → ≈ 2.53 TB (needs the soft-cap pause cleared).

## Step 8b — resume request (orchestrator relayed the user's "finish the 20M seed"): NOT STARTED — would exceed the 2.9 TB hard cap
- Ledger now 2.512 TB → headroom to hard cap 2.9 TB = ~388 GB.
- Device bytes per asset during the stopped seed (disk_ledger vs seed progress): cumulative 24 KB/asset at 2.9M, 52 at 7.3M,
  73 at 10.9M, 87 at 13.6M, 98 at 15.9M, 102 at 17.0M; **marginal over the last 20 % = 171 KB/asset and still rising**
  (random-UUID btrees outgrowing memory).
- Remaining 3.05M assets × ≥ 171 KB ≈ ≥ 520 GB for the load alone, plus finalize (index rebuild of the dropped secondary
  indexes on 51M+ tasks + VACUUM) → well past 2.9 TB. Per the instruction "if anything would push past 2.9 TB, stop and
  report", I did not clear the pause and did not resume. The seed is still resumable.
- Note: the partial seed has its secondary indexes DROPPED (seeder defers them to finalize), incl. tasks_claim_idx, so C
  cannot be measured on the 17M shard without first building the indexes (estimated ~60–90 GB device writes; VACUUM
  skippable) — i.e. ≈ 2.6 TB, then a small A-shaped hold ≈ +15 GB. This needs the orchestrator/user to choose it.
- **ALERT (16:5xZ): `stress.diskguard status` = 3.276 TB since baseline (verdict "hard"), i.e. already PAST the user's
  absolute 3 TB limit.** The last ledger line is 2.503 TB at the 12:37 soft-cap stop; +772 GB were written device-wide
  while no breaker process ran (svc.sh status empty; no seed, no load) and no diskguard was recording. Not attributable
  from here (other agents' work, fixer worktrees/tests, compose unpause + k3d restart, the orchestrator's pytest on testpg
  started 16:52). I ran NOTHING further and touched no other process.

## Step 8c — user-run seed resume (stress/resume_20M_seed.sh, PIDs 73917/73920 not mine; caps soft 4.3 / hard 4.5 TB, decisions #40)
- Stopped itself on the **WAL tripwire** after 594 s: +156,224 assets / 468,672 tasks only (8 of 120 batches),
  **133 assets/s** (vs ~5,200/s before the pause), **WAL 71.9 KB/asset** (guard 10.7 KB; before the pause ~8 KB),
  ledger phase seed-20M-resume **+68.9 GB = ~441 KB device writes per asset**. Device tripwire did not fire (still in its
  20k-asset warm-up window when the WAL guard tripped... then interrupted). Total now **3.462 TB**, free 257 GB.
  Seed now at ~17.11 M assets / ~51.3 M tasks; secondary indexes still dropped.
- Likely cause: the restart lost the warm buffer cache; every batch now touches cold random pages of the uuid btrees
  (PK assets/tasks/leases/label_versions/ledger, UNIQUE(project, sha256)) → reads + a full-page image per page after
  each checkpoint. Projection at the measured rate: remaining 2.89 M assets × ~441 KB ≈ 1.27 TB and ~6 h → ≈ 4.7 TB > 4.5 TB hard cap.
- Per orchestrator instruction (seeder exit 3 → do not resume), NOT resumed. Reported via SendMessage.

## Step 8d — C on the ≈17.8M-asset shard (user ran stress/run_C_user.sh; caps soft 9.5 / hard 9.9 TB per user, decisions #40+)
- Index build + ANALYZE (no VACUUM, `stress/attacks/seed_finalize.py`): 1,725 s rebuild + 53 s ANALYZE/CHECKPOINT;
  DB 57 → **70 GB**; **17,812,864 assets / 53,435,892 tasks** (≈ 89 % of the 20M/60M PB target). Ledger phase
  seed-finalize **+153.6 GB** (device-wide; other programs were writing too).
- Redeployed main (aea621e) image, 6 pods pinned; C used seed-project-0 (lease set to 6 s) and its own seeded backlog
  (claims drain priority double_label/review first → acks were 6,151 double_label submits + 564 reviews).
- C ramp `A/20261201T021431Z`: **STOP in the first step (40 users): p99 8.1 s**; 21 acks, 34 errors.
- C hold `F/20261201T021504Z` (50 users, 290 s): **23.6 acks/s; p50 930 / p95 1,800 / p99 2,800 ms (max 10.4 s)**; 16 errors (submit 409
  in the first 5 s); vs baseline hold 223.6 acks/s, p50 50 / p95 95 / p99 120 ms (`stress/results/F/.../compare.json`).
  Every route ~1 s p50 (claim 780, submit 1,100, decide 980, disputes_list 490 ms).
- **Heavily confounded**: load average 32.5 mean during the hold (15-min avg 43) vs 12.7 for the baseline — other agents'
  CPU-bound jobs (`~/corpus/countfence` sim.bench renders, several at 40–75 % CPU each) ran at the same time. The claim
  query at scale is fast (EXPLAIN ANALYZE 1.9 ms, index-ordered), so the index path is not the cause; the shard is cold
  (70 GB vs 1 GB shared_buffers) and CPU-starved. A rerun on a quiet machine is needed to attribute the 10× drop.
- Checker (lag 0, 53.4M tasks): only the 3 known seed I9 flags (0.1059–0.1061; seeder mix vs checker denominator); I1–I8,
  I10–I12 clean. (A first checker attempt crashed mid-run; the immediate rerun completed.)
- 304/305 live kill check: NOT run — needs ≥ 2 shards; only shard-0 exists.
- SSD: 3.501 TB before finalize → 3.655 after → 3.679 TB after C (C runs ≈ +25.7 GB).

## Wind-down (orchestrator: no quiet-machine rerun; time is the priority)
- C stays labelled: **confounded (concurrent CPU load from other jobs + cold 70 GB vs 1 GB shared_buffers); claim query
  1.9 ms by EXPLAIN ANALYZE.**
- Stopped my sweeper, ladder and metrics consumer (svc.sh, recorded PIDs only); breaker_pids.txt now empty.
  HPA restored to min 1 / max 8. Compose `corpusplat` and k3d `cpx` left up and idle.
