# FINDING-303: split policy picks a near-arbitrary shard because claim routing equalises per-shard load → lopsided 1→4 layout (2048/1024/512/512)

**Severity:** low (capacity/efficiency; no correctness impact). **Clause:** behavior.md §0 (claims go to the
least-loaded shard) + §8 (split the shard whose pressure > SPLIT_HIGH, move the busiest half).
**Component:** `corpus/rebalancer/policy.py` (`choose_hot`) interacting with `corpus/core/routing` claim order.

## Observed — B final `stress/results/B/20261130T170252Z` (rebalancer env `stress/results/epoch-B2/rebalancer.env`)
Splits: 17:05:42Z shard-0→shard-1 (2048), 17:09:04Z shard-0→shard-2 (1024), 17:11:52Z **shard-2→shard-3 (512)**.
Final map: shard-0 1024, **shard-1 2048**, shard-2 512, shard-3 512. Per-shard xact/s in the 35 s before the third
decision (sidecar_B.csv): shard-0 574, shard-1 546, shard-2 606. Because the router sends every claim (and so the
follow-up submit) to the least-loaded shard, per-shard transaction rates converge regardless of how many buckets a
shard owns; the "hottest" shard is then whichever is marginally ahead (here shard-2, just after receiving 1024
buckets), and the shard holding half of all data (shard-1) is never split once MAX_SHARDS is reached.

## Repro
Same as experiment B (see BREAKER_PROGRESS.md step 3b); `docker exec cpx-identity psql -U corpus corpus_identity -c
"select shard_id,count(*) from bucket_shard_map group by 1"` after the run.

## Expected
A 1→2→4 split yields ~1024 buckets per shard. Options: break near-ties (within e.g. 10 %) by bucket count / DB size,
or base the split choice on owned data + write heat rather than xact rate that the claim router deliberately equalises.
