# Handoff: ingest (`corpus/ingest/`)

## API
- `IngestWorker(pools, router, settings=None, *, concurrency=8, gold_sidecar=True)`
  - `await run_forever(stop_event)`: long-polls `{prefix}-ingest`, up to `concurrency` messages in flight.
    Success/permanent-reject -> message deleted; exception -> not deleted, visibility set to 2 s, SQS
    redrives to `{prefix}-ingest-dlq` after 5 receives.
  - `await process_message(msg) -> Outcome` (`ingested | duplicate | rejected | ignored`). `msg` = SQS
    message dict (S3 notification in `Body`), or a bare `{"bucket","key"}`. Permanent failures
    (checksum mismatch, missing sha256/project_id metadata, unknown project, undecodable media,
    bad gold JSON) are sent to the DLQ explicitly with `{"record","reason"}` and return `rejected`.
    Transient failures (S3/DDB/shard errors, object not yet visible) raise.
  - `.stats` counters per outcome.
- `setup_resources(settings)` / `teardown_resources(settings)` (`corpus/ingest/aws.py`): buckets
  `{p}-vendor-drop`, `{p}-media`, queues `{p}-ingest` (redrive maxReceiveCount 5, visibility 30 s) +
  `{p}-ingest-dlq`, DynamoDB `{p}-assets` (pk sha256, sk project_id), S3 -> SQS notification.
  `teardown_resources` is for tests only.
- CLI: `python -m corpus.ingest setup | synth --n N --project <uuid> [--gold K] [--video-every M] [--seed S] | run`.
  `run` builds `Pools` + `ShardRouter(pools, redis, cfg)` (needs the real router module) and runs until SIGINT.

## Flow per object (behavior.md §10)
download (stream, sha256) -> verify against metadata `sha256` -> project exists (identity) -> gold
answer (metadata `gold_answer` JSON, else sidecar `{key}.gold.json`) -> ffprobe -> ffmpeg thumbnail
(first frame, longest side <= 320, JPEG) -> `media/orig/{sha}` (copy_object, skipped if present) +
`media/thumbs/{sha}.jpg` -> DynamoDB conditional put -> on the owning shard (`router.with_bucket`,
`bucket_tx`): `assets` INSERT ... ON CONFLICT (project_id, sha256) DO NOTHING RETURNING; only if
inserted: outbox `AssetIngested`, and (non-gold only) one `label` task + outbox `TaskCreated`, same tx.
Gold assets: asset + `AssetIngested`, NO task.

Details worth knowing:
- `asset_id = uuid5(project_id:sha256)` (deterministic: DynamoDB, Postgres and replays always agree).
- `assets.s3_key = orig/{sha}`, `renditions = {"thumb": "thumbs/{sha}.jpg"}` (empty for `other` media).
- Same bytes in two projects -> two assets (UNIQUE is per project) sharing one `orig/{sha}` object.
- Same bytes + same project under another key -> `duplicate`, nothing written.
- Sidecar `*.gold.json` objects are ignored as messages. Upload the sidecar BEFORE the media file
  (the media notification may be processed first). First ingest wins: re-uploading an already
  ingested non-gold asset as gold does not convert it.
- Thumbnail/original copies are written before the Postgres tx, so a crash leaves only
  harmless idempotent S3/DDB writes; replay completes the job.
- `copy_object` is single-call (<= 5 GB). Real multi-GB videos would need multipart copy.
- Ingest must provide >= `trial_size` gold assets per project (behavior.md §3a); it does not check.

## Tests (`corpus/ingest/tests`, 10 pass, ~35 s, needs Postgres 16530 + LocalStack 16566)
Happy image + video, 320 px cap, duplicate upload, cross-project, same message x7 (concurrent),
checksum mismatch -> DLQ, missing metadata / unknown project / undecodable -> DLQ, gold (metadata +
sidecar), real S3 -> SQS -> `run_forever` end to end, throughput. Uses a `FakeRouter` (tests/conftest.py).
Run: `PYTHONPATH=$PWD .venv/bin/python -m pytest corpus/ingest -q`.

## Throughput (experiment G input)
One Python process (asyncio; ffprobe + ffmpeg subprocess per file; LocalStack S3/DDB; 4-shard
Postgres; ~1 KB JPEG, 96x64), `process_message` only (S3 upload and SQS excluded), measured on a
shared, loaded machine (load average ~9 on 10 cores, so treat as a floor):

| in-flight | files/s |
|---|---|
| 1 | 11.0 |
| 8 | 48.8 |
| 16 | 55.7 (58.4 without the sidecar lookup) |

Bottlenecks: two process spawns per file (ffprobe + ffmpeg, ~40 ms each) and LocalStack round trips
(get, head, copy, put, DDB put, plus the sidecar GET). Scaling beyond one process is by running more
workers (SQS shares the queue). Projection: ~55 files/s/worker ~ 4.7 M small files/day/worker; for
real data the unit is bytes (download + sha256 + copy), not files, so run a byte-based measurement
before quoting TB/day. Video thumbnail cost was not separately benchmarked.

## Coordination needs
- `python -m corpus.ingest run` needs `corpus.core.routing.ShardRouter(pools, redis, settings)` from
  router-tasks; ingest only uses `router.with_bucket`.
- Project must exist in identity `projects` before files arrive (otherwise DLQ).
- Task engine's gold allocator must use `assets.gold_answer IS NOT NULL` (index `assets_gold_idx`).
- Pytest note: root `pyproject.toml` sets the fixture loop scope to session, so async tests in this
  package use `pytest.mark.asyncio(loop_scope="session")`.
