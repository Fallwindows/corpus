# Orchestrator rulings on builder deviations (append-only log)

| # | Date | Module | Deviation | Ruling |
|---|---|---|---|---|
| 1 | 2026-11-30 | api | Header errors return 400 `BAD_REQUEST` (not in ErrorCode) | Accepted. |
| 2 | 2026-11-30 | api | Idempotency-Key not required on claim / admin create-worker | Accepted (claim is not an effect replayed by key; create-worker idempotent on worker_id). |
| 3 | 2026-11-30 | review | Admin-approved gold task writes no ledger row | Accepted — I11 (gold never in ledger) wins over §6 wording. |
| 4 | 2026-11-30 | review | Recheck reject adds export_exclusion even when work was never paid | Accepted — a bad label must never be exported. |
| 5 | 2026-11-30 | review | Emits `WorkReversed` when a reversal row is written | Accepted — event exists in events.json. |
| 6 | 2026-11-30 | review | `opensearch` arg ignored; dispute list always scans shards | Accepted for v0 (read model exists via events; wire later). |
| 7 | 2026-11-30 | tasks | MAX_ACTIVE_LEASES as self-healing Redis ZSET (review service has no Redis handle) | Decided by orchestrator, sent to router-tasks. |
| 8 | 2026-11-30 | events | Audit may contain a duplicated batch across restart; read model uses order-independent merge | Accepted — invariant checker counts audit lines distinct by event_id. |
| 9 | 2026-11-30 | ladder | Probation recheck limited to labels created ≤ not_before | Accepted (later labels are 100% reviewed at submit). |
| 10 | 2026-11-30 | ladder | "Additional bad" counted only recheck failures | Changed: also count confirmed rejections of labels submitted during probation. |
| 11 | 2026-11-30 | ladder | Gold labels rechecked on probation/cut-off | Changed: exclude gold (already checked vs gold answers); I8 updated. |
| 12 | 2026-11-30 | ladder | Cut-off rechecks labels probation already rechecked | Kept — user asked for ALL work rechecked on cut-off. |
| 13 | 2026-11-30 | ladder | Late approval after cut-off saga done escapes recheck | Fix: approval events for cut_off workers queue a recheck (idempotent). |
| 14 | 2026-11-30 | routing | with_bucket propagated raw DB errors (callers would 500) | Orchestrator edit: with_bucket applies map_db_error (UniqueViolation still unchanged). |
| 15 | 2026-11-30 | tasks | release emits LeaseExpired; failed gold emits DisputeOpened; follow-up tasks emit TaskCreated; comparer stored as name@version | Accepted. |
| 16 | 2026-11-30 | schema/idem | idempotency_keys PK lacked bucket → cross-shard key reuse made a later bucket move fail verification forever | PK → (worker_id, bucket, key); `idem.lookup(..., bucket=)` required; keys are per-bucket scoped. |
| 17 | 2026-11-30 | routing | Router gave up on WRONG_SHARD after ~1 s but fences may last up to 5 s → 503s during moves | Router retries until a 7 s deadline (min 5 attempts). |
| 18 | 2026-11-30 | rebalancer | Opt-in `fenced_recopy="diff"` (same end state + verification) | Accepted as opt-in; default stays full re-copy. |
| 19 | 2026-11-30 | infra | Test DB churn and swap wrote ~184 GB to SSD in 1.6 h | Test databases moved to a RAM-backed Postgres (`cpx-testpg`, 16531, tmpfs, fsync off — tests only; durability measured on the real shards). |
| 20 | 2026-11-30 | tasks/contract | FINDING-101: claim locked 8 rows to lease 1 → spurious 204 under concurrency | Claim locks ONE row (LIMIT 1) and excludes a fenced candidate then retries (≤4); behavior.md §3 updated. |
| 21 | 2026-11-30 | cli/ladder | FINDING-102: WorkerStatusChanged never published | Ladder process wires KafkaPublisher.publish. (API-embedded ladder only reads/creates workers; no status changes there.) |
| 22 | 2026-11-30 | common/ids | FINDING-100: lenient ref/sha parsing → 503 instead of 404 | Strict lowercase-hex regex for task/dispute refs and sha256. |
| 23 | 2026-11-30 | budget | User raised the SSD ceiling: "don't go over 3 TB" | diskguard soft 2.5 TB / hard 2.9 TB; full 20M seed allowed. |
| 24 | 2026-11-30 | machine | User chose to cap Docker at 8 CPUs for the breaker phase (other agent shares the Mac) | Apply `Cpus: 8` + Docker restart right before phase 4, when no agent is using the stack. |
| 25 | 2026-11-30 | tasks/review | FINDING-201: status read once before a 7 s retry window | Status re-read on every WRONG_SHARD attempt and re-confirmed before commit if older than TTL (StatusGuard). |
| 26 | 2026-11-30 | interfaces | FINDING-203 needs the replay flag from release | `TaskEngine.release` returns bool (replayed); API sets Idempotent-Replay. |
| 27 | 2026-11-30 | api | FINDING-202: connection errors → 500 | Mapped to 503 UNAVAILABLE + Retry-After: 1 (status cache + API backstop; note: any escaped OSError/TimeoutError is now 503). |
| 28 | 2026-11-30 | review | FINDING-205: unstorable inputs → 500 | Same validation as the task engine (422 / 409). |
| 29 | 2026-11-30 | consensus | FINDING-204 | Class-aware matching; comparer versions bumped to 2. |
| 30 | 2026-11-30 | ladder | FINDING-200: probation decided before probation-time reviews were confirmed | Outcome gated on no open probation-time labels and all rejection facts applied. |
| 31 | 2026-11-30 | db/routing | FINDING-251 (+FINDING-002): stale-router reads returned not-found | `assert_bucket_readable` / `bucket_read` on read paths → WrongShard → refresh+retry. |
| 32 | 2026-11-30 | rebalancer | FINDING-252/253 | Guarded abort under identity row locks (roll forward if switched); catch-up falls back to full pass on any integrity error. |
| 33 | 2026-11-30 | ladder/§4 | A probation worker's label sampled for double-labeling that AGREES is approved without a separate review | Accepted: blind agreement with an independent labeler IS a check (counts as check_pass); a disagreement goes to admin. |
| 34 | 2026-11-30 | api/cli | Unbounded Redis connections exhausted Redis at 1k concurrency | `max_connections` = CORPUS_REDIS_MAX_CONNECTIONS (default 64). |
| 35 | 2026-11-30 | events | FINDING-250 | Transient handler failures retry forever (no DLQ); dlq-replay command. |
| 36 | 2026-11-30 | api/infra | FINDING-300: 502s on HPA scale-down + keep-alive race | preStop sleep 10 s, grace 45 s, uvicorn keep-alive 120 s (> Traefik 90 s), readyz 503 on SIGTERM. |
| 37 | 2026-11-30 | rebalancer/§8 | FINDING-301: split stalled forever under load (last-writer-wins apistats + sticky baseline) | Per-process apistats aggregated (count-weighted, low-traffic ignored); throttle needs factor×rolling baseline AND absolute floor; **minimum-progress guarantee** deliberately relaxes §8 "never doubles latency" — liveness of a split wins (a shard that never splits is worse). |
| 38 | 2026-11-30 | api/rebalancer/events/seed | FINDING-302..307 | 302 Dockerfile `\`. 304 `/readyz` = ≥1 shard answers in 0.3 s (concurrent), identity not a readiness dependency (openapi.yaml updated). 305 connection death → 503 + Retry-After at API middleware; router `map_db_error` not yet using `is_connection_death` (open). 303 near-tie (10 %) split choice by bucket count, wired in `_maybe_split`. 306 metrics consumer writes O(new events). 307 seeder trips on device bytes/asset. |
| 39 | 2026-11-30 | user ruling | SSD at 2.51 TB / 3 TB | User: finish the 20M seed (≈ +0.35 TB → ≈2.86 TB), but first pause all heavy compute. k3d `cpx` stopped, compose `corpusplat` paused. Resume only when the user says so. |
| 40 | 2026-11-30 | user ruling | SSD counter 3.28 TB device-wide (≈0.77 TB from non-Corpus programs) | User, after being told finishing costs ≈0.6–0.65 TB more (device total ≈3.9–4.2 TB): **"Yes, go past 3 TB"**. Finish the 20M seed, build indexes, run C. New diskguard caps for this phase: soft 4.3e12, hard 4.5e12 (device-wide). |
| 41 | 2026-11-30 | user ruling | 20M seed resume tripped (≈441 KB/asset cold cache; remaining 2.89M ≈6 h) | User: **"the time is the bigger issue you can go up to 10 tb."** Do not finish 20M (time). Index the 17.1M-asset shard and run C there; diskguard caps soft 9.5e12 / hard 9.9e12. Capped steps are run by the user (agents are blocked from raising caps). |
