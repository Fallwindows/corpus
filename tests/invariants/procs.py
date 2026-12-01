"""Multi-process load for the race tests: each child is a separate OS process with its own event
loop, asyncpg pools, Redis client, router and services (the real stack), synchronised with the
parent per round through a multiprocessing Barrier.

Import as `tests.invariants.procs` (spawned children re-import it by that name).
"""
from __future__ import annotations

import asyncio
import multiprocessing as mp
import os
import traceback
import uuid
from dataclasses import dataclass
from typing import Any

from corpus.common.errors import CorpusError

CTX = mp.get_context("spawn")


def outcome(e: BaseException) -> str:
    """Contract errors → their code; anything else is UNEXPECTED (decisions.md #14: services must
    only surface CorpusError — a raw asyncpg error / deadlock / AssertionError is a finding)."""
    if isinstance(e, CorpusError):
        return e.code.value
    return f"UNEXPECTED:{type(e).__name__}:{e}"


@dataclass
class Fleet:
    procs: list
    barrier: Any
    results: Any

    def wait(self, timeout: float = 120.0) -> None:
        self.barrier.wait(timeout)

    async def await_barrier(self, timeout: float = 120.0) -> None:
        await asyncio.to_thread(self.barrier.wait, timeout)

    def drain(self, n: int, timeout: float = 120.0) -> list:
        return [self.results.get(timeout=timeout) for _ in range(n)]

    def join(self, timeout: float = 60.0) -> None:
        for p in self.procs:
            p.join(timeout)
        for p in self.procs:
            if p.is_alive():
                p.terminate()          # PIDs we started ourselves (coexistence rule 2)
                p.join(5)


def start_fleet(cluster, specs: list[dict], *, pool_max: int = 8) -> Fleet:
    barrier = CTX.Barrier(len(specs) + 1)
    results = CTX.Queue()
    procs = []
    for spec in specs:
        p = CTX.Process(target=_child, args=(cluster, spec, barrier, results, pool_max), daemon=True)
        p.start()
        procs.append(p)
    return Fleet(procs, barrier, results)


def _child(cluster, spec: dict, barrier, results, pool_max: int) -> None:
    try:
        asyncio.run(_child_main(cluster, spec, barrier, results, pool_max))
    except BaseException as e:  # noqa: BLE001 — report and let the parent fail the test
        results.put(("CRASH", os.getpid(), "".join(traceback.format_exception(e))))
        try:
            barrier.abort()
        except Exception:
            pass


async def _bwait(barrier) -> None:
    await asyncio.to_thread(barrier.wait, 120.0)


async def _child_main(cluster, spec: dict, barrier, results, pool_max: int) -> None:
    from tests.invariants.harness import AckLog, build_services, close_services
    cfg, pools, r, router, cache, engine, reviews, admin, ladder = await build_services(
        cluster, pool_max=pool_max)
    acks = AckLog(spec["run_dir"] + "/acks.jsonl") if spec.get("run_dir") else None
    try:
        await _bwait(barrier)          # ready
        job = spec["job"]
        if job == "claim_storm":
            await _claim_storm(engine, spec, barrier, results, acks)
        elif job == "submit_flood":
            await _submit_flood(engine, spec, barrier, results, acks)
        else:
            raise ValueError(job)
    finally:
        await close_services(pools, r, router)


async def _claim_storm(engine, spec, barrier, results, acks) -> None:
    from corpus.contracts.interfaces import ClaimRequest
    workers = [uuid.UUID(w) for w in spec["workers"]]
    req = ClaimRequest(project_id=uuid.UUID(spec["project_id"]))

    async def one(w):
        try:
            lease = await engine.claim(w, req)
        except BaseException as e:  # noqa: BLE001
            return (str(w), None, None, outcome(e))
        if lease is None:
            return (str(w), None, None, "NONE")
        if acks:
            acks.claim(w, lease)
        return (str(w), lease.task_ref, lease.lease_token, "LEASED")

    for rnd in range(spec["rounds"]):
        await _bwait(barrier)       # parent seeded the round's task
        out = await asyncio.gather(*(one(w) for w in workers))
        results.put(("claim", rnd, os.getpid(), out))
        await _bwait(barrier)       # round done


async def _submit_flood(engine, spec, barrier, results, acks) -> None:
    """Per round the parent publishes the requests through `spec['plan_dir']/<round>.json`:
    a list of {worker, task_ref, token, key, text}; this child runs its slice concurrently."""
    import json
    from pathlib import Path

    from corpus.contracts.interfaces import SubmitRequest
    from tests.invariants.harness import body_hash
    me, nprocs = spec["index"], spec["nprocs"]

    async def one(i, r):
        w = uuid.UUID(r["worker"])
        req = SubmitRequest(lease_token=r["token"], schema_id="freeform", schema_version=1,
                            payload={"text": r["text"]})
        try:
            res, rep = await engine.submit(w, r["task_ref"], r["key"], req)
        except BaseException as e:  # noqa: BLE001
            return (i, outcome(e), None, None)
        if acks:
            acks.submit(w, r["task_ref"], r["key"], res, rep, r["token"])
        return (i, "REPLAY" if rep else "OK", body_hash(res), str(res.label_id))

    for rnd in range(spec["rounds"]):
        await _bwait(barrier)
        plan = json.loads((Path(spec["plan_dir"]) / f"{rnd}.json").read_text())
        mine = [(i, r) for i, r in enumerate(plan) if i % nprocs == me]
        out = await asyncio.gather(*(one(i, r) for i, r in mine))
        results.put(("submit", rnd, os.getpid(), out))
        await _bwait(barrier)
