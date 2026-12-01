# FINDING-102: `WorkerStatusChanged` is never published to the events topic

**Severity:** medium (a documented event does not exist on the bus; downstream consumers, audit and metrics never see ladder transitions).

**Contract:** behavior.md section 7 ("Every status change: ... publish `WorkerStatusChanged`"), events.json (`WorkerStatusChanged`
`{worker_id, from, to, status_version, reason}`, `shard_id: "identity"`, `bucket: -1`), wiring.md (`PgLadder(pools, router, redis, settings=None)`).

**Cause:** `PgLadder.__init__` takes an optional `publisher` and defaults to a no-op (`_noop_publisher`). Neither composition root
supplies one: `corpus/api/app.py::build_services` and `corpus/cli.py::cmd_ladder` both call `PgLadder(pools, router, redis, cfg)`.

`PgLadder.run_forever` (ladder.py:344) only advances sagas and installs no publisher; the only publish site is ladder.py:327 `await self.publisher(env)`, which is the no-op unless injected. `cmd_ladder` (cli.py:125) and `build_services` (app.py:98) do not inject one.

**Reproduction** (`tests/integration/test_it_rules.py::test_status_change_publishes_worker_status_changed_event`)
Start the real app + relay; create a trial worker (project trial_size=1, one gold asset), pass the gold task so the ladder moves
the worker `trial -> standard` (visible via `GET /v1/workers/me`). Read the events topic from the beginning with a fresh consumer group.

**Observed:** no `WorkerStatusChanged` event for that worker within 15 s (status in the DB is correct).
**Expected:** one event with `from=trial`, `to=standard`, envelope `shard_id="identity"`, `bucket=-1`.

**Suggested fix:** pass `publisher=KafkaPublisher(cfg).publish` (started/closed with the service) in `build_services` and `cmd_ladder`.
