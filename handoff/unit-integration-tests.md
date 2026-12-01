# Handoff: unit + integration tests

Run: `PYTHONPATH=$PWD <repo>/.venv/bin/python -m pytest tests/unit tests/integration -q`
Result at handoff: **252 passed, 14 xfailed (strict), 0 failed**, ~70 s total (unit ~4 s, integration ~65 s). Requires Postgres 16530,
Redis 16379, Redpanda 16092, LocalStack 16566, OpenSearch 16920. Based on main at 6072be1 (ladder-identity merged, no skips needed).

## Inventory
`tests/unit/` (no network/DB; 201 tests)
- `test_ui_ids.py` bucket_of range + chi-square uniformity over 100k hashes, ref round-trips, bad refs, `unit_hash` formula from behavior 4.6.
- `test_ui_errors_idem.py` HTTP status mapping complete for every ErrorCode and equal to openapi, exception classes, `request_hash` canonicalisation.
- `test_ui_schemas.py` payload validation for bbox/classify/segment/freeform (good, ~45 malformed, non-objects, unknown schema, NaN/NUL/huge ints/depth).
- `test_ui_comparers.py` all four comparers: thresholds at the exact boundary (0.9 / 0.8), class/label mismatch, empty, zero-area, ordering, symmetry fuzz, malformed -> InvalidPayload.
- `test_ui_api_fakes.py` error-body shape for every ErrorCode through the app with the in-memory fakes, header errors (400 BAD_REQUEST, decisions #1), admin 403, replay header, 429, presigning, validation 422, openapi route coverage.

`tests/integration/` (real services; one session-scoped `stack` in `conftest.py`: temp_cluster(4 shards), real `create_app` + lifespan,
httpx ASGI client, outbox relay + identity-ladder consumer + OpenSearch read-model consumer; `it_helpers.py` holds `until`)
- `test_it_flow.py` plain label+ledger+OpenSearch task doc; double-label agree (blind, same shard) and disagree -> 2 disputes -> admin approve/reject -> ledger/exclusions -> read model open->resolved;
  spot-check review approve/reject -> probation; reviewer cannot review own label; trial gold path across 4 shards -> standard; gold fail -> dispute + trial_failed + 403; too few gold -> 204; gold per-worker/no repeats; idempotent replay; expired lease/sweeper/old token; outbox drained + payload keys equal events.json.
- `test_it_routes.py` one+ test per openapi route and documented status (200/204/400/403/404/409x4/422/429/503), against real services; 503 via a second 1-shard cluster whose shard DSN is broken.
- `test_it_misc.py` routing over 4 shards (rows land on `bucket % 4`, claims reach all shards), fenced bucket -> 503 never WRONG_SHARD, concurrent claims/same-key submits/different-key submits, ingest worker (LocalStack S3/DDB, real presigned thumbs fetched) -> claim, probation recheck saga -> flagged, probation + bad recheck -> cut_off (reversal, exclusion, cut-off re-recheck, labeler excluded from rechecks), `bootstrap` against temp DBs (idempotent) + CLI parser.
- `test_it_rules.py` follow-up decisions equal the sampling formula for 40 labels, probation reviews everything, lease slots freed, blind review, hostile bodies/headers never 5xx, WorkerStatusChanged on the bus.

## Runtime / hygiene
Cleans up temp DBs (via `temp_cluster`), Kafka topic + dlq, OpenSearch `{prefix}-disputes/-tasks`, LocalStack buckets/queues/table.
Verified no `cpx_t_*` databases, no buckets left after a full run. Sagas tests wait for the ladder's 10 s `not_before` delay (~25 s each).

## Findings (all strict xfail; details in `findings/`)
- 100 `ids.parse_*`/`bucket_of` accept sign/0x/space/underscore/upper case; `t-01...` ref gives 503 UNAVAILABLE instead of 404.
- 101 (CONTRACT DEFECT, code matches behavior.md 3; orchestrator ruling needed) claim query locks 8 candidates, leases 1 -> spurious 204 under concurrency (deterministic repro).
- 102 `WorkerStatusChanged` never published (`PgLadder` created without publisher in `api.app` and `cli.cmd_ladder`).

## Not covered / notes
- Rebalancer, audit/metrics consumers, toxiproxy chaos: out of scope here.
- Dispute list is the shard scan (decisions #6); the OpenSearch read model is asserted separately via its own index.
- `cmd_bootstrap` (fixed shard ports) is not run; the `bootstrap()` function it calls is.
- Tests assume `CORPUS_API_OPENSEARCH` is unset.
