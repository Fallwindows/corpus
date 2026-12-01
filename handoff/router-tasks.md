# Handoff: router-tasks (`corpus/core/routing`, `corpus/core/tasks`)

## Items the orchestrator needs to coordinate
1. **Redis key formats.** The contracts don't specify these, so I picked them:
   - `{redis_prefix}shardload:{shard_id}` (the rebalancer writes it, the router reads it) is a **plain
     string holding a float**, e.g. `b"3.5"`. It is added directly to the router's load score.
     A missing or unparsable value counts as 0.
   - `{redis_prefix}apistats:{shard_id}:{proc}` (the router writes it, the rebalancer reads it) is a
     **per-process hash** with TTL 10 s, refreshed every 1 s (FINDING-301). `proc` is host:pid:id. Fields:
     `p95_ms` (float, the last 10 s), `inflight` (int), `inflight_ewma`, `count_10s`, `errors_10s`,
     `ts` (unix seconds) and `proc`. The rebalancer SCANs these keys and aggregates them; see
     handoff/rebalancer.md.
   - For one release the router ALSO writes the legacy `{redis_prefix}apistats:{shard_id}` hash. It has
     the same fields and TTL and is last writer wins, for older readers. The rebalancer reads it only
     for shards with no per-process key. Drop it once no reader remains.
   - `{redis_prefix}leases:{worker_id}` (MAX_ACTIVE_LEASES) is a **ZSET** with member = task_ref and
     score = lease expiry (unix seconds), as you asked. This is a **deviation from behavior.md**,
     which calls the key a counter. Anything that does INCR/GET on it will get WRONGTYPE.
     - On every claim, members that have expired are pruned.
     - If 3 or more members remain, each one is checked against its shard (is the task still
       `leased` by this worker and not yet expired?). Stale members are removed with ZREM before the
       claim is refused.
     - My own submit and release remove the member, and so does the sweeper.
     - So the review service needs no Redis handle: leases it finishes heal on the next claim.
       A test covers this.
     - If Redis is down, the cap is skipped.
2. **Asset URLs** follow your note. With no hook set, `AssetView.thumb_url = renditions["thumb"]`
   and `media_url = assets.s3_key`. Both are raw S3 keys, set to None when absent, and the API
   presigns them. An optional hook can be set after construction: `engine.url_signer =
   async fn(asset_fields) -> (thumb, media)`, where `asset_fields` = `{asset_id, media_type, s3_key,
   renditions}`. Redis is read as bytes (`decode_responses=False`), and the code handles that.
3. **Redis for the engine.** `PgTaskEngine` takes `self.redis` from `router.redis` when the router
   has one, because the wiring constructor has no redis parameter. It can be overridden by
   assignment. If it is None, the lease limit is skipped.
4. **Comparers.** In this worktree only the `freeform_exact` placeholder exists, so the tests use
   freeform projects. The engine calls `get_comparer(project.comparer).compare(a, b, params)` with
   `params = {**DEFAULT_COMPARER_PARAMS[name], **project.comparer_params}`:
   - For double labels: `a` = first label's payload, `b` = second.
   - For gold: `a` = `assets.gold_answer`, `b` = the submitted payload.
   - The score is clamped to [0,1].
   - `consensus_pairs.comparer` is stored as `f"{comparer.name}@{getattr(comparer,'version',1)}"`.
     If review-consensus wants a version other than 1, it can set a `version` attribute on the comparer.

## What was built
- `corpus/core/routing/router.py` contains `ShardRouter(pools, redis, settings=None)`, which
  implements `Router`. It also has `start()`, `close()`, `with_shard(shard_id, fn)` (shard-scoped
  work with load tracking and error mapping), `track()`, `load_score()` and `publish_stats_now()`.
  - It caches the bucket map, the active shard list and the routing version, all read in one
    REPEATABLE READ snapshot. It polls `routing_version` every 1 s. A forced refresh also calls
    `pools.reload_shards()`.
  - `with_bucket` retries on `WrongShard` up to WRONG_SHARD_MAX_RETRIES=5 times (6 attempts in all),
    with 20–200 ms jitter and a forced refresh before each retry. When the retries run out it raises
    `Unavailable`, never `WrongShard`.
  - **`with_bucket` lets every exception except `WrongShard` propagate unchanged**, as you asked.
    That includes `asyncpg.UniqueViolationError`, which `run_idempotent` needs. An unreachable shard
    gives `Unavailable` (from `Pools.shard` or a failed refresh).
  - `map_db_error(e)` is the translator. It maps asyncpg connection errors, OS errors, timeouts and
    TooManyConnections to `Unavailable`, and SQLSTATE P0002 to `InvalidState`. Everything else,
    including UniqueViolation, comes back unchanged. `PgTaskEngine` applies it at its outermost layer.
    **Review, admin and ingest should do the same** around their `with_bucket` calls if they want
    503/409 rather than 500 on a dropped connection or an illegal transition.
  - `asyncpg.InterfaceError` is deliberately **not** treated as a connection error, because it
    includes client-side data errors.
  - Load score = in-flight EWMA + p95 latency (s) × 100 + Redis shardload. Ties are broken randomly.
    `claim_order` contains only shards with `state='active'`.
