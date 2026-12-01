"""CLI:  python -m stress.seed <generate|verify|snapshot|restore|info> ...

Run real seeds under the SSD guard:
  python -m stress.diskguard run --phase seed -- python -m stress.seed generate --assets 20000000 \
      --shards <dsn,dsn,..> --identity <dsn>
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from stress.seed import estimate, gen, profiles as P, snapshot as snap

DEFAULT_SHARDS = ",".join(f"postgresql://corpus:corpus@127.0.0.1:{16540 + i}/corpus" for i in range(4))
DEFAULT_IDENTITY = "postgresql://corpus:corpus@127.0.0.1:16530/corpus_identity"
DEFAULT_CONTAINERS = ",".join(f"cpx-shard-{i}" for i in range(4)) + ",cpx-identity"
MANIFEST = estimate.RESULTS / "seed" / "manifest.json"


def params(a) -> P.SeedParams:
    return P.SeedParams(assets=a.assets, tasks_per_asset=a.tasks_per_asset, projects=a.projects,
                        workers=a.workers, gold_per_project=a.gold_per_project)


def common(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--assets", type=int, default=20_000_000)
    sp.add_argument("--tasks-per-asset", type=int, default=3)
    sp.add_argument("--projects", type=int, default=3)
    sp.add_argument("--workers", type=int, default=5000)
    sp.add_argument("--gold-per-project", type=int, default=300)
    sp.add_argument("--shards", default=DEFAULT_SHARDS, help="comma-separated shard DSNs, shard-0 first")
    sp.add_argument("--identity", default=DEFAULT_IDENTITY)


async def cmd_generate(a) -> int:
    p = params(a)
    shards = [s for s in a.shards.split(",") if s]
    log = print
    log(f"sampling {a.sample_assets:,} assets on a throw-away DB to estimate disk ...")
    s = await estimate.sample(shards[0], p, a.sample_assets, concurrency=min(8, a.workers_per_shard * len(shards)),
                              device_floor_per_asset=a.device_floor_b_per_asset)
    import dataclasses
    done = await gen.done_assets(shards)
    p_left = dataclasses.replace(p, assets=max(p.assets - done, 1)) if done else p
    if done:
        log(f"resuming: {done:,} assets already seeded; estimating the remaining {p_left.assets:,}")
    pl = estimate.plan(s, p_left, vacuum=not a.no_vacuum, budget_gb=a.budget_gb)
    if s.device_measured_per_asset is None:
        log("WARNING: device byte counter unreadable during the sample; using the floor only")
    log(f"sample: {s.assets:,} assets / {s.tasks:,} tasks in {s.seconds:.1f}s = {s.assets_per_s:,.0f} assets/s; "
        f"{s.bytes_per_asset:,.0f} B/asset on disk, WAL/data = {s.wal_ratio:.2f}")
    log(pl.text())
    if a.dry_run:
        return 0 if pl.ok else 2
    if not pl.ok and not a.force_budget:
        log("refusing to run (pass --force-budget only with the user's OK)")
        return 2
    stop = asyncio.Event()
    gen.install_signal_handlers(stop)
    boost = a.wal_boost_gb if _local_shards(shards) else 0
    if a.wal_boost_gb and not boost:
        log("WAL boost skipped: shard DSNs are not 127.0.0.1:16540-16547")
    guard = (s.wal_bytes / s.assets) * a.wal_guard_factor
    dguard = estimate.DeviceTripwire(s.device_per_asset, a.device_guard_factor, a.device_warmup_assets)
    if dguard.base is None:
        log("refusing to run: device byte counter unreadable (cannot enforce the SSD tripwire)")
        return estimate.EXIT_TRIPWIRE
    res = await gen.generate(p, shards, a.identity, workers_per_shard=a.workers_per_shard,
                             batch_buckets=a.batch_buckets, vacuum=not a.no_vacuum, max_buckets=a.max_buckets,
                             wal_boost_gb=boost or None, wal_guard_per_asset=guard, device_guard=dguard, log=log, stop=stop)
    log(json.dumps(res))
    if res.get("device_tripwire"):
        log("device tripwire: stopped (resumable). Do NOT resume without the user's OK and a re-estimate.")
        return estimate.EXIT_TRIPWIRE
    if res["interrupted"]:
        log("interrupted: re-run the same command to resume from the bucket checkpoints")
        return 130
    rep = await gen.verify(shards, a.identity, p, sample_buckets=a.verify_buckets) if a.max_buckets is None else None
    gen.write_manifest(Path(a.manifest), p, res, rep)
    if rep is not None:
        log("verify: " + ("OK" if rep["ok"] else "PROBLEMS: " + "; ".join(rep["problems"])))
        return 0 if rep["ok"] else 1
    return 0


def _local_shards(dsns: list[str]) -> bool:
    from urllib.parse import urlsplit
    for d in dsns:
        u = urlsplit(d)
        if u.hostname not in ("127.0.0.1", "localhost") or not (16540 <= (u.port or 0) <= 16547):
            return False
    return True


async def cmd_verify(a) -> int:
    rep = await gen.verify([s for s in a.shards.split(",") if s], a.identity, params(a),
                           sample_buckets=a.verify_buckets)
    print(json.dumps(rep, indent=2))
    return 0 if rep["ok"] else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m stress.seed")
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("generate", help="seed shards (resumable); --dry-run prints the disk estimate only")
    common(g)
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--sample-assets", type=int, default=34000)
    g.add_argument("--workers-per-shard", type=int, default=4)
    g.add_argument("--batch-buckets", type=int, default=4)
    g.add_argument("--budget-gb", type=float, default=estimate.BUDGET_TARGET_GB)
    g.add_argument("--force-budget", action="store_true")
    g.add_argument("--no-vacuum", action="store_true")
    g.add_argument("--wal-boost-gb", type=int, default=24,
                   help="seeding-only max_wal_size (+1h checkpoint_timeout); 0 disables. Without it WAL is 5-10x data")
    g.add_argument("--wal-guard-factor", type=float, default=2.0,
                   help="stop (resumable) if WAL/asset exceeds this x the sample's WAL/asset")
    g.add_argument("--device-guard-factor", type=float, default=1.5,
                   help="stop (resumable, exit 3) if device bytes/asset exceeds this x the estimate after warm-up")
    g.add_argument("--device-warmup-assets", type=int, default=20000)
    g.add_argument("--device-floor-b-per-asset", type=float, default=estimate.MEASURED_DEVICE_B_PER_ASSET,
                   help="lower bound for device bytes/asset (measured ~110 KB under Docker Desktop, FINDING-307)")
    g.add_argument("--max-buckets", type=int, default=None, help="testing: seed only N buckets per shard")
    g.add_argument("--verify-buckets", type=int, default=64, help="sampled buckets for post-run verify (0=all)")
    g.add_argument("--manifest", default=str(MANIFEST))
    v = sub.add_parser("verify")
    common(v)
    v.add_argument("--verify-buckets", type=int, default=64)
    s = sub.add_parser("snapshot", help="ONCE: copy shard data volumes into cpx-seed-* volumes")
    s.add_argument("--containers", default=DEFAULT_CONTAINERS)
    s.add_argument("--prefix", default="cpx-seed-")
    s.add_argument("--no-restart", action="store_true")
    r = sub.add_parser("restore", help="reset working volumes to the golden snapshot")
    r.add_argument("--containers", default=DEFAULT_CONTAINERS)
    r.add_argument("--prefix", default="cpx-seed-")
    r.add_argument("--mode", choices=["delta", "copy"], default="delta")
    r.add_argument("--check", action="store_true", help="read-only compare (0 diffs expected)")
    sub.add_parser("info")
    a = ap.parse_args(argv)
    if getattr(a, "verify_buckets", None) == 0:
        a.verify_buckets = None
    if a.cmd == "generate":
        return asyncio.run(cmd_generate(a))
    if a.cmd == "verify":
        return asyncio.run(cmd_verify(a))
    if a.cmd == "snapshot":
        snap.snapshot(a.containers.split(","), a.prefix, restart=not a.no_restart)
        return 0
    if a.cmd == "restore":
        print(json.dumps(snap.restore(a.containers.split(","), a.prefix, mode=a.mode, check_only=a.check), indent=2))
        return 0
    if a.cmd == "info":
        print(json.dumps(snap.info(), indent=2))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
