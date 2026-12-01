# Handoff: seeder-chaos (`stress/seed/`, `stress/chaos/`)

Run tests: `PYTHONPATH=$PWD .venv/bin/python -m pytest stress/seed stress/chaos -q`
(needs docker, the dev Postgres on 16530; chaos tests use a throw-away container `cpx-chaos-test`
on 127.0.0.1:16547 and the real Toxiproxy on 16474 via its `shard-7` proxy when present; the
snapshot test uses `cpx-seedtest-snap` on 16546. All are removed afterwards.)

I added an empty `stress/__init__.py` (the stress builder has the same empty file; identical
content merges cleanly). Without it a regular `stress` package elsewhere on sys.path shadows
`stress.seed` / `stress.chaos`.

## READ FIRST: the 20M seed costs ~110 KB of SSD writes per asset (~2.2 TB), not ~325 GB

FINDING-307: the first real 20M run (Docker Desktop, shard volumes in the VM image) wrote 1,863.7 GB of
DEVICE bytes for 16.95M assets = **~110 KB/asset**, i.e. ~8x the WAL+data estimate below and ~14x the WAL
volume the seeder metered (7.95 KB/asset). The amplification is under Postgres (virtual-disk layer, btree
random writes beyond shared_buffers) and a 34k-asset sample cannot see it. The old table (data ~85 GB, WAL
~107 GB, VACUUM ~48 GB, snapshot ~85 GB, "~325 GB") is the Postgres-level lower bound ONLY.

Estimate, tripwire and refusal now use the DEVICE counter (the same `"Bytes (Write)"` reader as
`stress/diskguard.py`):

* `generate --dry-run` / the sample reports device-bytes/asset and projects the total. The projection is
  `max(WAL+data+VACUUM, device-bytes/asset x assets)`, and device-bytes/asset is floored at
  `--device-floor-b-per-asset` (default 110,000 = the measured Docker Desktop figure). So 20M assets projects
  ~2.2 TB and REFUSES under any sane `--budget-gb`.
