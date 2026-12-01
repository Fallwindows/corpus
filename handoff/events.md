# Handoff: events

## Built (`corpus/events/`)
- `publisher.py` `KafkaPublisher(settings=None)`: idempotent aiokafka producer, acks=all, key=aggregate_id, creates `events_topic` (6 partitions) on `start()`. Extra: `publish_many(events)` (enqueue in order, then await all acks) used by the relay for throughput; `close()`. Helpers `ensure_topic`, `delete_topics`.
- `relay.py` `OutboxRelay(pools, publisher, settings=None, *, poll_interval, discover_interval, max_backoff, batch=500)`: one loop per shard; `SELECT ... FOR UPDATE SKIP LOCKED LIMIT 500`, publish, then `UPDATE published_at=now()` in the same tx after the ack. `run_forever(stop_event)` re-reads `pools.reload_shards()` every 2 s, starts loops for new shards and cancels loops for vanished/retired ones. Errors (Kafka/shard down) -> exponential backoff 0.2..5 s. `lag()` -> `{shard: unpublished count}` (-1 if unreachable). `relay_once(shard)` is public for tests/tools.
- `consumer.py` `ConsumerRunner(group, handler, settings=None, *, on_batch_end, max_failures=5, backoff_base, max_records, topic, dlq_topic)`: manual commit after the whole polled batch was handled (and `on_batch_end` succeeded); 5 handler failures (backoff) -> `{resource_prefix}-dlq` (original bytes, headers group/error/source offset), continue; undecodable message -> DLQ immediately. `dedupe_pg(pool_or_conn, consumer, event_id) -> bool` on `consumed_events` (pass a connection inside the effect's transaction).
- `readmodel.py` `AdminReadModel(settings=None, client=None)`: indexes `{prefix}-disputes` (id = dispute_id) and `{prefix}-tasks` (id = task_id). `opensearch.py` is a tiny httpx client (optimistic concurrency via if_seq_no/if_primary_term).
- `audit.py` `AuditSink`: JSONL object per polled batch, `{prefix}-audit/events/dt=YYYY-MM-DD/{first_event_id}.jsonl`; every line is the full envelope. `read_audit_lines(s3, bucket)` helper for the checker.
- `metrics.py` `MetricsCounter(path, settings=None, write_interval=2)`: JSON `{counts, deliveries, duplicates, event_ids[], updated_at}`; `counts` are DISTINCT events.
- CLI: `python -m corpus.events relay` / `consume admin|audit|metrics [--out PATH]`.

## Decisions
- Read model uses a commutative, idempotent merge instead of an external version number: descriptive fields fill-if-absent, task `state` last-writer-wins on `(occurred_at, event_id)`, dispute state monotonic open<resolved, flags only turn on. Reordered/duplicated events converge to the same doc (tested with shuffles); duplicates issue no write. Task `state` is derived only from TaskCreated/Leased/LeaseExpired/LabelSubmitted(next_state)/DisputeOpened/DisputeResolved (indicative, not authoritative; the shard DB is).
- Audit dedupe: in-process event_id set only (+ offsets committed after the S3 put). A crash can duplicate one batch in a later object, so the invariant checker must count audit lines distinct by `event_id`.
- Metrics durability: new ids go to `<path>.journal` at each batch end BEFORE the offset commit; the JSON is rewritten atomically every 2 s and at stop; startup reloads both. The checker should read the JSON after the consumer stops (or wait one interval) and may also read the journal.
- `ConsumerRunner` has keyword-only extras beyond the wiring signature (compatible).
- Relay holds the DB transaction open during the broker round trip (needed for the "same transaction" mark); batch = 500.

## Deviations / gaps
- `worker_task_index` is identity's. DLQ replay: `python -m corpus.events dlq-replay --group <g>` (FINDING-250 fix). Single-partition DLQ.
- AdminReadModel does GET + conditional PUT per event (no bulk); fine at demo scale, not tuned. Index mappings are minimal.
- Redpanda only; topic replication factor 1. Audit objects are not Object-Locked locally.
- `ConsumerRunner.lag()` is only meaningful while running; for quiescence checks compare committed offsets externally (e.g. `rpk group describe`).

## Tests
`PYTHONPATH=$PWD <repo>/.venv/bin/python -m pytest corpus/events -q` -> 14 passed (~30 s; OpenSearch was reachable on 16920 so the real-OpenSearch test ran; it skips otherwise).
Covers: exactly-once publish + envelope + key/partition affinity, two relays on one shard (SKIP LOCKED), crash between publish and mark (every row delivered twice, `dedupe_pg` yields one effect), broker outage backoff, shard appear/disappear, DLQ + commit continuity, undecodable -> DLQ, read model reorder/duplicate/concurrency, audit + metrics end to end with duplicates, metrics journal crash, audit S3 failure retry.
Throughput: 10,000 events over 4 shards drained in 0.33 s = about 30k events/s (local Redpanda, relay only).
