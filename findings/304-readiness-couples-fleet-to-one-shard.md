# FINDING-304: one slow/recovering shard (or identity) makes EVERY API pod unready → full outage instead of degraded service

**Severity:** high (availability: a single-shard crash becomes a 38 s total outage of all shards; also blocks
chaos tooling). No data loss (checker 0 violations).
**Clause:** SPEC "Chaos under load … recovered in T seconds"; behavior.md §3 (claims try the next shard when one is
unavailable — the engine already degrades gracefully); readiness doc `/readyz` = "identity DB + ≥1 shard reachable".
**Code:** `corpus/api/app.py` `pools_ready()` (l.110-123): probes shards **in order** with `pool.fetchval("SELECT 1")`
and no per-shard timeout, so when shard-0's pool is stuck reconnecting (connect/SSL negotiation hanging until the
asyncpg connect timeout) the probe never reaches healthy shard-1..3; kubelet's 1 s probe timeout fails it.
`deploy/k3d/manifests/api.yaml` readinessProbe has default `timeoutSeconds: 1`, `failureThreshold: 3`.

## Observed — E run `stress/results/E/20261130T173112Z` (4 shards, shard-0 routed through Toxiproxy 16640, 6 pods pinned, 50 users)
- 17:32:47Z `kill_container cpx-shard-0` (back in 10 s per chaos log).
- 17:33:19Z–17:33:57Z (t=122–160 s): **0 acks/s, ~95×503/s** for 38 s although shards 1–3 were healthy. The 503s are
  Traefik's "no available server" (pod logs show no 503s in that window). Events: all 6 pods
  `Readiness probe failed: … context deadline exceeded`; pod log `Failed to restore the pool connection floor; retrying …
  TimeoutError` and `claim: shard shard-0 unavailable`.
- At chaos t=130 s the chaos tool's `api_pods` fault found **"no ready API pods to delete"** (all unready).
- Same pattern for `stop_container cpx-identity` (20 s): t=359–379 s 0 acks/s (identity down → readyz fails on every pod),
  though the status cache (TTL 5 s) and shards could have served in-flight leases.

## Repro
```
docker exec cpx-identity psql -U corpus corpus_identity -c "update shards set dsn='postgresql://corpus:corpus@127.0.0.1:16640/corpus' where shard_id='shard-0'"
kubectl rollout restart deploy/cpx-api   # + restart sweeper/ladder
CORPUS_STRESS_CHAOS_CMD=".venv/bin/python -m stress.attacks.chaos_run stress/attacks/plan_E.yaml" \
  PYTHONPATH=$PWD .venv/bin/python -m stress.run_experiment E --base-url http://127.0.0.1:16880 --processes 4 --users 50 --duration 600
# timeseries.csv: a run of seconds with acks_s=0 and err_by_code {"503":~95} ~30 s after the cpx-shard-0 kill
```

## Expected
Readiness must reflect "this pod can serve", not "every dependency is healthy": probe shards concurrently with a
short per-shard timeout (ready if any shard answers), or make `/readyz` local-only (process up, pools initialised)
and let request-level 503 + Retry-After handle dependency outages. Never let one dependency remove the whole fleet.
