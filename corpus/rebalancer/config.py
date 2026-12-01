"""Rebalancer tuning knobs (behavior.md §8). Every field can be overridden by the env var
`CORPUS_REBAL_<FIELD_NAME_UPPER>` or by passing `RebalancerConfig(...)` to `PgRebalancer`."""
from __future__ import annotations

import os
from dataclasses import dataclass, fields, replace


@dataclass(frozen=True)
class RebalancerConfig:
    # ---- policy ---------------------------------------------------------------------------
    interval_s: float = 5.0              # tick period of `run`
    split_high: float = 0.80             # pressure above which a shard is "hot" (1.0 = at capacity)
    split_sustain_s: float = 30.0        # hot for this long => split
    split_cooldown_s: float = 30.0       # after a split finishes, wait before deciding another
    max_shards: int = 8                  # local docker range 16540..16547
    split_strategy: str = "busiest_half"  # or "balanced" (snake partition: half the buckets, ~half the load)
    # pressure normalisers: each component is value / capacity; pressure = max(components)
    xact_capacity_tps: float = 2000.0
    backend_capacity: float = 24.0
    p95_target_ms: float = 250.0
    inflight_capacity: float = 48.0
    size_capacity_bytes: float = 200e9
    count_decay: float = 0.8             # EWMA decay of per-bucket write counts per tick
    count_scan_max: int = 200_000        # max outbox rows scanned per shard per tick
    shardload_ttl_s: int = 30
    # ---- moving -----------------------------------------------------------------------------
    move_batch: int = 64                 # buckets moved per tick
    move_concurrency: int = 4            # buckets moved in parallel within a batch
    move_pause_s: float = 0.02           # pause between buckets (per worker)
    # ---- move throttle (FINDING-301) --------------------------------------------------------
    # New planned moves are throttled while the shard's aggregate API p95 exceeds BOTH
    # throttle_factor x baseline AND throttle_min_p95_ms. baseline = the baseline_percentile of
    # aggregate p95 samples from the last baseline_window_s, recorded only while not throttled.
    # Even while throttled, min_progress_batch planned moves start every min_progress_interval_s,
    # so a split always completes.
    throttle_factor: float = 2.0
    throttle_min_p95_ms: float = 250.0
    baseline_window_s: float = 300.0
    baseline_percentile: float = 0.2
    min_progress_interval_s: float = 10.0
    min_progress_batch: int = 8
    # API stats aggregation over the per-process `{prefix}apistats:{shard}:{proc}` hashes:
    # processes with count_10s < apistats_min_count (e.g. the host sweeper) are ignored for p95;
    # apistats_merge = "weighted" (count-weighted mean of per-process p95) or "max".
    apistats_min_count: int = 20
    apistats_merge: str = "weighted"
    page_rows: int = 2000                # rows per upsert statement
    catchup_min_rows: int = 500          # stop catching up once a pass copies fewer rows
    catchup_max_passes: int = 8
    # "full": contract-literal FULL upsert re-copy under the fence (behavior.md §8 step 4).
    # "diff": full md5 row-diff of the bucket in one snapshot, upserting only differing rows —
    #         same end state, much shorter fenced window on big buckets (see handoff).
    fenced_recopy: str = "full"
    fence_budget_s: float = 5.0          # abort (unfence) if the fenced window would exceed this
    fence_lock_timeout_ms: int = 2000    # lock_timeout for the fence UPDATE
    fence_attempts: int = 3
    drain_timeout_s: float = 60.0        # move_bucket(): wait this long for the source outbox drain
    tick_drain_wait_s: float = 0.5       # tick(): don't block on drains; finish them next tick
    max_attempts: int = 3                # aborted migrations retried this many times
    max_drive_failures: int = 3          # tick(): abort a pre-switch migration after N failed drives
    lock_wait_s: float = 30.0            # wait for the per-bucket advisory lock
    events_log_path: str | None = None   # JSONL of BucketMoved / ShardProvisioned (stress recorder)

    @classmethod
    def from_env(cls, **overrides) -> "RebalancerConfig":
        kw = {}
        for f in fields(cls):
            raw = os.environ.get(f"CORPUS_REBAL_{f.name.upper()}")
            if raw is None:
                continue
            typ = type(f.default) if f.default is not None else str
            kw[f.name] = typ(raw) if typ in (int, float, str) else raw
        kw.update(overrides)
        return cls(**kw)

    def with_(self, **kw) -> "RebalancerConfig":
        return replace(self, **kw)
