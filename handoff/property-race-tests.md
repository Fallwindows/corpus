# Handoff — property-race-tests

Independent adversarial tests: invariant checker (I1–I12), Hypothesis stateful machine, and
multi-process race tests against the REAL services (PgTaskEngine, PgReviewService,
PgAdminService, PgLadder/RedisStatusCache, ShardRouter, corpus.rebalancer, OutboxRelay,
KafkaPublisher, MetricsCounter). Written from spec/contracts/code only (builder handoffs not read).

## Run

    PYTHONPATH=$PWD .venv/bin/python -m pytest tests/invariants tests/property tests/race -q

Needs the compose stack: RAM test Postgres 127.0.0.1:16531 (temp clusters, decisions #19),
Redis 16379, Redpanda 16092 (one relay test). Knobs (env):

| var | default | meaning |
|---|---|---|
| `CORPUS_RACE_ROUNDS` | 200 | claim-storm rounds (breaker: 10000) |
| `CORPUS_RACE_CLAIMERS` | 1000 | concurrent claimers per round |
| `CORPUS_RACE_PROCS` | 4 | OS processes the claimers are spread over |
| `CORPUS_PROP_EXAMPLES` / `CORPUS_PROP_STEPS` | 25 / 40 | Hypothesis bounds (coverage floors only enforced at ≥ these) |
| `CORPUS_PROP_TRACE=1` | off | print every stateful step |
| `CORPUS_TEST_SPREAD=1` | off | spread shards over compose shard servers 16540–16543 (SSD; keep short) |

## Invariant checker

    python -m tests.invariants.check --identity <dsn> [--run <run_dir>] [--json out.json]
        [--metrics metrics.json] [--audit-bucket cpx-audit [--aws-endpoint URL]]
        [--prev-counts previous_report.json] [--no-probe] [--strict-extra]

    from tests.invariants.check import check
    rep = await check(identity_dsn, run_dir=None, prev_counts=None, probe=True,
                      metrics_path=None, audit_bucket=None, aws_endpoint=None)
    rep.ok / rep.violations / rep.extra / rep.notes / rep.by_invariant() / rep.to_json()

Exit code 0 iff zero I1–I12 violations (and zero extra with `--strict-extra`).

* **Inputs.** Shards = identity `shards` (active/draining). Run dir (all optional, tolerant):
  `acks*.jsonl` — both this suite's AckLog and the load harness's literal format
  (`stress/common.py` + `stress/locustfile.py::ack`: kind, worker_id, idem_key, http_status,
  response_hash, replay_header, …; tested in `test_norm_ack_accepts_the_load_harness_format`);
  non-2xx and torn lines ignored; `metrics.json` (or any `*.json` with `event_ids`, or
  `--metrics`) **unioned with** `<file>.journal`; audit lines from `audit/**/*.jsonl`,
  `audit*.jsonl` or straight from S3 (`--audit-bucket`), distinct by event_id (decisions #8);
  `counts.json` (a previous report) for I12 row-count monotonicity.
* **How.** Set-based SQL per shard, shards in parallel; acks / metrics ids / audit ids are COPYed
  into TEMP tables and anti-joined; I9/I11 use hash joins (no per-row subplans). I8 replay reads
  identity score_events; status changes ordered by `detail.status_version` (not created_at), each
  justified by its triggering fact (same source_event_id) or its saga outcome
  (`uuid5(saga_id,'outcome')`, additional bad = saga.failed + check_fail tagged
  `probation_saga`, decisions #10); counters must equal fact counts.
* **Scale.** `python -m tests.invariants.scale_check 1000000` builds one shard with 1M approved
  label tasks (+1M leases, labels, ledger rows, outbox rows) and times the checker: see Runtime.
* **Output.** `violations` = I1–I12 exactly as invariants.md words them (plus: I1 also checks
  replay-only acks — a client that timed out may only log the replay; I3 also compares the acked
  lease_token with the accepted label's token, and claim acks must match a `leases` row of that
  worker). `extra` (`X-…`, not invariant failures): label created after its lease expired, open
  dispute on a non-disputed task, ledger crediting someone other than the labeler,
  reviews.labeler mismatch, audit completeness, saga passed+failed > queued. `notes`:
  quiescence (live migrations, running sagas, live leases, outstanding cut-off rechecks) and
  coverage gaps.
* **Interpretations.** Live migration / running saga / unexpired lease = "not quiescent" (note),
  not a violation. `recheck_pending` counts as "still in review" for the I8 cut-off rule.
  I9 = 3σ + 0.5 continuity, skipped (note) when n·min(p,1−p) < 5 for 0<p<1. I11 "ever approved" =
  state approved/recheck_pending OR has a recheck child. I2 replay grouping is per
  (worker, bucket, key) (decisions #16). I12 probes UPDATE/DELETE on one row per append-only table
  inside a rolled-back transaction (expects P0001) + pg_trigger enabled check.
  **Not checked:** the I2 OpenSearch doc-version clause (no OpenSearch input).
* **Self-test.** `tests/invariants/test_check.py`: a clean real run (labels, double labels,
  reviews, rejections, admin, probation + cut-off sagas) passes; then ONE seeded violation per
  invariant must be reported (I1 lost / replay-only; I2; I3 ×3; I4; I5; I6 ×2; I7 + journal
  union; I8 ×4; I9; I10 ×2; I11; I12 trigger + row decrease) + harness-format parsing + CLI.

## Test inventory (33 tests: 32 pass + 1 strict xfail)

| file | tests | what |
|---|---|---|
| tests/invariants/test_check.py | 23 | checker clean pass + negatives (above) |
| tests/property/test_stateful.py | 1 | RuleBasedStateMachine, 25 examples × ≤ 40 steps. Rules: claim, work (claim+submit), submit valid / invalid payload / replay / conflicting replay / stale token, release, expire (+sweep), review approve/reject, review_work, reject_flow (label → review reject → admin → pump), admin resolve (+ same-key replay, + second key → INVALID_STATE), ladder delivery (duplicated + reordered) + sagas, bucket move via real `corpus.rebalancer`. The model predicts every response (token, error code, next_state, replay body, parent state) and the DB state of every task after every step; rates drawn from {0,1} so outcomes are deterministic; full checker at teardown; coverage floors (submit, review, resolve, move, pump, recheck) fail the test if the interesting paths stop being reached. |
| tests/race/test_claim_storm.py | 1 | 1,000 claimers × 200 rounds on one task over 4 OS processes: exactly one winner per round, exactly one leases row, no non-contract error |
| tests/race/test_submit_races.py | 2 | 200-way submit floods across 4 processes (same key → 1 OK + identical replays; distinct keys → 1 OK + INVALID_STATE; same key two bodies → winner's replays + IDEMPOTENCY_CONFLICT; strangers → LEASE_MISMATCH); submit vs 1 s lease expiry vs sweeper vs re-claimers |
| tests/race/test_review_admin_races.py | 2 | stale vs fresh reviewer on one review task with opposite decisions (exactly one review row); one reviewer 8 keys; two admins opposite resolutions; one admin same key ×10 |
| tests/race/test_fence_relay.py | 2 | 40 workers claim/submit through 5 real rebalancer moves of their bucket (fenced window widened by a hook; client retries 503 with the same key); two OutboxRelays at once → real Redpanda → real MetricsCounter → I7 |
| tests/race/test_findings.py | 2 | FINDING-001 regression (fixed upstream), FINDING-002 (xfail strict) |

Every race/property test ends with the full checker (zero violations AND zero extra). Any
exception from a service that is not a `CorpusError` is recorded as `UNEXPECTED` and fails the
test (decisions #14).

Helpers: `tests/invariants/harness.py` (env with the real stack, AckLog, seeding,
`expire_leases` clock simulation, sweep/relay/Pump, `run_scenario`), `tests/invariants/procs.py`
(spawned child processes, each with its own loop/pools/router/services, barrier-synchronised).
The §8-literal test-side bucket mover was removed once `corpus.rebalancer` merged.

## Runtime

Final run on the final tree (merged main @ efe191d), shared machine with other agents' load:
**32 passed, 1 xfailed in 637 s (10.6 min)**.

| test | s |
|---|---|
| race/test_claim_storm (200 rounds × 1,000 claimers, 4 procs) | 424 |
| race/test_fence_relay::claims_and_submits_during_bucket_fence | 57 |
| property/test_stateful (25 × 40, quiescence drain per example) | 50 |
| race/test_submit_races (both) | 13 |
| race/test_review_admin_races (both) | 10 |
| race/test_fence_relay::outbox_relay_double_run_real_kafka | 5 |
| invariants/test_check (23, shared module cluster) | ~35 |

Checker alone: 0.2–0.5 s on test clusters; **20 s on a 1M-task shard** (1M each of tasks,
leases, labels, ledger rows, outbox rows; `tests/invariants/scale_check.py`), linear in rows, shards
in parallel. Without the claim storm (`CORPUS_RACE_ROUNDS=20`) the suite runs in ~4 min.

## Findings

* **FINDING-001** — RESOLVED (duplicate of FINDING-101, fixed by decisions #20): §3 claim locked
  up to 8 rows to lease one → spurious 204 under concurrency (23 of 40 concurrent claimers in one
  race run). Repro kept as a regression test.
* **FINDING-002** — OPEN, low (`findings/002-lease-cap-forgets-leases-after-bucket-move.md`):
  `_lease_is_live` reads the task on the router's cached shard with no ownership check, so within
  the routing-refresh window after a bucket move it drops live leases from the MAX_ACTIVE_LEASES
  ZSET and grants a 4th lease. Found by the state machine; deterministic repro
  `tests/race/test_findings.py::test_finding_002_…` (xfail strict).

## Notes for the orchestrator (not filed as findings)

* **Probation vs double labeling (contract gap).** §2 / ruling #9: every new label of a probation
  worker is reviewed; but §4 checks `u < double_label_rate` first, so a sampled probation label
  goes to consensus and, if it agrees, is approved without review — and it is outside the
  probation recheck window (created after not_before). Code follows §4.
* **Unbounded Redis pools.** `aioredis.from_url` in the composition root has no max_connections;
  ~1,000 concurrent requests per process exhausted the shared Redis ("Too many connections" from
  RedisStatusCache) in an early harness version. The harness now uses BlockingConnectionPool(32).
* The ladder held up under duplicated + reordered + delayed delivery (seeded chaos pump, 4 runs):
  zero violations, exact counters, sagas terminated.
* Fence race: 165 submits landed inside fenced windows across 5 moves; all completed (some after
  a client retry with the same key) — no lost acks, no stray rows, I3 claim acks all matched.
* Claim storm ≈ 1.5–2.5 s/round on this shared machine (losers scan all 4 shards), so the CI
  default (200 rounds) dominates the suite; the 10k-round breaker run takes hours.