- `corpus/core/tasks/engine.py` contains `PgTaskEngine(pools, router, status_cache, settings=None)`.
  - `claim`:
    - Applies the §2 permission matrix through `claim_pool()`.
    - Uses the §3 query verbatim: LIMIT 8, SKIP LOCKED, and the gold variant.
    - Runs `assert_bucket_active` for each candidate and skips it on `WrongShard`.
    - Leases the task: version+1, expiry from DB `now()`, a `leases` row, and the `TaskLeased` event.
    - review/recheck leases carry `label_under_review` (the parent payload only).
    - For trial workers with nothing queued, `GoldAllocator` creates tasks and the claim retries once.
    - A shard that is unavailable is skipped. `Unavailable` is raised only if every shard is down.
  - `submit` follows §4 steps 1–7 in one transaction on the owning shard. The idempotency lookup is
    repeated after `FOR UPDATE` on the task. Without that second lookup, a same-key loser would get
    INVALID_STATE instead of a replay; with it, concurrent same-key submits return identical bodies.
    - The status check comes after the idempotency lookup, so a replay still works after a cut-off.
    - Schema id and version must match the project's, then `validate_payload` runs.
    - Follow-ups:
      - **gold**: scored, then approved, or disputed with a `gold_failed` dispute. Never in the ledger.
      - **label**: `u < double_label_rate` creates a double_label task (priority +10, labeler
        excluded) and sets `in_consensus`. Otherwise probation or `u2 < spot_check_rate` creates a
        review task (priority +5) and sets `in_review`. Otherwise the task is approved and gets a
        ledger row.
      - **double_label**: locks the parent and compares. Agreed: both tasks approved, 2 ledger rows.
        Disagreed: both tasks disputed, 2 open disputes with ref = pair_id.
    - `review`/`recheck` refs → INVALID_STATE (ReviewService owns those).
  - `release` is idempotent (operation `release`). It requires a matching lease and sets the task back
    to `queued`.
  - `sweep_expired(shard_id, limit)` uses SKIP LOCKED with the active-bucket filter plus
    `owned_buckets` FOR SHARE on each bucket it touches, and emits `LeaseExpired`.
    `sweep_forever(stop)` is a 1 s loop over all shards, for the worker entrypoint.
- `corpus/core/tasks/gold.py` contains `GoldAllocator` (§3a). It fans out over the shards to find
  gold tasks the worker already has and the project's gold assets, de-duplicated by asset_id. It
  orders them by `sha256(worker.bytes+asset.bytes)` and inserts `trial_size - had` tasks per bucket
  through `with_bucket`, using `ON CONFLICT (assigned_worker, asset_id) WHERE kind='gold' DO NOTHING`.
  `TaskCreated` is emitted only for rows actually inserted. If the project has fewer than `trial_size`
  gold assets, it logs a warning and allocates nothing (the claim returns None).
- `corpus/core/tasks/schemas.py` contains `SCHEMAS`, `validate_payload` and `known_schemas`.

## Payload JSON shapes (v0, all `schema_version` 1; gold answers use the same shape)
| schema_id | shape | rules |
|---|---|---|
| `bbox` | `{"boxes":[{"x":10,"y":20,"w":30.5,"h":40,"cls":"cow"}]}` | pixels, top-left origin; x,y ≥ 0; w,h > 0; cls is a non-empty string ≤ 200 chars; 0–1000 boxes; no extra keys |
| `classify` | `{"cls":"healthy"}` | one non-empty class string; no extra keys |
| `segment` | `{"segments":[{"start_ms":0,"end_ms":1500,"label":"grazing"}]}` | integer ms in [0, 2^31−1]; end > start; 0–1000 segments; no extra keys. **The key is `label`**, as review-consensus requested. |
| `freeform` | `{"text":"..."}` | string ≤ 10 000 chars; no extra keys |

bbox coordinates are also capped at 1 000 000.

**Every payload is also rejected (422) if:**
- any string or key contains NUL
- any float is NaN or ±Infinity
- any integer is outside ±2^53
- nesting is deeper than 32 levels

None of these can be stored in jsonb or hashed. Separately, `submit` and `release` reject an
Idempotency-Key that is empty, longer than 255 characters or contains NUL, and a request that
orjson cannot encode (for example a lease_token of 2^70): those also return 422.

