# Handoff: rebalancer (`corpus/rebalancer/`)

## What it is
| File | Content |
|---|---|
| `rebalancer.py` | `PgRebalancer(pools, provisioner, redis, settings=None, *, config=None, publisher=None, hook=None, clock=time.monotonic)` implements `Rebalancer` (`tick`, `move_bucket`) plus `move_bucket_outcome`, `run_forever(stop)` and `status()`. |
| `saga.py` | `Mover`: the §8 bucket-move saga, resumable from `bucket_migrations.phase`, with a per-bucket advisory lock. |
| `copy.py` | Copy passes (REPEATABLE READ source snapshot into a maintenance target tx), the `diff_pass` mode, per-table digests, and bucket deletion. |
| `policy.py` | Pure policy functions: `pressure`, `SustainTracker`, `choose_hot`, `choose_buckets`, `next_shard_id`. |
| `provision.py` | `LocalDockerProvisioner(settings=None)`, `AuroraProvisioner` (a documented stub), and `remove()` (deletes only its own labelled container and volume). |
| `config.py` | `RebalancerConfig`, a frozen dataclass. Every knob can be set with env `CORPUS_REBAL_<NAME>`. |
| `__main__.py` | CLI: `python -m corpus.rebalancer run [--interval 5] [--events-log P]`, `move <bucket> <shard>`, `status`. |

## The move saga (phase-by-phase guarantees)
Each step performs its effect idempotently and only then records the next phase, so a crash between the two just repeats the effect on resume. Every copy pass reads the source in one REPEATABLE READ read-only snapshot and writes the target in one maintenance transaction.

| Phase on resume | Re-established preconditions / effect | Guarantee |
|---|---|---|
| `planned` | Requires the target not to be `active`. Wipes stale target rows of the bucket (left by an earlier aborted or crashed attempt; the target does not own the bucket), then inserts `owned_buckets(b,'incoming',map epoch)`. | The target is clean and not routable. |
| `copying` | Re-inserts `incoming` if it is missing, then does a full copy pass and records `watermark = max(mod_seq)` from the snapshot. | All rows committed before the snapshot are on the target. |
| `catching_up` | Runs passes with `mod_seq > watermark` until a pass copies fewer than `catchup_min_rows` (at most `catchup_max_passes`). An integrity violation (FK or `disputes_one_open_per_task`, from out-of-order commits) falls back to a full pass (FINDING-253). Then it fences: `UPDATE owned_buckets SET state='fenced'` with `lock_timeout`, which waits for every FOR SHARE writer. | These passes are an optimisation only. After the fence no writer can touch the bucket on the source. |
| `fenced` | Re-fences on resume. Under a deadline (`fence_budget_s`, measured from the fence commit) it does a FULL re-copy (or `diff`, see below), then verifies per table: count, `sum(hashtext(ROW(pk)::text))`, and `sum(hashtext(row content without mod_seq/seq/published_at))`. ANY failure in this section rolls back: source unfenced, then target wiped (rows plus `incoming` row), then `aborted`. This covers a mismatch, an exceeded budget, a timeout or a dropped connection. | The target equals the source exactly, or the bucket is back to normal on the source. |
| switch | One identity transaction: check phase `fenced` FOR UPDATE, update the map to the target only if it points to the source, set epoch+1 and `routing_version+1`, and set `phase='switched'`. | `fenced` means not switched (abort is legal). `switched` means switched (roll forward only). |
| `switched` | Activates the target with the map's epoch (idempotent), emits `BucketMoved`, waits for the source outbox drain (`published_at IS NULL` = 0), then cleans up. Before deleting, cleanup checks again that the map points to the target, the target is active and the source is not active. It deletes all rows in reverse FK order plus the `owned_buckets` row in one maintenance transaction. | Nothing of the bucket remains on the source. |
| `cleaned` | Calling `move_bucket` again is a no-op. | — |

