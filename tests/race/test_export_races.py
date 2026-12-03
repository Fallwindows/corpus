"""An export and a progress read racing bucket moves (real rebalancer), a bulk dry run racing the real
bulk and single resolves; the full checker at the end plus I13 on the exported file (decisions.md #83-#85)."""
from __future__ import annotations

import asyncio
import uuid

import pytest

from corpus.contracts.interfaces import (BulkFilter, BulkRequest, CardType, DecisionChoice as C,
                                         DecisionResolveRequest, ExportRequest)
from corpus.core.export import MemorySink, PgExportService
from corpus.core.progress import PgProgressService
from tests.invariants.check import check_export
from tests.invariants.harness import make_env, run_scenario

from .common import quiesce_and_check
from .test_decision_races import _rejected_cards, _try

pytestmark = pytest.mark.asyncio(loop_scope="function")


async def test_export_and_progress_during_bucket_moves(tmp_path):
    from corpus.rebalancer import PgRebalancer
    async with make_env(4, run_dir=tmp_path / "run", pool_max=12) as env:
        project, _l, _r, _a, scenario_pump = await run_scenario(env, n_tasks=90, seed=11, buckets=[b for b in range(0, 90)])
        pid = project.project_id
        per_bucket: dict[int, int] = {}
        for sid in env.pools.shard_ids():
            for r in await (await env.pools.shard(sid)).fetch(
                    "SELECT bucket, count(*) AS n FROM tasks WHERE state='approved' AND kind IN ('label','double_label') AND project_id=$1 GROUP BY 1", pid):
                per_bucket[r["bucket"]] = r["n"]
        assert sum(per_bucket.values()) > 20
        hot = sorted(per_bucket, key=lambda b: -per_bucket[b])[:8]

        async def slow(point, b):
            if point == "phase:fenced":
                await asyncio.sleep(0.03)
        rb = PgRebalancer(env.pools, None, env.redis, env.cfg, hook=slow)
        sink: list[MemorySink] = []
        svc = PgExportService(env.pools, env.router, env.cfg, page_size=1,
                              sink_factory=lambda *_: (sink.append(MemorySink()) or sink[-1]))
        prog = PgProgressService(env.pools, env.router, env.cfg)
        stop = asyncio.Event()
        moves: list[str] = []

        async def mover():
            i = 0
            while not stop.is_set():
                b = hot[i % len(hot)]
                cur = await env.router.shard_for_bucket(b)
                tgt = next(s for s in env.pools.shard_ids() if s != cur)
                out = await rb.move_bucket_outcome(b, tgt, drain_wait_s=10)
                moves.append(out.status)
                i += 1

        async def progress_reader():
            seen = []
            while not stop.is_set():
                prog._cache.clear()
                r = await prog.progress(project_id=pid)
                seen.append(r.vendors[0].projects[0].tasks["approved"])
                await asyncio.sleep(0.01)
            return seen

        mv, pr = asyncio.create_task(mover()), asyncio.create_task(progress_reader())
        job, _ = await svc.create(uuid.uuid4(), "race", ExportRequest(project_id=pid))
        await svc.wait(job.job_id)
        stop.set()
        await mv
        seen = await pr
        done = await svc.get(job.job_id)
        assert done.status == "done", done.error
        assert len(moves) >= 2 and all(m == "cleaned" for m in moves), moves
        # a bucket that moves is never missed or counted twice, by the export or by the progress read
        assert set(seen) == {sum(per_bucket.values())}, seen
        lines = bytes(sink[0].data).decode().splitlines()
        assert len(lines) == done.rows and 0 < len(lines) <= sum(per_bucket.values())
        await quiesce_and_check(env, pump=scenario_pump)
        rep = await check_export(env.identity_dsn, lines, pid)
        assert rep.ok, rep.summary()


async def test_bulk_dry_runs_racing_the_real_bulk_and_singles(tmp_path):
    async with make_env(4, run_dir=tmp_path / "run") as env:
        project, cards = await _rejected_cards(env, 24)
        dec = env.decisions
        adm, one = uuid.uuid4(), uuid.uuid4()
        flt = BulkFilter(kind=CardType.REVIEW_REJECT, project_id=project.project_id)
        dry = BulkRequest(filter=flt, choice=C.UPHOLD, dry_run=True)

        async def dry_runs():
            return [await dec.bulk(adm, None, dry) for _ in range(12)]
        real = _try(dec.bulk(adm, uuid.uuid4().hex, BulkRequest(filter=flt, choice=C.UPHOLD, note="n", expected_count=24)))
        singles = asyncio.gather(*(_try(dec.resolve(one, c, uuid.uuid4().hex, DecisionResolveRequest(choice=C.OVERTURN)))
                                   for c, _ in cards[:6]))
        outs, real_out, single_out = await asyncio.gather(dry_runs(), real, singles)
        assert all(o.dry_run and 0 <= o.count <= 24 and not o.capped for o in outs)
        counts = [o.count for o in outs]
        assert counts == sorted(counts, reverse=True)        # only ever goes down while cards get resolved
        assert real_out[0] in ("OK", "INVALID_STATE") and all(o in ("OK", "INVALID_STATE") for o, _ in single_out)
        assert (await dec.bulk(adm, None, dry)).count == (0 if real_out[0] == "OK" else 24 - sum(o == "OK" for o, _ in single_out))
        # dry runs wrote nothing: every bulk_id row belongs to the real run
        n_bulk = sum([await (await env.pools.shard(s)).fetchval("SELECT count(*) FROM disputes WHERE bulk_id IS NOT NULL")
                      for s in env.pools.shard_ids()])
        assert n_bulk <= 24
        await quiesce_and_check(env)
