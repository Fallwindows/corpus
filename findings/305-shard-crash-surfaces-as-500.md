# FINDING-305: a shard Postgres crash mid-transaction returns HTTP 500 INTERNAL (not 503 UNAVAILABLE)

**Severity:** medium (client contract: 500 is non-retryable, so a well-behaved client drops a write that it should
retry with the same Idempotency-Key; no data loss observed — checker 0 violations).
**Clause:** behavior.md §11 + decisions #27 (connection errors → 503 UNAVAILABLE + Retry-After: 1).
**Code:** `corpus/api/app.py` `observe` middleware / `map_db_error` (`corpus/common/db.py`) do not classify
`asyncpg.exceptions.AdminShutdownError` ("terminating connection due to unexpected postmaster exit"),
`asyncpg.InterfaceError` ("cannot call Transaction.__aexit__(): the underlying connection is closed") and
`asyncpg.exceptions._base.InternalClientError` ("cannot switch to state 12; another operation (2) is in progress")
as UNAVAILABLE.

## Observed — E run `stress/results/E/20261130T173112Z`
`kill_container cpx-shard-1` at 17:38:47Z → at 17:38:55Z six requests returned **500**: 3× claim, 2× submit, 1× release
(`locust_failures.csv`). Pod tracebacks (kubectl logs --timestamps):
```
unhandled error on POST /v1/tasks/t9489b…/submit
asyncpg.exceptions.AdminShutdownError: terminating connection due to unexpected postmaster exit
  File "/app/corpus/core/tasks/engine.py", line 392, in _submit_tx  -> outbox.emit
asyncpg.exceptions._base.InterfaceError: cannot call Transaction.__aexit__(): the underlying connection is closed
unhandled error on POST /v1/tasks/claim
  File "/app/corpus/core/tasks/engine.py", line 277, in _claim_on
asyncpg.exceptions._base.InternalClientError: cannot switch to state 12; another operation (2) is in progress
unhandled error on POST /v1/tasks/tc7c2…/release  (corpus/common/db.py:95 assert_bucket_active)
```

## Repro
Run E with a `kill_container` of any shard (plan_E.yaml or `python -m stress.chaos kill cpx-shard-1`) under 50 users;
grep `locust_failures.csv` for `500`.

## Expected
Any error that means "the database connection died / is unusable" maps to 503 UNAVAILABLE + Retry-After so the
client retries with the same key (safe: the transaction either committed — replay returns it — or rolled back).