I loaded main's merged `comparers.py` and checked that valid payloads of all four shapes compare
cleanly with every comparer.

## Decisions and possible deviations to check
- **Release event.** `events.json` has no release event, so `release` emits **`LeaseExpired`**
  with the standard payload. If a `LeaseReleased` event is wanted, it has to be added to the
  contract.
- **`gold_failed` also emits `DisputeOpened`.** §4 names only `GoldScored`. I emit both so the admin
  read model and I10 see every dispute.
- **Follow-up tasks emit `TaskCreated`.** This covers double_label, review and gold tasks.
- **Double-label submit when the parent is no longer `in_consensus`** (for example an admin cancelled
  it). The pair is still recorded and only the second task is decided. The parent is left alone
  and a warning is logged.
- **Order of outbox events in a submit:** follow-up events come first, then `LabelSubmitted`, as
  in step 7.
- **Order of lease checks:** state ≠ leased → INVALID_STATE, then leased_by/token → LEASE_MISMATCH,
  then expiry (DB `now()`) → LEASE_EXPIRED, then excluded → WORKER_NOT_ALLOWED. So a submit after
  the sweep but before a re-claim gets INVALID_STATE, and one after a re-claim gets LEASE_MISMATCH.
- **Claim lock contention.** Under heavy concurrent contention, LIMIT 8 + SKIP LOCKED can return a
  spurious None (204) while tasks remain, because each transaction locks up to 8 rows and uses
  one. This is the query exactly as the contract gives it; clients just poll again. The stress
  breaker may want to measure it.

## Known gaps
- The legacy single `apistats:{shard}` hash is still last-writer-wins and kept only for compatibility.
  Aggregation happens in the rebalancer over the per-process keys.
- The gold allocator raises `Unavailable` if any shard is unreachable, because it cannot safely
  count the gold tasks a worker already has.
- The MAX_ACTIVE_LEASES check is best effort and not atomic, as the contract allows.

## Tests
```
PYTHONPATH=$PWD <repo>/.venv/bin/python -m pytest corpus/core/routing corpus/core/tasks -q
```
Result: **62 passed** in about 17 s. It uses `temp_cluster(4)` and Redis with the cluster prefix.
- The WrongShard-during-move and in-flight tests are deterministic, driven by events rather than
  sleeps.
- The 2,000-label rate test uses a 3σ band on random label_ids, so it will fail by chance on about
  0.3% of runs.
- `test_engine_with_protocol_only_router` covers the engine's fallback when the router exposes
  only the `Router` protocol (no `with_shard`).
- `test_poison_submits_are_422_not_500` covers NUL, NaN, a huge int, a NUL in the key and a huge
  lease token.
- `test_lease_cap_self_heals_when_others_finish_leases` covers the ZSET healing.
- `corpus/core/tasks/tests/test_unit.py` covers schemas (valid and invalid cases for each type),
  sampling determinism and uniformity, gold order determinism, task_ref round-trips and the
  permission matrix.
- `corpus/core/tasks/tests/test_engine.py` covers:
  - the happy path
  - invalid payloads and schema mismatches
  - lease expiry → LEASE_EXPIRED → sweep → re-claim → LEASE_MISMATCH
  - idempotent replay with an identical body, and IDEMPOTENCY_CONFLICT
  - 8 concurrent same-key submits → 1 label row, identical bodies, exactly 1 non-replay
  - 50 claimers on 20 tasks → each leased exactly once
  - 2,000 labels → double-label rate within 3σ; never offered to the original labeler; all pairs
    agreed; ledger count = labels + doubles
  - a disagreeing pair → 2 open disputes, no ledger rows, 2 `DisputeOpened` events
  - probation → review task; a reviewer claims it with `label_under_review`
  - cut_off and trial_failed are blocked
  - a trial worker gets only gold, 10 distinct assets, one `gold_failed`, no ledger rows
  - too few gold assets → None
  - release and its replay
  - MAX_ACTIVE_LEASES
  - Redis down, the URL hook, and a fenced bucket being skipped by claims
- `corpus/core/routing/tests/test_router.py` covers:
  - the protocol and the map
  - a WrongShard retry after a simulated move: fence, copy rows, switch the map, activate the
    target; the router's map is deliberately stale, and the test checks that a forced refresh
    happened and the label landed on the target
  - a WrongShard retry while the bucket is fenced and the move completes mid-backoff
  - retry exhaustion → Unavailable after 6 calls
  - P0002 → InvalidState, and the error mapping
  - load and pressure ordering, plus the apistats hash and its TTL
  - in-flight tracking
  - Redis down
  - the poller picking up a `routing_version` change