- **Abort order.** Under one identity tx holding the migration row FOR UPDATE (and the map row), re-check phase pre-switch and map → source; then unfence, wipe the target, mark `aborted`, commit. If the migration was switched meanwhile (advisory lock lost, another driver advanced it) the abort rolls forward instead (FINDING-252). `_set_phase` requires the expected predecessor phase. A crash in the middle of an abort leaves the migration live in `fenced`, and the next drive rolls it forward or aborts it again. This is tested.
- **One driver per bucket.** `pg_try_advisory_lock(0x52424C, bucket)` is held on a dedicated identity connection for the whole drive, so the CLI `move` and `run` cannot both drive the same bucket.
- **`move_bucket` retries.** An aborted migration is retried up to `max_attempts` times with new migration rows, after which it raises `MigrationError`. If the source outbox has not drained within `drain_timeout_s`, `move_bucket` returns with status `switched` and `tick()` finishes the cleanup later.
- **`tick()`.**
  - It first resumes live migrations: in-flight ones first, then `planned` ones in busiest-first order, at most `move_batch` per tick at `move_concurrency`.
  - It samples and publishes load, then decides a split only when no migration is live and the cooldown has passed.
  - Any exception is contained per bucket. After `max_drive_failures` failed drives, a pre-switch migration is aborted, so one bad bucket cannot block 1→2→4.
- **Split decision.**
  - It provisions `shard-N`, or reuses an active shard that owns 0 buckets (one provisioned before a crash).
  - It chooses half the hot shard's buckets and persists them as `planned` rows in `bucket_migrations`, so a restart resumes the split instead of re-deciding it.
  - Only one split runs at a time.

## Copy mechanics (schema traps)
- **Columns.** Explicit column lists come from `pg_attribute`, excluding generated columns (`tasks.pool`), `mod_seq` and `outbox.seq`. Rows travel as `to_jsonb(t)::text` and land through `jsonb_populate_recordset`, one statement per page of `page_rows`.
- **Task ordering.** `tasks` is streamed parents-first (recursive depth order) because of the non-deferrable self-FK. Pages are separate statements, so a parent always lands in the same statement as its child or an earlier one.
- **Dispute ordering.** `disputes` puts resolved rows before open ones, because `disputes_one_open_per_task` is checked per row.
- **Outbox.** Upserts on `event_id`, and the target assigns `seq`. `published_at = COALESCE(target, source)`, so a copy never un-publishes a row.
- **Upsert condition.** Every upsert uses `DO UPDATE ... WHERE (cols) IS DISTINCT FROM (EXCLUDED.cols)`, so a re-copy of unchanged rows writes nothing (no WAL).
- **`idempotency_keys`.** The upsert also requires `idempotency_keys.bucket = EXCLUDED.bucket`; see contract issue 1.

## Load policy and Redis
- **Pressure** = max(xact rate / `xact_capacity_tps`, active backends / `backend_capacity`, API p95 / `p95_target_ms`, API inflight / `inflight_capacity`, DB size / `size_capacity_bytes`).
  - The xact rate is the delta of `pg_stat_database` commits plus rollbacks.
  - API figures are aggregated per tick (one `SCAN {prefix}apistats:*`) over the router's per-process hashes `{prefix}apistats:{shard}:{proc}` (FINDING-301):
    - `p95_ms`: only processes with `count_10s >= apistats_min_count` (default 20) count, so the host sweeper (≈10 req/10 s) is ignored. `apistats_merge=weighted` (default) is the count-weighted mean of their p95s; `max` takes the worst. If no process qualifies, p95 is None and the component is skipped.
    - `inflight`: the SUM over all processes, i.e. the shard's total in-flight requests. Before FINDING-301 it was one process's figure, so size `inflight_capacity` for the whole fleet.
    - Shards with no per-process key fall back to the legacy single hash `{prefix}apistats:{shard}`, which older routers write. The min-count filter applies when that hash has `count_10s`. If the hash is absent too, the components are skipped.
- **Split trigger.** A shard splits when pressure > `split_high` continuously for `split_sustain_s`.
- **Bucket heat.** Per-bucket write counts come from outbox `seq` deltas: a PK range scan of at most `count_scan_max` rows per tick, decayed by `count_decay`. Every write path emits an outbox event.
- **`split_strategy`.**
  - `busiest_half` (the contract wording) moves the half of the buckets with the most writes.
  - `balanced` (snake partition) moves half the buckets and about half the load. Prefer it when load is skewed; with uniform hashing the two are identical.
- **Published keys.**
  - `SET {prefix}shardload:{shard} "<float>" EX shardload_ttl_s` is the format the router worktree already parses (`float(v)`).
  - Extra: hash `{prefix}shardstats:{shard}` with each component, plus `pressure` and `ts`, for the stress recorder and dashboards.
