"""LocalDockerProvisioner: one real container (cpx-shard-7 on 16547), verified, then removed."""
from __future__ import annotations

import json
import shutil
import socket
import subprocess

import asyncpg
import pytest

from corpus.common.testing import temp_cluster
from corpus.rebalancer import AuroraProvisioner, LocalDockerProvisioner, ProvisionError
from corpus.rebalancer import provision as prov_mod

HAVE_DOCKER = shutil.which("docker") is not None and subprocess.run(
    ["docker", "info"], capture_output=True).returncode == 0


async def test_refuses_ports_outside_range_and_bad_ids():
    p = LocalDockerProvisioner(register=False)
    with pytest.raises(ProvisionError):
        await p.provision("shard-8")             # 16548 is outside 16540..16547
    with pytest.raises(ProvisionError):
        await p.provision("node-1")
    with pytest.raises(NotImplementedError):
        await AuroraProvisioner().provision("shard-1")


async def test_refuses_busy_port(monkeypatch):
    p = LocalDockerProvisioner(register=False)

    async def no_container(name):
        return None

    async def no_docker(*a, **k):
        raise AssertionError("docker must not be called when the port is busy")

    monkeypatch.setattr(p, "_inspect", no_container)
    monkeypatch.setattr(prov_mod, "_docker", no_docker)
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(("127.0.0.1", 16546))
    except OSError:
        pytest.skip("16546 busy")
    s.listen()
    try:
        with pytest.raises(ProvisionError, match="in use"):
            await p.provision("shard-6")
    finally:
        s.close()


@pytest.mark.skipif(not HAVE_DOCKER, reason="docker not available")
async def test_provision_real_container_shard7():
    name = "cpx-shard-7"
    exists = subprocess.run(["docker", "inspect", name], capture_output=True).returncode == 0
    if exists or not prov_mod.port_is_free(16547):
        pytest.skip("cpx-shard-7 / port 16547 already in use — not touching it")
    async with temp_cluster(n_shards=1) as c:
        p = LocalDockerProvisioner(c.settings())   # registers in the TEMP identity, not the real one
        try:
            dsn = await p.provision("shard-7")
            assert dsn.endswith("@127.0.0.1:16547/corpus")
            conn = await asyncpg.connect(dsn)
            try:
                assert await conn.fetchval("SELECT to_regclass('owned_buckets') IS NOT NULL")
                assert await conn.fetchval("SELECT to_regclass('outbox') IS NOT NULL")
                assert await conn.fetchval("SHOW max_wal_size") == "2GB"     # repo postgresql.conf
            finally:
                await conn.close()
            idc = await asyncpg.connect(c.identity_dsn)
            try:
                row = await idc.fetchrow("SELECT dsn, state FROM shards WHERE shard_id='shard-7'")
                assert row["state"] == "active" and row["dsn"] == dsn
            finally:
                await idc.close()
            info = json.loads(subprocess.run(["docker", "inspect", name], capture_output=True,
                                             text=True, check=True).stdout)[0]
            assert info["Config"]["Labels"]["com.corpusplat"] == "1"
            assert info["HostConfig"]["PortBindings"]["5432/tcp"][0] == {"HostIp": "127.0.0.1", "HostPort": "16547"}
            vol = json.loads(subprocess.run(["docker", "volume", "inspect", "cpx-shard-7-data"],
                                            capture_output=True, text=True, check=True).stdout)[0]
            assert vol["Labels"]["com.corpusplat"] == "1"
            # resume: existing container is reused, same DSN, schema re-applied idempotently
            assert await p.provision("shard-7") == dsn
        finally:
            await p.remove("shard-7")
        assert subprocess.run(["docker", "inspect", name], capture_output=True).returncode != 0
        assert subprocess.run(["docker", "volume", "inspect", "cpx-shard-7-data"],
                              capture_output=True).returncode != 0
