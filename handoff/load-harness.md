# load-harness handoff

Owner: `stress/**` except `stress/seed/**`, `stress/chaos/**`. Tests: `PYTHONPATH=$PWD .venv/bin/python -m pytest stress -q`
(20 tests, ~2 min; uses `stress/tests/fake_api.py` on ports 16810-16819 and a temp `CORPUS_RESULTS_DIR`).

**Clock:** every timestamp in every file below is epoch seconds UTC (`time.time()`), floats in acks/ledger/shape_log,
integer seconds in timeseries.

## Commands
```
python -m stress.diskguard baseline|status|clear-pause
python -m stress.diskguard run --phase NAME -- <cmd...>        # exit 3 soft cap, 4 hard/free floor, 2 misuse
python -m stress.run_experiment A --base-url http://127.0.0.1:16800 [--start-users 10 --step-users 10 --step-s 20 --max-steps 40 --stop-p99-ms 300]
python -m stress.run_experiment B --start-users 10 --ramp-steps 5 --step-s 30 --peak-hold-s 120 --cool-s 180   # peak = 10x start
python -m stress.run_experiment E --users 100 --duration 600 --chaos-cmd "python -m stress.chaos run ..."      # TODO chaos builder
python -m stress.run_experiment F --users 60 --duration 600 --disagree 0.2
python -m stress.run_experiment C ...      # seed-restore hook (env CORPUS_STRESS_SEED_RESTORE_CMD, default `python -m stress.seed restore --snapshot latest`) then A-shaped load. TODO seeder
python -m stress.run_experiment G          # hook env CORPUS_STRESS_INGEST_CMD, default `python -m corpus.ingest synth --files 2000 --workers 4 --out-json <run>/ingest.json`. TODO ingest
python -m stress.run_experiment D          # exits 5: races belong to tests/race
python -m stress.recorder merge --run-dir <dir>    # rebuild timeseries.csv after a crash
```
`--processes N` (locust worker processes, tested with 2) for high rates; pools are auto-enlarged to the plan's peak users x class weight (`size_pools`). Check `summary.json.locust_cpu_warnings`: > 0 means the generator saturated and the numbers are not shard capacity.
(workers are created via `/v1/admin/workers` by `prepare_workers`, ids = uuid5 of `worker/<kind>/<i>`, see `common.worker_uuid`;
`--no-prepare` if the seeder already did it). `--seed-cmd` is a TODO hook run before the load (project + assets + tasks must exist;
project id via `--project` / `CORPUS_STRESS_PROJECT`, default `common.DEFAULT_PROJECT_ID`).
`run_experiment` always re-executes itself under `diskguard run --phase exp-<X>`; there is no unguarded mode.

## Run directory `stress/results/<EXP>/<YYYYmmddTHHMMSSZ>/` (override root with `CORPUS_RESULTS_DIR`)
| file | contents |
|---|---|
| `acks.jsonl` | **I1 evidence**, run-dir root (`--run <run_dir>`). One JSON line per 2xx mutating response, appended AFTER receipt (single O_APPEND write; multi-process safe) |
| `timeseries.csv` | one row per second (merged) |
| `timeseries_infra.csv` | recorder's live rows (infra columns only) |
| `request_bins/bins-<pid>.jsonl` | per-process per-second request bins (counts, error codes, log-latency histogram) |
| `shape_log.csv` | `ts,stage,users_target,note` (stage changes; `STOP` row = adaptive stop reason; `END`) |
| `locust_stats.csv`, `locust_stats_history.csv`, `locust_failures.csv`, `locust_exceptions.csv` | locust's own CSVs (history is 1/s; its percentiles are a sliding window - use `timeseries.csv` for per-second percentiles) |
| `run_meta.json` | git sha, all args, plan (stages), host specs, started/ended/exit |
| `summary.json` | acks by kind, seconds, peak req/s, total errors, max p99, stop note; for F the double-label rate with 3-sigma |
| `locust.log`, `recorder.log`, `chaos.log` | logs (`VIOLATION ...` lines in locust.log = semantic violations, see below) |
Ledger/baseline/pause live in the results root: `disk_baseline.json` (exists; never overwritten), `disk_ledger.csv`, `DISKGUARD_PAUSED`.