- **Throttle** (`policy.MoveThrottle`, FINDING-301). It applies while migrations are live, to the source and target shards.
  - **Baseline.** The `baseline_percentile` (default 0.2, a low percentile) of the aggregate p95 samples from the last `baseline_window_s` (300 s). Samples are recorded every tick, including before the split, but **only while not throttled**, so a slowdown caused by moving never becomes its own baseline. Samples age out even while throttled, so a sustained new latency level becomes the baseline after at most `baseline_window_s`.
  - **Throttled.** A shard is throttled when its aggregate p95 > `throttle_factor` × baseline **and** > `throttle_min_p95_ms` (250 ms). With no baseline or no p95 it is not throttled.
  - **Minimum progress.** While throttled, in-flight moves continue and `min_progress_batch` (8) new planned moves start whenever `min_progress_interval_s` (10 s) has passed since planned moves last started. These slots come on top of in-flight moves. A split therefore always completes. Fully throttled, it takes about ⌈planned / `min_progress_batch`⌉ × `min_progress_interval_s` (+ tick rounding): 2048 buckets at the defaults ≈ 43 min. That figure holds only if a batch finishes within the interval; when single moves are slower, raw move throughput is the limit.
  - **Contract note.** Minimum progress knowingly relaxes §8 "throttled so moving never doubles latency": liveness of a split under rising load wins over a strict latency cap. This needs an orchestrator ruling.
  - **Status.** `status()["throttle"]` shows `throttled`, per-shard `baseline_p95_ms` and the current aggregate `api_p95_ms`. Each throttled tick logs `throttled: API p95 {...} > Fx baseline {...} and > N ms; minimum-progress batch of K` (or `finishing in-flight moves only`).
- **Events.**
  - `BucketMoved` {bucket, from_shard, to_shard, epoch, fence_ms, rows} and `ShardProvisioned` {shard_id, reason} go to the injected `publisher`: an async callable, or an object with `.publish`, receiving an `EventEnvelope` with `shard_id="identity"` (bucket -1 for ShardProvisioned).
  - They are also appended as one JSON line each to `events_log_path`.
  - `event_id = uuid5(type:aggregate)`, which is deterministic. `BucketMoved` is emitted once per process. After a restart in `switched` it can repeat with the same `event_id` and `fence_ms=-1`, so dedupe on `event_id`.

## Tuning knobs (`RebalancerConfig`, env `CORPUS_REBAL_<UPPER>`)
| Group | Knob = default |
|---|---|
| Policy | `interval_s=5`, `split_high=0.8`, `split_sustain_s=30`, `split_cooldown_s=30`, `max_shards=8`, `split_strategy=busiest_half` |
| Pressure normalisers | `xact_capacity_tps=2000`, `backend_capacity=24`, `p95_target_ms=250`, `inflight_capacity=48`, `size_capacity_bytes=200e9` |
| Write counting and publishing | `count_decay=0.8`, `count_scan_max=200000`, `shardload_ttl_s=30` |
| Moving | `move_batch=64`, `move_concurrency=4`, `move_pause_s=0.02`, `page_rows=2000`, `catchup_min_rows=500`, `catchup_max_passes=8` |
| Throttle | `throttle_factor=2.0`, `throttle_min_p95_ms=250`, `baseline_window_s=300`, `baseline_percentile=0.2`, `min_progress_interval_s=10`, `min_progress_batch=8` |
| API stats | `apistats_min_count=20`, `apistats_merge=weighted` (or `max`) |
| Fence | `fenced_recopy=full` (or `diff`), `fence_budget_s=5`, `fence_lock_timeout_ms=2000`, `fence_attempts=3` |
| Drain and retries | `drain_timeout_s=60`, `tick_drain_wait_s=0.5`, `max_attempts=3`, `max_drive_failures=3`, `lock_wait_s=30`, `events_log_path=None` |

- **`move_concurrency`** must stay below the identity pool size (`CORPUS_POOL_MAX`, default 10). Each concurrent move holds one identity connection for its advisory lock, plus short identity queries.
- **Move throughput** is about 9 buckets/s at about 500 rows per bucket with `move_concurrency=4` (64 buckets in about 7 s, measured below). Splitting all 4096 buckets in half moves 2048, roughly 4 minutes, or longer under load or with bigger buckets. Raise `move_concurrency` and `move_batch` for the demo if needed.

