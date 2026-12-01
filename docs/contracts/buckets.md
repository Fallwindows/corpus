# Buckets and routing (summary; the normative text is behavior.md §0, §1 and §8)

- 4096 fixed buckets. `bucket_of(sha256_hex) = int(sha256_hex[:3], 16)`. Implemented ONLY in
  `corpus/common/ids.py`.
- Every row of an asset — the asset, all its tasks, labels, reviews, pairs, disputes, ledger rows,
  idempotency keys and outbox events — carries the asset's bucket and lives on one shard.
- `bucket_shard_map` (identity DB) is the routing truth; `routing_version` bumps on every change.
- Each shard's `owned_buckets` is the write-permission truth. A write is legal only if the bucket is
  `active` there, checked inside the writing transaction (FOR SHARE). This makes stale routers safe:
  they get `WrongShard`, refresh, retry with the same idempotency key.
- `task_ref = "t" + f"{bucket:03x}" + task_id.hex`, `dispute_ref = "d" + f"{bucket:03x}" + dispute_id.hex`.
- Start state (prod and the self-scaling demo): one shard, all 4096 buckets active on `shard-0`.
  CI / break-it tests: 4 shards with buckets assigned round-robin (`bucket % 4`).
- Bucket move: planned → copying → catching_up → fenced → switched → cleaned (behavior.md §8).
