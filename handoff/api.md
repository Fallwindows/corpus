# Handoff: api builder

## Built
- `corpus/api/app.py`: `create_app(settings=None, services=None)`; every route in openapi.yaml; `Services` dataclass;
  `build_services(cfg)` / `build_engine_stack(cfg)` (lazy imports); `presign(key)`; metrics; readiness.
- `corpus/api/__main__.py`: `python -m corpus.api --port 16800 --workers N` (refuses ports outside 16800-16819).
  Also runs as `uvicorn corpus.api.app:create_app --factory`.
- `corpus/api/fakes.py`: in-memory TaskEngine / ReviewService / AdminService / Ladder / Router, `make_fake_services()`.
- `corpus/cli.py`: `sweeper | ladder | relay | rebalancer | ingest | bootstrap --shards N`.
- Tests: `corpus/api/tests/test_http.py` (HTTP, fakes) and `test_cli.py` (sweeper loop, bootstrap on throw-away DBs).

## Test command / counts
`PYTHONPATH=$PWD <repo>/.venv/bin/python -m pytest corpus/api -q` -> 31 passed
(bootstrap tests need the dev Postgres on 16530, skip otherwise). Real Pg*/Redis/Kafka wiring is NOT exercised here.

## Decisions
- 400 header errors use code `BAD_REQUEST` (not in ErrorCode; openapi defines no 400 code). Validation errors -> 422 INVALID_PAYLOAD.
  Header deps run before body validation, so a missing header gives 400 even with a bad body.
- Non-admin on admin routes -> 403 `WORKER_NOT_ALLOWED`. Malformed task_ref -> 404 NOT_FOUND.
- `Idempotency-Key` is required on submit, decide, release, resolve. NOT required on claim, admin/workers (openapi lists none; create is idempotent on worker_id).
  X-Worker-Id is not required on GET admin routes / POST admin/workers; it is on resolve (admin_id).
- `WrongShard` escaping -> 503 UNAVAILABLE; any 503 carries `Retry-After: 1`. Unexpected -> 500 `INTERNAL`, logged with traceback, message generic.
- Presign: the engine must put S3 KEYS in `Lease.asset.thumb_url` / `media_url` (e.g. `thumbs/<sha>.jpg`, `orig/<sha>`); anything not starting with http(s):// is replaced
  by a 5-min presigned GET on bucket `{resource_prefix}-media` (path-style, creds default `test`/`test` for LocalStack). Engine owner: please confirm this convention.
- Release returns `{"task_ref","released":true}`; replays carry `Idempotent-Replay: true` (engine.release returns the replay flag, FINDING-203).
- Metrics (per-app registry, per process; with `--workers N` each worker has its own, scrape is per-process):
  `corpus_api_requests_total{route,method,status,shard}`, `corpus_api_request_seconds{route,method,shard}`, `corpus_api_in_flight`, `corpus_api_errors_total{code}`.
  `shard` is derived from the task_ref bucket via `router.shard_for_bucket` (claim: from the returned lease); `all` otherwise, `unknown` on lookup failure.
- `/readyz`: identity `SELECT 1` + at least one shard pool `SELECT 1`; 503 otherwise.
- `/v1/admin/routing` returns `{routing_version, shards:[{shard_id,state,buckets}], migrations_in_flight:[...]}` straight from identity tables.
- Admin disputes: OpenSearch client passed to PgAdminService only if `CORPUS_API_OPENSEARCH=1` (`opensearchpy.AsyncOpenSearch`, a guess); default None = shard-scan fallback.
- bootstrap: only initialises routing when `bucket_shard_map` is empty (re-run safe); `--force-routing` overrides. Demo project id is deterministic
  (`uuid5(DNS,"corpus-demo-project")`, schema `bbox` v1, name `demo-bbox`). Shard DSNs `127.0.0.1:16540+i/corpus`, identity `16530/corpus_identity` (override `--identity-dsn`).
  The databases themselves must already exist (compose creates them).

## Imports expected from parallel modules (exact)
- `from corpus.core.routing import ShardRouter` -> `ShardRouter(pools, redis, cfg)`, `await start()`, `await close()`, `shard_for_bucket`
- `from corpus.core.tasks import PgTaskEngine` -> `PgTaskEngine(pools, router, status_cache, cfg)`
- `from corpus.core.review import PgReviewService, PgAdminService` -> `(pools, router, status_cache, cfg)` / `(pools, router, opensearch, cfg)`
- `from corpus.identity import RedisStatusCache, PgLadder` -> `RedisStatusCache(pools.identity, redis, cfg)`, `PgLadder(pools, router, redis, cfg)`; ladder `run_forever(stop_event)`
- `from corpus.events import ConsumerRunner, OutboxRelay, KafkaPublisher` -> `ConsumerRunner("identity-ladder", handler, cfg)`, `KafkaPublisher(cfg)` (optional async `start()`/`close()`), `OutboxRelay(pools, publisher, cfg)`.
  CLI runs components via `run_forever(stop_event)` if present, else `start()` ... `stop()`/`close()`.
- `from corpus.rebalancer import PgRebalancer, LocalDockerProvisioner` -> `PgRebalancer(pools, LocalDockerProvisioner(cfg), redis, cfg)`; uses `run_forever(stop)` if present else `tick()` every 5 s.
- `from corpus.ingest import IngestWorker` -> `IngestWorker(pools, router, cfg).run_forever(stop)`
- redis client is `redis.asyncio.from_url(cfg.redis_url, decode_responses=False)`; if RedisStatusCache expects decoded strings, tell me.

## Gaps
- Nothing run against real Pg*/Redis/LocalStack (modules absent in this worktree); integration is the orchestrator's merge step.
- Claim presign cannot know which AssetView field holds a key vs URL beyond the http prefix rule above.
- No auth beyond headers (per contract).