## Provisioner
`LocalDockerProvisioner` works as follows:
1. Validates `shard-N` and the port 16540+N, which must be within 16540–16547.
2. If a container `cpx-shard-N` already exists, it must carry `com.corpusplat=1`; it is reused and started if stopped. Otherwise the port must be free (TCP probe) or it refuses.
3. Creates volume `cpx-shard-N-data` with the label.
4. Runs `docker run`: postgres:16, label, `127.0.0.1:PORT:5432`, the repo `deploy/postgres/postgresql.conf` bind-mounted read-only by absolute path, `shm_size 1g`, json-file log rotation (20m×2), a healthcheck, and the compose network (`label=com.docker.compose.project=corpusplat`) with alias `shardN` if present.
5. Waits for docker `healthy` AND a real TCP `SELECT 1` from the host.
6. Runs `apply_shard`.
7. Refuses to adopt a reused container that owns buckets but isn't registered (for example compose `cpx-shard-1..3`, which carry our label).
8. Upserts identity `shards(state='active')`.

It uses the docker CLI, not the SDK. `AuroraProvisioner` documents CreateDBCluster (Serverless v2), the waiter, CreateDBInstance (`db.serverless`), replica autoscaling, Secrets Manager, `apply_shard` and registration.

## Measured (this Mac, shared with other agents)
The machine load average was **31–81 on 10 cores** during these runs. That load came from other agents and is noted per run; absolute times are inflated and noisy.

**Concurrent acceptance** (16 writers, 64 buckets, all moved shard-0 → shard-1):

| mode | loadavg1 | rows/bucket | total move | fence p50 / p95 / p99 / max (ms) | writer blocked p99 / max (ms) | ops blocked >0.55 s / >1 s |
|---|---|---|---|---|---|---|
| full | 37.4 | ~529 | 7.2 s | 139 / 178 / 186 / 186 | 234 / 234 | 0 / 0 |
| diff | 31.5 | ~495 | 6.9 s | 124 / 154 / 174 / 174 | 172 / 172 | 0 / 0 |
| full (earlier run) | ~80 | ~500 | 15.2 s | 347 / 550 / 655 / 655 | — | — |

**Large bucket** (one bucket, 48,000 rows: 12k assets, 12k tasks, 24k outbox):

| mode | run 1 (loadavg ~50–60) | run 2 (loadavg ~47) |
|---|---|---|
| full | fence 7,406 ms | fence 1,353 ms |
| diff | fence 3,548 ms | fence 837 ms |

- The fenced window grows linearly with bucket size, outbox history included, and `diff` is about 1.6–2× shorter.
- Under heavy machine load, `full` exceeded the 5 s budget on a 48k-row bucket. With the defaults that bucket would abort 3 times and stay put, which is safe but not live.

## Deviations
None from the contracts:
- The constructor keeps the wiring signature; the extras are keyword-only after `settings`.
- `diff` re-copy is opt-in.

Notes:
- **Checksum expression.** It is `sum(hashtext(ROW(pk)::text))` (composite PKs need a row text) **plus** a row-content checksum. This is stricter than §8.
- **Abort and planning wipe target rows.** They delete a bucket's rows on a shard that does not own it. That is a row-count decrease outside a source-`cleaned` step, so I12's "counts never decrease" wording should allow it.

## Contract issues / coordination needs (for the orchestrator)
1. **The `idempotency_keys` PK `(worker_id, key)` has no bucket.**
   - Scenario: a client reuses one Idempotency-Key for two submits whose tasks are in different buckets on different shards. Both succeed, because each shard checks locally.
   - Moving one bucket onto the other's shard then collides on the PK. The guarded upsert refuses to overwrite, verification fails, and the migration aborts forever (safe, not live).
   - Same-shard reuse returns IDEMPOTENCY_CONFLICT instead, so behaviour depends on placement.
   - Fix options: PK `(worker_id, key, bucket)`, or the API scoping keys per task_ref.
