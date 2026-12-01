# Wiring contract — constructors and module ownership (FROZEN)

The composition root is `corpus/api/app.py` (api builder) plus `corpus/cli.py` worker entrypoints
(api builder). Until a module is merged, consumers build against these exact signatures (fakes in
tests are fine). All constructors take `settings: Settings` LAST with default `None` → `settings()`.

| Module (owner) | Class / function | Constructor / signature | Implements |
|---|---|---|---|
| corpus/common (orchestrator) | `Pools`, `bucket_tx`, `assert_bucket_active`, `maintenance`, `outbox.emit`, `idem.*`, `projects.get_project/create_project`, `ids.*`, `errors.*`, `migrate.*`, `testing.temp_cluster` | see source | — |
| corpus/core/routing (router-tasks) | `ShardRouter` | `ShardRouter(pools: Pools, redis: redis.asyncio.Redis \| None, settings=None)`; `await start()`, `await close()` | `Router` |
| corpus/core/tasks (router-tasks) | `PgTaskEngine` | `PgTaskEngine(pools, router, status_cache: StatusCache, settings=None)` | `TaskEngine` (+ `GoldAllocator` internally) |
| corpus/core/tasks/schemas.py (router-tasks) | `validate_payload(schema_id, version, payload)` | raises `InvalidPayload` | — |
| corpus/core/consensus (review-consensus) | `get_comparer(name)`, comparers `bbox_iou`, `classify_exact`, `segment_overlap`, `freeform_exact` | pure functions | `Comparer` |
| corpus/core/review (review-consensus) | `PgReviewService`, `PgAdminService` | `PgReviewService(pools, router, status_cache, settings=None)`; `PgAdminService(pools, router, opensearch=None, settings=None)` (`list_open_disputes` falls back to scanning shards when opensearch is None) | `ReviewService`, `AdminService` |
| corpus/identity (ladder-identity) | `RedisStatusCache`, `PgLadder` | `RedisStatusCache(identity_pool, redis, settings=None)`; `PgLadder(pools, router, redis, settings=None)`; `await ladder.run_forever(stop_event)` runs consumer + sagas | `StatusCache`, `Ladder` |
| corpus/events (events) | `OutboxRelay`, `KafkaPublisher`, `ConsumerRunner`, consumers | `OutboxRelay(pools, publisher, settings=None)`; `ConsumerRunner(group, handler: Callable[[EventEnvelope], Awaitable[None]], settings=None)` | `EventPublisher` |
| corpus/rebalancer (rebalancer) | `PgRebalancer`, `LocalDockerProvisioner`, `AuroraProvisioner` (stub) | `PgRebalancer(pools, provisioner, redis, settings=None)`; `LocalDockerProvisioner(settings=None)` | `Rebalancer`, `Provisioner` |
| corpus/ingest (ingest) | `IngestWorker` | `IngestWorker(pools, router, settings=None)`; `await run_forever(stop_event)` | — |
| corpus/api (api) | `create_app(settings=None) -> FastAPI` | lifespan builds everything above | openapi.yaml |

Modules NEVER edit files they do not own. Need a change in someone else's module or a contract?
Stop and report it in your handoff — the orchestrator coordinates.
