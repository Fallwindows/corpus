"""CLI tests: parser, sweeper loop, and bootstrap against throw-away databases."""
from __future__ import annotations

import asyncio
import os
import uuid

import asyncpg
import pytest

from corpus import cli
from corpus.common.testing import DEFAULT_SERVER, _with_db

SERVER = os.environ.get("CORPUS_TEST_PG", DEFAULT_SERVER)


def test_parser():
    a = cli.build_parser().parse_args(["bootstrap", "--shards", "3"])
    assert a.cmd == "bootstrap" and a.shards == 3
    for c in cli.COMMANDS:
        assert cli.build_parser().parse_args([c]).cmd == c
    assert cli.shard_dsn(2).endswith(":16542/corpus")


async def test_sweeper_loop_calls_each_shard_and_survives_errors():
    calls: list[str] = []
    stop = asyncio.Event()

    class E:
        async def sweep_expired(self, sid, limit=1000):
            calls.append(sid)
            if sid == "b":
                raise RuntimeError("down")
            if len(calls) > 6:
                stop.set()
            return 0

    await asyncio.wait_for(cli.sweeper_loop(E(), lambda: ["a", "b"], stop, interval=0.01), 5)
    assert calls.count("a") >= 3 and calls.count("b") >= 3


@pytest.fixture
async def empty_dbs():
    try:
        probe = await asyncpg.connect(SERVER, timeout=3)
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"no test postgres: {e}")
    prefix = f"cpx_t_boot{uuid.uuid4().hex[:8]}"
    names = [f"{prefix}_identity", f"{prefix}_s0", f"{prefix}_s1"]
    try:
        for n in names:
            await probe.execute(f'CREATE DATABASE "{n}"')
        yield [_with_db(SERVER, n) for n in names]
    finally:
        for n in names:
            await probe.execute(f'DROP DATABASE IF EXISTS "{n}" WITH (FORCE)')
        await probe.close()


async def test_bootstrap_two_shards_round_robin_and_rerun(empty_dbs):
    ident, s0, s1 = empty_dbs
    out = await cli.bootstrap(ident, {"shard-0": s0, "shard-1": s1})
    assert out["routing_initialised"] is True
    c = await asyncpg.connect(ident)
    try:
        rows = await c.fetch("SELECT shard_id, count(*) n FROM bucket_shard_map GROUP BY 1 ORDER BY 1")
        assert [(r["shard_id"], r["n"]) for r in rows] == [("shard-0", 2048), ("shard-1", 2048)]
        assert await c.fetchval("SELECT count(*) FROM projects WHERE project_id=$1", cli.DEMO_PROJECT_ID) == 1
        assert await c.fetchval("SELECT count(*) FROM shards WHERE state='active'") == 2
    finally:
        await c.close()
    for dsn, expect in ((s0, 2048), (s1, 2048)):
        c = await asyncpg.connect(dsn)
        try:
            assert await c.fetchval("SELECT count(*) FROM owned_buckets WHERE state='active'") == expect
        finally:
            await c.close()
    # re-run: no routing reset, still one project
    out2 = await cli.bootstrap(ident, {"shard-0": s0, "shard-1": s1})
    assert out2["routing_initialised"] is False
    c = await asyncpg.connect(ident)
    try:
        assert await c.fetchval("SELECT count(*) FROM projects") == 1
    finally:
        await c.close()


async def test_bootstrap_single_shard_gets_all_buckets(empty_dbs):
    ident, s0, _ = empty_dbs
    await cli.bootstrap(ident, {"shard-0": s0})
    c = await asyncpg.connect(s0)
    try:
        assert await c.fetchval("SELECT count(*) FROM owned_buckets WHERE state='active'") == 4096
    finally:
        await c.close()
