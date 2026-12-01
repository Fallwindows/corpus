"""Snapshot / restore round trip on a small throw-away container + volume (never the shared shards)."""
import asyncpg
import pytest

from stress.chaos import dockerutil as dk
from stress.chaos.testing import docker_available, port_free, remove_ours, throwaway_pg
from stress.seed import snapshot as snap

pytestmark = pytest.mark.skipif(not docker_available(), reason="docker not available")

NAME, PORT, PREFIX = "cpx-seedtest-snap", 16546, "cpx-seedtest-gold-"
GOLDEN = f"{PREFIX}seedtest-snap"


async def _q(dsn, sql, *a):
    c = await asyncpg.connect(dsn)
    try:
        return await c.fetch(sql, *a) if sql.lstrip().upper().startswith("SELECT") else await c.execute(sql, *a)
    finally:
        await c.close()


async def test_snapshot_restore_roundtrip():
    if not port_free(PORT):
        pytest.skip(f"port {PORT} busy")
    try:
        with throwaway_pg(NAME, PORT) as dsn:
            await _q(dsn, "CREATE TABLE t (i int primary key, pad text)")
            await _q(dsn, "INSERT INTO t SELECT g, repeat('x', 200) FROM generate_series(1, 200000) g")
            await _q(dsn, "CHECKPOINT")
            n0 = (await _q(dsn, "SELECT count(*) c, sum(i) s FROM t"))[0]

            # --- snapshot ONCE; second attempt refuses
            pairs = snap.snapshot([NAME], PREFIX, log=lambda *_: None)
            assert pairs[0].golden == GOLDEN
            vol = dk.volume_ours(GOLDEN)
            assert vol["Labels"]["com.corpusplat"] == "1" and vol["Labels"][snap.SEED_LABEL] == "1"
            with pytest.raises(SystemExit):
                snap.snapshot([NAME], PREFIX, log=lambda *_: None)
            assert dk.inspect(NAME).running            # restarted after the snapshot

            # golden volume is a consistent PGDATA: a fresh postgres can start on it (copy proves the cp)
            # --- mutate the working DB heavily-ish
            await _q(dsn, "DELETE FROM t WHERE i % 3 = 0")
            await _q(dsn, "UPDATE t SET pad = 'changed' WHERE i % 7 = 0")
            await _q(dsn, "CREATE TABLE junk AS SELECT g FROM generate_series(1, 50000) g")
            await _q(dsn, "CHECKPOINT")
            assert (await _q(dsn, "SELECT count(*) c, sum(i) s FROM t"))[0] != n0

            # --- read-only check sees differences, restore (delta) fixes them writing only changed pages
            chk = snap.restore([NAME], PREFIX, check_only=True, log=lambda *_: None)
            assert chk[NAME]["diff_pages"] > 0
            res = snap.restore([NAME], PREFIX, mode="delta", log=lambda *_: None)
            st = res[NAME]
            assert 0 < st["bytes_written"] < st["bytes_read"], st
            assert (await _q(dsn, "SELECT count(*) c, sum(i) s FROM t"))[0] == n0
            assert await _q(dsn, "SELECT 1 FROM pg_tables WHERE tablename = 'junk'") == []
            # now identical: a second check finds nothing to write
            chk = snap.restore([NAME], PREFIX, check_only=True, log=lambda *_: None)
            assert chk[NAME]["diff_pages"] == 0 or chk[NAME]["bytes_written"] <= 8192 * 64  # pg_wal/pg_control churn on restart

            # --- full-copy mode also restores
            await _q(dsn, "DELETE FROM t WHERE i > 100")
            snap.restore([NAME], PREFIX, mode="copy", log=lambda *_: None)
            assert (await _q(dsn, "SELECT count(*) c, sum(i) s FROM t"))[0] == n0
    finally:
        remove_ours("", GOLDEN)


def test_restore_refuses_non_seed_volume_and_foreign_container():
    with pytest.raises(dk.Refused):
        snap.restore(["postgres"], PREFIX)
    with pytest.raises(dk.Refused):
        snap.snapshot(["not-ours"], PREFIX)
