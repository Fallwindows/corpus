# FINDING-202: identity DB unreachable on a status-cache miss gives HTTP 500 INTERNAL instead of 503 UNAVAILABLE

**Severity:** low-medium. During an identity outage, clients get a non-retryable-looking 500 with no `Retry-After` on every status-cache miss, which happens at least once every 5 s per worker. Chaos runs that kill identity will see 500s.

**Contract violated:** `corpus/common/errors.py` / behavior.md §11 / openapi: `UNAVAILABLE` (503) = "shard/identity unreachable; client may retry same key". decisions.md #14 intended that callers get contract errors and not raw DB errors.

**Where:** `RedisStatusCache.get` (`corpus/identity/cache.py` 47-48) queries `self.identity` with no error mapping, and none of its callers map the error either:
- `PgTaskEngine.submit` `corpus/core/tasks/engine.py:305` (outside `with_bucket`/`_mapped`)
- `PgTaskEngine.claim` `engine.py:217` (only `get_project` is wrapped in `_mapped`; the project is cached for 30 s, so the status read is the one that fails)
- `PgReviewService.decide` `corpus/core/review/service.py:113`
- also `PgLadder.get_worker` / `create_worker` (`/v1/workers/me`, `/v1/admin/workers`)

The API's last-resort middleware turns the raw `ConnectionRefusedError` / `OSError` into `500 INTERNAL`.

**Reproduction (CONFIRMED by running):** the script is
`<scratch>`.
It builds a real `RedisStatusCache` over an asyncpg pool pointing at a closed port (`127.0.0.1:1`, min_size=0), wires it into a real `PgTaskEngine` / `PgReviewService` in `create_app`, and drives the app with httpx ASGITransport. Output:
```
submit: 500 {"error":{"code":"INTERNAL","message":"internal error"}} Retry-After: None
decide: 500 {"error":{"code":"INTERNAL","message":"internal error"}}
```
Expected: `503 {"error":{"code":"UNAVAILABLE",...}}` with `Retry-After`.

Only submit and decide were confirmed by running. The claim leg of the script hit an artefact of the dummy pool (`get_project` on a stub), not this bug. Claim, `/v1/workers/me` and `/v1/admin/workers` are judged by code reading: they make the same unmapped identity calls.

Core of the script:
```python
dead = await asyncpg.create_pool("postgresql://x:y@127.0.0.1:1/x", min_size=0, max_size=1)
cache = RedisStatusCache(dead, None)                       # every get() is a miss -> identity
eng = PgTaskEngine(DummyPools(), DummyRouter(), cache); rev = PgReviewService(DummyPools(), DummyRouter(), cache)
app = create_app(services=Services(engine=eng, reviews=rev, admin=None, ladder=None))
r = await client.post(f"/v1/tasks/{task_ref(5, uuid4())}/submit", headers={"X-Worker-Id": ..., "Idempotency-Key": "k1"},
                      json={"lease_token": 1, "schema_id": "freeform", "schema_version": 1, "payload": {"text": "a"}})
```

**Suggested fix direction:** in `RedisStatusCache.get`, map connection errors (`OSError`, `asyncio.TimeoutError`, `asyncpg.PostgresConnectionError`, `CannotConnectNowError`, `TooManyConnectionsError`, ...) to `Unavailable`, e.g. through `corpus.core.routing.router.map_db_error`. Do the same for the ladder read paths used by the API.


## Fixed in d9d7483
See merge commit message and decisions.md.
