"""Shared bits for the race tests (imported relatively within tests/race)."""
from __future__ import annotations

import os

from tests.invariants.check import check
from tests.invariants.harness import Env, Pump, expire_leases, sweep_all, write_metrics

ROUNDS = int(os.environ.get("CORPUS_RACE_ROUNDS", "200"))
CLAIMERS = int(os.environ.get("CORPUS_RACE_CLAIMERS", "1000"))
PROCS = int(os.environ.get("CORPUS_RACE_PROCS", "4"))


async def quiesce_and_check(env: Env, *, pump: Pump | None = None, expire: bool = True,
                            allow_extra: bool = False):
    """Expire + sweep every lease, relay every outbox, deliver to the ladder, write the metrics
    JSON and run the full checker. Asserts zero violations (and zero extra contract violations
    unless allow_extra)."""
    if expire:
        await expire_leases(env.pools)
        await sweep_all(env)
    pump = pump or Pump(env)
    for _ in range(50):            # sagas emit new events while consuming: pump to a fixpoint
        if not await pump():
            break
    write_metrics(env.run_dir, pump.pub.events)
    rep = await check(env.identity_dsn, env.run_dir)
    assert rep.ok, rep.summary(60)
    if not allow_extra:
        assert not rep.extra, rep.summary(60)
    return rep
