"""Pure split policy (no I/O, injected clock) — unit-testable with synthetic pressure."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from corpus.rebalancer.config import RebalancerConfig


@dataclass
class ShardSample:
    shard_id: str
    t: float                       # monotonic seconds
    xacts: int                     # pg_stat_database xact_commit + xact_rollback (cumulative)
    active_backends: int
    db_bytes: int
    p95_ms: float | None = None    # aggregate API p95 over live processes (aggregate_apistats; may be None)
    inflight: float | None = None  # sum of in-flight requests over live API processes


def pressure(prev: ShardSample | None, cur: ShardSample, cfg: RebalancerConfig
             ) -> tuple[float, dict[str, float]]:
    """pressure = max over normalised components (1.0 = at configured capacity)."""
    comp: dict[str, float] = {}
    if prev is not None and cur.t > prev.t and cur.xacts >= prev.xacts:
        comp["xact"] = (cur.xacts - prev.xacts) / (cur.t - prev.t) / cfg.xact_capacity_tps
    else:
        comp["xact"] = 0.0
    comp["backends"] = cur.active_backends / cfg.backend_capacity
    comp["size"] = cur.db_bytes / cfg.size_capacity_bytes
    if cur.p95_ms is not None:
        comp["p95"] = cur.p95_ms / cfg.p95_target_ms
    if cur.inflight is not None:
        comp["inflight"] = cur.inflight / cfg.inflight_capacity
    return max(comp.values()), comp


@dataclass
class SustainTracker:
    """Tracks for how long each shard has been continuously above `split_high`."""
    cfg: RebalancerConfig
    since: dict[str, float] = field(default_factory=dict)

    def update(self, shard_id: str, p: float, now: float) -> bool:
        if p > self.cfg.split_high:
            t0 = self.since.setdefault(shard_id, now)
            return now - t0 >= self.cfg.split_sustain_s
        self.since.pop(shard_id, None)
        return False

    def reset(self) -> None:
        self.since.clear()


NEAR_TIE_BAND = 0.10


def choose_hot(pressures: dict[str, float], sustained: dict[str, bool],
               bucket_counts: Mapping[str, int] | None = None,
               db_bytes: Mapping[str, int] | None = None,
               near_tie_band: float = NEAR_TIE_BAND) -> str | None:
    """The shard to split among those with sustained pressure (FINDING-303).

    Claim routing equalises per-shard load, so pressure alone is a near-arbitrary pick. Candidates
    whose pressure is within `near_tie_band` (relative, default 10 %) of the hottest are tie-broken
    by owned bucket count (most first), then DB size (largest first), then higher pressure, then
    lowest shard id. Without `bucket_counts`/`db_bytes` this is the plain hottest-first rule.
    """
    cands = [s for s, ok in sustained.items() if ok]
    if not cands:
        return None
    top = max(pressures.get(s, 0.0) for s in cands)
    floor = top * (1.0 - near_tie_band)
    near = [s for s in cands if pressures.get(s, 0.0) >= floor]
    bc, sz = bucket_counts or {}, db_bytes or {}
    return sorted(near, key=lambda s: (-bc.get(s, 0), -sz.get(s, 0), -pressures.get(s, 0.0), s))[0]


def choose_buckets(owned: list[int], counts: dict[int, float],
                   strategy: str = "busiest_half") -> list[int]:
    """Which buckets of the hot shard move to the new shard: HALF of them (floor).

    busiest_half: the half with the most recent writes (behavior.md §8; ties by bucket number).
    balanced:     snake partition of the busiest-first order (A B B A A B B A ...): exactly half the
                  buckets AND ~half the load, so the new shard isn't immediately the hot one when
                  load is skewed.
    """
    order = sorted(owned, key=lambda b: (-counts.get(b, 0.0), b))
    half = len(order) // 2
    if half == 0:
        return []
    if strategy == "busiest_half":
        return sorted(order[:half])
    if strategy == "balanced":
        moved = [b for i, b in enumerate(order) if (i % 4) in (1, 2)]
        if len(moved) > half:
            moved = moved[:half]
        elif len(moved) < half:  # odd tail
            rest = [b for b in order if b not in set(moved)]
            moved += rest[: half - len(moved)]
        return sorted(moved)
    raise ValueError(f"unknown split_strategy {strategy!r}")


def next_shard_id(existing: list[str]) -> str:
    nums = [int(s.rsplit("-", 1)[1]) for s in existing if s.rsplit("-", 1)[-1].isdigit()]
    return f"shard-{(max(nums) + 1) if nums else 0}"


def _num(h: Mapping[Any, Any], name: str) -> float | None:
    v = h.get(name)
    if v is None:
        v = h.get(name.encode())
    if v is None:
        return None
    try:
        return float(v.decode() if isinstance(v, bytes) else v)
    except (TypeError, ValueError):
        return None


def aggregate_apistats(procs: Iterable[Mapping[Any, Any]], cfg: RebalancerConfig
                       ) -> tuple[float | None, float | None]:
    """Merge per-process API stats hashes (fields p95_ms, inflight, count_10s; str or bytes keys)
    of one shard into (p95_ms, inflight).

    * p95: over processes with count_10s >= apistats_min_count only (a sweeper doing 10 req/10 s
      must not set the figure); "weighted" = count-weighted mean of their p95s (approximates the
      fleet p95 without one tiny/noisy process dominating), "max" = the worst of them. None when no
      process qualifies (too little traffic to say anything).
    * inflight: sum over ALL processes (the shard's total in-flight requests), None if no process.
    """
    procs = list(procs)
    if not procs:
        return None, None
    inflight = sum(_num(h, "inflight") or 0.0 for h in procs)
    used = []
    for h in procs:
        n, p = _num(h, "count_10s"), _num(h, "p95_ms")
        if n is not None and p is not None and n >= cfg.apistats_min_count and p > 0:
            used.append((n, p))
    if not used:
        return None, inflight
    if cfg.apistats_merge == "max":
        return max(p for _, p in used), inflight
    if cfg.apistats_merge != "weighted":
        raise ValueError(f"unknown apistats_merge {cfg.apistats_merge!r}")
    return sum(n * p for n, p in used) / sum(n for n, _ in used), inflight


class MoveThrottle:
    """Throttle for planned bucket moves (behavior.md §8 "throttled so moving never doubles
    latency"; FINDING-301). Pure, clock-injected (callers pass `now`).

    * `observe(sid, p95, now)` records the shard's aggregate p95 into a rolling window
      (`baseline_window_s`) — only while not throttled, so a move-induced slowdown never becomes
      its own baseline. Samples age out even while throttled, so a sustained new latency level
      becomes the baseline after at most `baseline_window_s`.
    * baseline = `baseline_percentile` of the window (a low percentile: robust to spikes, and on a
      rising load it reflects the level before the rise).
    * a shard is "hot" when p95 > throttle_factor x baseline AND p95 > throttle_min_p95_ms (no
      baseline or no p95 → not hot).
    * `planned_allowance(shards, p95s, now)` → how many planned moves may start this tick:
      `move_batch` when no involved shard is hot; otherwise `min_progress_batch` if at least
      `min_progress_interval_s` passed since planned moves last started, else 0. So a split always
      completes: worst case it moves min_progress_batch buckets per min_progress_interval_s.
    """

    def __init__(self, cfg: RebalancerConfig):
        self.cfg = cfg
        self.hist: dict[str, deque[tuple[float, float]]] = {}
        self.throttled = False
        self.last_planned_start: float | None = None

    def _prune(self, sid: str, now: float) -> deque:
        h = self.hist.setdefault(sid, deque())
        cutoff = now - self.cfg.baseline_window_s
        while h and h[0][0] < cutoff:
            h.popleft()
        return h

    def observe(self, sid: str, p95: float | None, now: float) -> None:
        h = self._prune(sid, now)
        if p95 is not None and p95 > 0 and not self.throttled:
            h.append((now, p95))

    def baseline(self, sid: str, now: float) -> float | None:
        h = self._prune(sid, now)
        if not h:
            return None
        xs = sorted(v for _, v in h)
        return xs[min(len(xs) - 1, int(self.cfg.baseline_percentile * len(xs)))]

    def hot(self, sid: str, p95: float | None, now: float) -> bool:
        if p95 is None:
            return False
        base = self.baseline(sid, now)
        return (base is not None and p95 > self.cfg.throttle_factor * base
                and p95 > self.cfg.throttle_min_p95_ms)

    def planned_allowance(self, shards: Iterable[str], p95s: Mapping[str, float | None],
                          now: float) -> int:
        self.throttled = any(self.hot(s, p95s.get(s), now) for s in shards)
        if not self.throttled:
            return self.cfg.move_batch
        if self.last_planned_start is None or \
                now - self.last_planned_start >= self.cfg.min_progress_interval_s:
            return self.cfg.min_progress_batch
        return 0

    def started(self, now: float) -> None:
        self.last_planned_start = now

    def idle(self) -> None:
        """No live migrations: nothing to throttle, baselines keep refreshing."""
        self.throttled = False
