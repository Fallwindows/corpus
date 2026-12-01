# FINDING-301: the rebalancer's move throttle stalls a split indefinitely while load stays high — its p95 "baseline" is a random process's sample (last-writer-wins `apistats` hash)

**Severity:** high (self-scaling liveness: the hot shard is never relieved while it is hot; experiment B
cannot reach 1→2→4 under sustained load with default config). No data loss.
**Clause:** SPEC "When a shard crosses a threshold, it … moves buckets to the new shard while the system stays
online"; behavior.md §8 ("throttled so moving never doubles latency"); rebalancer handoff ("Throttle … This path
is **not covered by a test**").
**Code:** `corpus/rebalancer/rebalancer.py` `_throttled()` (l.110-117), baseline captured once at split time
(l.272-275: `self._baseline_p95[sid] = prev.p95_ms`); the API stats source is the Redis hash
`{prefix}apistats:{shard}`, which every process (each API pod, the host sweeper, the ladder…) overwrites
with its OWN p95 (`corpus/core/routing/router.py` ~l.250, fields `p95_ms, count_10s, proc`).

## Observed (experiment B run `stress/results/B/20261130T161406Z`*, rebalancer config in `stress/results/epoch-B/rebalancer.env`)
- 16:18:04Z split shard-0 → shard-1 decided (pressure 1.30 > 0.8 for 30 s), 2048 buckets planned.
- First batch (256 buckets) moved in 16 s (fence p50 145 ms, max 235 ms, ~440 rows/bucket).
- From 16:18:20Z on, every tick logs `throttled: API p95 > 2.0x baseline; finishing in-flight moves only`;
  no further bucket moved for the rest of the peak (load 60 users, 8 API pods) — shard-0 stays at 3840 buckets.
- The hash the throttle reads flips between processes every few hundred ms (sampled 8× at 0.7 s):
  ```
  93.521 259 cpx-api-…-v84wn        25.145 10 <host sweeper pid 20030>   87.494 316 cpx-api-…-kfsxj
  81.034 293 cpx-api-…-z86tp        23.979 10 <host sweeper>             94.506 266 cpx-api-…-g9s84
  ```
  So the "baseline" is whichever process wrote last at split time (here plausibly the sweeper: 10 requests/10 s,
  p95 ≈ 24 ms) and the "current" value is another random process. A pod's normal p95 (~90 ms) is > 2 × 24 ms, so
  the throttle never releases while any pod serves traffic.
- Even with a correct aggregate, a baseline taken at split time on a *rising* load (the reason for splitting)
  makes "current > 2 × baseline" sticky as load keeps growing; there is no time limit / minimum progress rate.

\* run dir = the B run started 16:14Z (see BREAKER_PROGRESS.md for the exact name).

## Repro
```
# 1 shard, 1 API pod, HPA 1..8, rebalancer with the env in stress/results/epoch-B/rebalancer.env
# (xact_capacity_tps=600, default throttle_factor=2.0), then
PYTHONPATH=$PWD .venv/bin/python -m stress.run_experiment B --base-url http://127.0.0.1:16880 --processes 4 \
  --start-users 6 --ramp-steps 5 --hold-s 60 --step-s 60 --peak-hold-s 900 --cool-s 300
grep throttled stress/results/epoch-B/rebalancer.log | head; docker exec cpx-redis redis-cli hgetall cpx:apistats:shard-0
```

## Expected
Moves keep making progress under load (bounded slow-down, not a stop): aggregate API stats per shard across
processes (e.g. per-process keys + max/percentile merge, ignoring processes with tiny counts), compare against a
rolling or absolute target rather than a one-off sample, and guarantee a minimum move rate (or a max throttle time).