### acks.jsonl columns
`ts, kind(submit|review|resolve|release), task_ref, task_kind(label|double_label|gold|review|recheck), worker_id, idem_key,
lease_token, http_status, label_id, review_id, dispute_ref, next_state, response_hash, replay_header, is_retry, attempt,
deliberate(null|late|double), group, pid`.
- `response_hash` = sha256 of the canonical parsed JSON body (sorted keys), so a replay compares equal to the first ack (I2).
- `replay_header` = server sent `Idempotent-Replay: true`. `is_retry` = client re-sent a key (503 retry or deliberate replay); `attempt`>1 = a 503/timeout retry with the SAME key.
- `next_state` = submit `next_state` / review `reviewed_task_state` / resolve `task_state` (F's double-label rate = share of first label acks with `in_consensus`).
- `deliberate=late` rows are late submits that were (unexpectedly) accepted: there should be none. `deliberate=double` + same `group` = the two concurrent submits (different keys: exactly one may be 200; same key: both 200 with equal hash).
- Retried-and-never-answered requests (timeout on every attempt) are NOT acked (the client never received a 2xx), as I1 requires.
- Ack `kind=resolve`: `task_ref` is the disputed task; `dispute_ref` set. `kind=release`: no ids.

### timeseries.csv columns (in order)
`ts, stage, users_target, users, req_s, ok_s, neg_s, err_s, err_by_code, acks_s, claim_empty_s, p50_ms, p95_ms, p99_ms, api_pods, api_pods_desired,
shards, buckets_per_shard, migrations_in_flight, outbox_lag, loadavg_1m, loadavg_5m, top_procs, ssd_bytes_since_baseline, free_bytes`
- **`acks_s` = acknowledged mutating actions per second (rows of `acks.jsonl` bucketed on int(ts)) = the "actions/sec" headline of experiment A** (it counts submits, reviews, resolves and releases; claims are NOT acked and `ok_s` also contains 204 empty claims). `claim_empty_s` = empty claims/s (starvation vs. health).
- `req_s = ok_s + neg_s + err_s`. `ok_s`: expected success (incl. 204 empty claim). `neg_s`: deliberate/expected non-2xx (409 late/double/lost dispute races, 429). **`err_s` = anything unexpected**, which is the "any error appears" criterion of A; `err_by_code` = JSON `{"503":3,"conn":1,"late_accepted":1,...}` (`conn` = connection error/timeout; semantic violations appear under their own code).
- `p50/p95/p99_ms`: this second's latency over all completed requests that got a response (log-histogram, ~2.5 % bucket error), blank if no requests.
- `users` = locust users currently spawned (sum over processes), `users_target` = shape target, `stage` from the shape log.
- `api_pods` = kubectl `readyReplicas` of `deploy/cpx-api` in context `k3d-cpx` (every 5 s, 3 s timeout) else live count of `--api-pids` else blank; `api_pods_desired` = spec.replicas. `shards`, `buckets_per_shard` (JSON), `migrations_in_flight` come from the identity DB (`bucket_shard_map`, `bucket_migrations`) when reachable, else from `GET /v1/admin/routing` (X-Admin: 1) if its shape is recognised, else blank; `outbox_lag` = sum of unpublished outbox rows over active shards (needs identity DB reachable; blank otherwise). Blank, never a crash, when a source is missing.
- `top_procs` = JSON of top-3 non-corpus processes by CPU% (processes matching corpus-platform|corpusplat|cpx-|stress.|locust|uvicorn|docker/vm names are treated as ours and excluded); `loadavg_*` machine-wide. Docker's VM (`com.apple.Virtualization.VirtualMachine`, `com.docker.*`) is excluded as "ours", so heavy Docker CPU does not show up here: read `loadavg_*` for that.
- `ssd_bytes_since_baseline` refreshed every 5 s (blank if no baseline).

## Behaviour of the users (locustfile.py)
Claims are NOT acked (not a mutation; no lease-table I-check needs them) and are sent without an Idempotency-Key (openapi lists none for claim although its description says every mutating route needs one: contract ambiguity, harmless to add a key if the API wants it).
Labeler: claim -> think -> {release 2 % | late submit 1 % (sleeps past `expires_at`+0.4 s, capped by `CORPUS_STRESS_LATE_CAP_S`; expects 409) | concurrent double submit 2 % | normal submit, then replay of the same key 5 %}. 503/timeouts are retried with the SAME key (up to 8). Reviewer: claim role=reviewer -> decide (reject rate configurable). Admin: list disputes -> resolve one at random (409 on a lost race is "neg"). A worker that gets 403 WORKER_NOT_ALLOWED (cut off by the ladder) is NOT an error: it is counted as `neg` with code `403_blocked`, logged to `blocked_workers.jsonl` (summary `blocked_workers`) and the user continues as another pool worker. Reviewer/admin reject rates default to **0** (`--reject-rate`, `--admin-reject`) because admin-confirmed rejects drive labelers to probation/cut_off (behavior.md 7) and would change the population under test. Payloads are deterministic per asset id, so honest blind double labels agree; `--disagree p` flips a fraction of double_label answers (controlled agreement rate for F). All behaviour knobs are env vars (docstring of `locustfile.py`) and `run_experiment` flags.
Semantic checks reported as errors (code in `err_by_code`, `VIOLATION` in locust.log): `late_accepted`, `double_submit_both_accepted`, `double_same_key_bodies_differ`, `replay_mismatch`.

## Decisions / assumptions to review
1. `/v1/admin/routing` response shape is unspecified in openapi; the recorder parses `shards: [{shard_id, state, buckets|bucket_count}]` + `migrations_in_flight` (int or list). The fake returns exactly that. Real API owner: please match or tell me.
2. The identity DB is only read (never written) by the recorder; port 55432 DSNs are refused.
3. diskguard compares the DELTA from the baseline (raw counter is ~1e12), clamps a backwards counter to 0, fails closed (soft pause) after 6 consecutive unreadable samples, exits at the first sample if already over a cap even for a trivial command, and refuses to run while `DISKGUARD_PAUSED` exists (`clear-pause` only after the user says continue). Hard stop command is `docker compose -p corpusplat stop` (override `CORPUS_DG_STOP_CMD` - tests do).
4. Experiment A "any error" uses locust's failure count of *unexpected* results only; adaptive stop checks locust's sliding 10 s p99 (single or distributed master).
5. Not verified against the real API (not merged): all route/field names follow openapi + interfaces.py. Not exercised: `--processes > 1`, kubectl path with a live cluster, DB sampling, experiments C/E/G hooks (no seeder/chaos/ingest yet).
6. `run_meta.json["args"]` contains the whole CLI namespace; invariant checker should read `acks.jsonl` + `shape_log.csv`.

## Resuming after a soft pause
DISKGUARD_PAUSED means ask the user. To continue: `python -m stress.diskguard clear-pause` AND raise `CORPUS_DG_SOFT_BYTES` (the guard trips on its very first sample while still over the cap).

## Coordination needs
- **seeder: create the stress project with a SHORT `lease_seconds` (e.g. 5-8 s).** The late-submit and expiry paths only run when the lease expires within `CORPUS_STRESS_LATE_CAP_S` (20 s); with the default 600 s lease they silently become normal submits (experiment D-style lease-expiry coverage then comes only from tests/race).
- seeder (`stress/seed`): provide project + gold/label assets so a run can start; either create workers itself (then use `--no-prepare`) or leave it to `prepare_workers`; provide `python -m stress.seed restore --snapshot latest` for C.
- chaos (`stress/chaos`): command for E (`--chaos-cmd` / `CORPUS_STRESS_CHAOS_CMD`), started `--chaos-offset-s` (30) into the load; it should log its injection timestamps (epoch) to `<run>/chaos_events.jsonl` (not yet consumed by anything).
- api: `/v1/admin/routing` shape (see 1); metrics extractor/video agent: use `timeseries.csv` + `summary.json` as above.