* Refuses to start when projected total + budget already used > `--budget-gb`.
* During `generate` the seeder aborts (resumable, exit code 3 = diskguard's soft-cap code) when observed
  device-bytes/asset > estimate x `--device-guard-factor` (default 1.5) after `--device-warmup-assets`
  (default 20,000). It also stops if the counter is unreadable 3 times in a row, and refuses to start if it
  cannot read it. The counter is device-wide, so other writers inflate it (safe side). Do not resume after a
  trip without the user's OK and a re-estimate.

Seed fewer assets or a different storage path (not the Docker Desktop VM image) before attempting 20M again.

Legacy Postgres-level table (lower bound only):


The contract's "60-100 GB" is the on-disk size. Writes are larger. Estimate from
`python -m stress.seed generate --dry-run` (a real 34k-asset sample on a throw-away DB, same code
path as the full run, linear extrapolation):

| item | GB |
|---|---|
| on-disk data (heap + indexes) | ~85 |
| WAL (with the seeding WAL boost, see below) | ~107 |
| VACUUM (sets hint bits / visibility map once, before the snapshot) | ~48 |
| **generate total** | **~240** |
| one-time snapshot copy to `cpx-seed-*` volumes | ~85 |
| **total** | **~325** |

(Old text) This does NOT fit the 300 GB target after the ~175 GB the machine has already used (device-wide
counter, includes other agents), so `generate` REFUSES by default. Decision for the
orchestrator/user: pass `--budget-gb 500` (soft cap) or seed fewer assets (`--assets 10000000` halves
everything). I did not tune the formula to make it pass.

The projection is optimistic: the sample fits in `shared_buffers` and in one checkpoint cycle, while
20M assets do not (random-UUID PK btrees exceed 1 GB of buffers). Treat it as a lower bound; a
realistic range is 240-400 GB generate. Built-in tripwire: `generate` samples `pg_stat_wal` every
10 s and stops (resumable) if WAL/asset exceeds `--wal-guard-factor` (2x) the sample's.

What I did to keep it low (all measured on 200k assets on a throw-away postgres with the repo's
`postgresql.conf`):

* **WAL boost** (`--wal-boost-gb`, default 24, only applied to 127.0.0.1:16540-16547): `ALTER SYSTEM`
  max_wal_size + checkpoint_timeout=1h for the load, `RESET` afterwards, then CHECKPOINT. With the
  repo's 2 GB window every checkpoint re-writes full-page images of the random-UUID btree pages:
  WAL/data was 8.6 (64 MB window, scaled-down analogue) vs 1.5 (boosted). Needs ~24 GB of pg_wal
  per shard while running (the volume must have room; WAL segments are recycled, not re-written).
* **Deferred secondary indexes**: all non-unique `CREATE INDEX` statements are parsed out of
  `docs/contracts/schema.sql`, dropped for the load and recreated from the same text at the end
  (PK/UNIQUE/FK stay in force during the load). Smaller on disk (4,172 vs 4,530 B/asset), less WAL.
  `verify` fails if any contract index is missing. A resume after a crash keeps them dropped until
  finalize.
* triggers are never disabled (mod_seq trigger fires per row; measured cost is small). Append-only
  triggers are intact (a test asserts UPDATE on label_versions still raises).
* `SET LOCAL synchronous_commit=off` per batch (batch + checkpoint row commit atomically, so a crash
  loses whole batches only).

## Seeder: `python -m stress.seed`

```
python -m stress.diskguard run --phase seed -- \
  python -m stress.seed generate --assets 20000000 --tasks-per-asset 3 \
     --shards postgresql://corpus:corpus@127.0.0.1:16540/corpus,...:16543/corpus \
     --identity postgresql://corpus:corpus@127.0.0.1:16530/corpus_identity [--dry-run] [--budget-gb 500]
python -m stress.seed verify  --assets 20000000 --shards ... --identity ...   # --verify-buckets 0 = all
python -m stress.seed snapshot [--containers cpx-shard-0,..,cpx-identity] [--prefix cpx-seed-]   # ONCE
python -m stress.seed restore  [--mode delta|copy] [--check]
python -m stress.seed info
```

* Needs routing initialised first (`python -m corpus.common.migrate init-routing ...`); it refuses
  unless the shards' `owned_buckets` (active) cover 0..4095 exactly once. Rows go where
  `owned_buckets` says; every asset's `sha256` is `<3-hex bucket prefix><61 hex of sha256(seed:b:j)>`
  so `bucket_of(sha256)` is exactly the bucket (the prefix is forced, the rest is real sha256
  output; per-bucket counts are uniform, N/4096, not binomial).
* One transaction per batch of 4 buckets, parallel `--workers-per-shard` (4) per shard,
  checkpointed in `cpx_seed_progress` on each shard (same txn as the data). SIGTERM/SIGINT (diskguard)
  finishes the current batches and exits 130; re-run the same command to resume. A re-run with
  nothing left does NO index rebuild/VACUUM. Params are fingerprinted in `cpx_seed_meta`; changing
  them against a seeded shard refuses. Deterministic: same params => identical rows/ids.
* After the load: rebuild indexes, `VACUUM (ANALYZE)` every table, CHECKPOINT, then `verify`
  (sampled to 64 buckets by default) and a manifest at `stress/results/seed/manifest.json`
  (project ids, worker-id scheme, counts, verify report).
* Also writes to identity: `--projects` (3) projects (`bbox`, `bbox_iou`, ids `md5('cpx-project-k')::uuid`)
  and `--workers` (5000) workers (`md5('cpx-worker-i')::uuid`, `seed-worker-i`; i < 4500 standard/flagged
  labelers, the rest `reviewer`). Admin id `md5('cpx-admin')::uuid`. Load generators can derive worker
  ids from that scheme.

### What gets seeded (per asset; all `tasks-per-asset`=3 slots; no gold tasks, nothing leased)

| profile | share | tasks |
|---|---|---|
| plain | ~56% | 3 label/approved (+ ledger) |
| backlog | 5% | 3 label/queued (priority 0-2) = label claim backlog |
| dagree | 22.9% | label/approved, double_label/approved (pair agreed), label/approved |
| ddis | 2% | label+double_label both `disputed`, open `consensus_disagreement` disputes, pair not agreed |
| dres | 0.5% | disagreement resolved by admin: label approved, double_label rejected (+ export_exclusions) |
| cq | 1% | label in_consensus + double_label/queued (prio 10) = double_label claim backlog |
| rok / rrej | 7.5% / 0.5% | review approve / reject (+ open `review_rejected` dispute) |
| rq | 2% | label in_review + review/queued (prio 5) = review claim backlog |
| gold | first 300 assets/project | `assets.gold_answer` set, no tasks (trial items) |

Every non-queued task has a `leases` row (version 1) and every submitted label task a
`label_versions` row (valid `bbox@1` payload); every approved label/double_label task has an
`approved` `work_ledger` row. Counts per 20M: ~60M tasks, ~55M labels (queued backlog tasks
have none; reviews/disputes carry no label), ~10% of label tasks double-labeled (0.0997-0.0999),
~4% reviewed (review children use one of the 3 slots, so the 10% spot-check rate is not reached
with exactly 3 tasks/asset). Not seeded: outbox, idempotency_keys, score_events.

### Measured (4 shards on `temp_cluster`, 200,000 assets, 16 workers; machine load average 27-47)

* Final code, 200k assets / 597k tasks: load 12.4 s = **16,100 assets/s (48,000 tasks/s)**, index rebuild 1 s,
  VACUUM+ANALYZE 2 s; verify OK (placement = owned_buckets and `bucket_of(sha256)`, FK/state-machine
  checks, mod_seq set, all contract indexes present, double-label fraction 0.099-0.101, review 0.037-0.039).
  An earlier run with indexes kept during the load was 7,100 assets/s.
* Dry-run sample (34k assets, 1 DB on cpx-shard-0's server, 4 workers): 12,100 assets/s,
  **4,232 B/asset on disk**, WAL/data 1.26.
* 200k assets on a throw-away server: 4,172-4,232 B/asset (assets 0.65 KB, tasks 0.94 KB, leases 0.57 KB,
  labels 1.39 KB, ledger 0.83 KB, pairs/reviews/disputes 0.15 KB per asset).
* **Projection for 20M** (dry-run): 84.6 GB data, 60.0M tasks; at the measured 12-16k assets/s the
  load alone is ~25-30 min, but that is the small-table speed. Expect much slower at scale
  (random-UUID btrees outgrow buffers, checkpoints, VACUUM, index rebuild of ~45 GB of indexes):
  plan on **2-5 hours** and 240-400 GB of SSD writes; the dry-run prints 0.5 h / 240 GB as the
  lower bound.

## Snapshot / restore (decision + SSD cost)

* `snapshot`: stops the shard containers (clean shutdown), `cp -a` each data volume into a NEW
  labelled volume `cpx-seed-shard-N` (+ `cpx-seed-identity`; labels `com.corpusplat=1`,
  `com.corpusplat.seed=1`), restarts. Refuses if the golden volume exists. Cost: one full copy
  (~85 GB). NOTE it stops `cpx-identity`, which hosts every builder's temp databases: run it when
  nobody is testing.
* `restore --mode delta` (default): stops containers, runs a perl page-compare inside the
  `postgres:16` image that reads both volumes (reads are free in the SSD budget) and writes ONLY
  pages that differ, so cost ~= what the experiment dirtied (a few GB incl. WAL), not 85 GB; then
  restarts and waits for readiness. `--check` = read-only compare. `--mode copy` = wipe + `cp -a`
  (full rewrite, fallback).
* Why no volume "swap": Docker has no volume rename/clone, the Docker VM filesystem has no
  reflinks, and containers are bound to fixed volume names; running directly on the golden volume
  would destroy it. Delta restore is the cheapest correct option. Restoring `cpx-identity` also
  resets shared identity data (it replaces the identity DB with the golden one).
* Verified on a small throw-away container/volume: snapshot, refusal to re-snapshot, mutation,
  `--check` sees diffs, delta restore writes < bytes read and restores contents exactly, copy mode
  also restores.

## Chaos: `python -m stress.chaos`

All container actions go through `dockerutil.inspect`, which refuses anything that is not named
`cpx-*` AND labelled `com.corpusplat=1` (exit code 3, nothing logged for foreign targets;
inside a schedule the refusal is recorded as a failed fault). No pattern kills.

```
kill <container> [--down-s N]        docker kill -s KILL, hold N s, docker start, wait ready
pause <container> --duration N       docker pause / unpause
stop <container> --duration N        graceful stop / start
redpanda [--duration N]              stop/start cpx-redpanda
api-pods [--count N]                 kubectl --context k3d-cpx delete pod -l app=cpx-api --wait=false
toxic latency|timeout|reset_peer|bandwidth|down <shard-N|port> --duration N [--latency-ms --jitter-ms --timeout-ms --rate-kbps --stream]
clear-toxics
schedule plan.yaml|json [--time-scale F] [--check]
summarize faults.jsonl
(global) --log faults.jsonl --health-timeout 180
```

* Pods: I chose k3d pod delete (not PID files). Recovery = as many Ready pods as before and none
  of the victims (the Deployment replaces them). Only context `k3d-cpx` is accepted. Tested with a
  stub kubectl (k3d was not running).
* Readiness (the "recovered" moment) is application-level, not just `docker start`: postgres ->
  `pg_isready` in the container; Redpanda -> admin `/v1/status/ready`; Redis -> PING; else TCP.
* Toxiproxy (127.0.0.1:16474): only proxies listening on 16640-16647 and only toxics named
  `cpx-chaos-*`; always removed in `finally`. Tested against the real server (proxy `shard-7` ->
  16547) incl. latency (observably slower), reset_peer (errors), bandwidth, down, cleanup.
  Heads-up: infra's proxy `shard-4` is published on host port **16648** (16644 clashes with the
  Redpanda admin port), so `docker`-side 16644 != host 16644.
* Plan format:

```yaml
name: experiment-e
faults:
  - {at: 20,  fault: kill_container,   target: cpx-shard-1, down_s: 0}
  - {at: 60,  fault: toxic_latency,    target: shard-2, duration: 30, latency_ms: 800}
  - {at: 100, fault: pause_container,  target: cpx-shard-0, duration: 10}
  - {at: 140, fault: redpanda_restart, duration: 15}
  - {at: 180, fault: api_pods,         count: 1}
```
  faults: kill_container, pause_container, stop_container, redpanda_restart, api_pods,
  toxic_latency|timeout|reset_peer|bandwidth|down (or `fault: toxic, kind: ...`). `at` is seconds
  after start; faults may overlap. SIGTERM/SIGINT skips pending faults and heals active ones.

### `faults.jsonl` format

One JSON object per line; each fault is written twice with the same `fault_id` (at injection with
`recovered_at: null`, and again at recovery) - **the last line per `fault_id` wins**
(`faultlog.read()` does this). Fields: `fault_id, ts` (UTC ISO, injection), `ts_epoch, fault,
target, duration_s` (planned hold), `params, recovered_at` (ISO, null if not recovered),
`recovery_s` (= recovered_at - ts, i.e. includes the held duration; this is experiment E's "recovered
in T seconds"), `ok` (true/false/null in flight), `error`. `python -m stress.chaos summarize
faults.jsonl` gives `{injected, recovered, failed_to_recover, recovery_s_max, ..., sentence}`
("N failures injected, M recovered, slowest recovery T s").

## Coordination needs

1. **SSD budget decision** for the 20M seed (above): `--budget-gb 500` or fewer assets. `snapshot` is
   then ~85 GB more.
2. **Invariant checker** (`tests/invariants`, not present yet): I9 (double-label fraction) holds at
   ~0.0998 over all `label`-kind tasks; if the checker uses a different denominator (e.g. only
   submitted labels) the mix in `stress/seed/profiles.py::DEFAULT_MIX` must be retuned. I8
   (ladder replay) will see 5,000 seed workers with statuses but no `score_events`; the checker
   should skip `display_name LIKE 'seed-worker-%'` or I8 needs seeded events. I3 passes
   (every label has a matching lease row).
3. `stress/results/seed/manifest.json` is written at the end of a full run; run_experiment can read
   project ids / worker scheme from it (or derive them with the md5 recipes above).
4. Breaker must run `snapshot` once after the seed, and `restore` (delta) between runs of C; never
   `down -v` the seeded volumes (it would delete the working volumes, golden `cpx-seed-*` volumes
   are not compose-owned and survive).
