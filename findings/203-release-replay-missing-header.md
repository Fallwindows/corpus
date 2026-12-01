# FINDING-203: release replays never carry `Idempotent-Replay: true`

**Severity:** low. This is a contract and observability gap. The effect is applied only once.

**Contract violated:** openapi.yaml info: "Every mutating route REQUIRES Idempotency-Key... Replays of the same key + same body return the original response with header Idempotent-Replay: true."

**Where:** `PgTaskEngine.release` (`corpus/core/tasks/engine.py` 529-568) computes `replayed` but returns `None`. Because of that, the API route `release` (`corpus/api/app.py` 370-379) cannot call `replay_hdr`. The `TaskEngine.release` protocol in `corpus/contracts/interfaces.py` also returns `None`, so the replay flag has no path out.

**Failure scenario:** a client releases with key K, loses the response, and retries with K. It gets `200 {"task_ref":..., "released": true}` without the replay header, so the client cannot tell a replay from a fresh effect.

Already noted by the api builder in handoff/api.md ("no replay header (engine.release returns None)"). There is no ruling for it in decisions.md, so it remains a contract deviation.

**Reproduction (confirmed by code reading):** `engine.release` has no return statement after `_drop_lease_slot`. In `app.py`, `release` never calls `replay_hdr`. Test sketch: release twice with the same key through `create_app` (real engine). Expect `Idempotent-Replay: true` on the second response. It is absent.

**Suggested fix direction:** return `replayed` from `release` (protocol change through the orchestrator) and set the header in the route.


## Fixed in d9d7483
See merge commit message and decisions.md.