2. **Fence budget vs router retry budget.**
   - §0's router gives up after 5 retries × 20–200 ms ≈ 0.55 s typical, ≤ 1 s. §8 allows a 5 s fenced window. Any fenced window over about 1 s surfaces to clients as 503 UNAVAILABLE, which threatens experiment B's "0 errors".
   - Measured: small buckets block writers ≤ 0.24 s (0 ops over 0.55 s). A 48k-row bucket fences for 0.8–7.4 s.
   - Recommend:
     - (a) a router retry budget ≥ the fence budget for WrongShard specifically (e.g. a 6 s deadline), or `fence_budget_s ≈ 1 s`;
     - (b) allowing `fenced_recopy=diff` (same end state; contract text says "FULL re-copy ... upsert");
     - (c) the stress harness reporting bucket row counts beside fence times.
3. **Outbox drain dependency.** Cleanup waits for the source relay (`corpus/events`) to publish every row of the bucket. If the relay isn't running for a shard, moves stay `switched` (served from the target, I6 "no rows on other shard" violated until cleaned). The breaker should run the relay during experiment B.
4. **Port 16547 conflict.** Earlier today another agent's container `cpx-seedtest-pg` was bound to 127.0.0.1:16547, which belongs to shard-7 under coexistence.md. It was gone when I re-ran and the real-docker test passed. If the seeder reuses 16547, a split to shard-7 will refuse (by design).
5. **Compose shards 1–3.** If the self-scaling demo starts compose with only shard-0 but `cpx-shard-1..3` containers (with data) linger from the `four` profile, the provisioner refuses to adopt them when they own buckets. The demo should `docker compose -p corpusplat down -v` first, or start from a fresh stack.

## Gaps
- The p95 merge is an approximation: a count-weighted mean of per-process p95s, not a true fleet p95. Per-process histograms would be needed for an exact figure.
- Per-bucket write heat counts the target's copy upserts as writes; this is minor.
- The pressure normalisers are guesses. Tune them from experiment A numbers.
- Merge on low pressure is out of scope (v0).
- Concurrent `tick()` processes are safe (advisory locks, persisted plan) but would duplicate policy work. Run one `run` loop.

## Tests
```
PYTHONPATH=$PWD <repo>/.venv/bin/python -m pytest corpus/rebalancer -q
```
Result: **18 passed** before FINDING-301; `test_throttle.py` adds 7. With `corpus/core/routing` and `-k "not provision_real"`: **39 passed, 1 deselected** in 207 s (rebalancer alone: about 105 s before this change) (with `-s`, the measured summaries print).

| Test file | Count | What it covers |
|---|---|---|
| `test_move_concurrent.py` | 2 | full and diff modes: 16 writers, 64 buckets. Exactly-once on owner for every acked row of every table, no phantoms, last-acked task and dispute states, I6 for all 4096 buckets, outbox published, events log. |
| `test_crash_resume.py` | 1 | Crash at 12 points: after each effect and between each effect and its phase record. Also abort and retry, and crashes mid-abort (2 points). An over-budget fence rolls back every attempt. Writers run throughout. |
| `test_outbox.py` | 2 | Seq collision with target-owned rows, publish state carried over, deferred cleanup until drain, a re-copy never un-publishes. |
| `test_policy.py` | 5 | Pressure components, sustain, a synthetic ramp → decision at t=40 s, busiest and balanced halves, and a DB-backed tick: provision (fake), 2048 planned, busiest moved first, no second split while live. |
| `test_failures.py` | 5 | A plain error under the fence unfences immediately; tick aborts a migration after 3 failures; the 48k-row bucket in both modes; CLI `move` and `status` as subprocesses. |
| `test_throttle.py` | 7 | Aggregation: the sweeper is ignored, inflight is summed, max mode. MoveThrottle: 8 pods plus a sweeper with very different p95s → no throttle, full speed; rising load → the split completes within the minimum-progress bound; a genuine 3× latency rise → `[0, 8]` per tick pair, and the baseline stays 100; the floor and missing data never throttle; the baseline ages out. DB plus real Redis (own temp prefix): real `ShardRouter` per-process keys → `tick()` moves 16 buckets in one tick; a 4× p95 → 12 buckets move as `[4, 0, 4, 0, 4]`. |
| `test_provisioner.py` | 3 | Refuses ports outside the range, bad ids and busy ports; a real `cpx-shard-7` on 16547 (temp identity), verified (schema, repo conf `max_wal_size=2GB`, label, binding, volume label, resume reuse), then removed with its volume. |

The DB tests use `temp_cluster` only and drop their databases. Disk writes are small: the largest is the 48k-row bucket, a few MB.
