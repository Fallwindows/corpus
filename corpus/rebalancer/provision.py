"""Shard provisioners (behavior.md §8 "Provisioning"; coexistence.md for the local rules)."""
from __future__ import annotations

import asyncio
import json
import logging
import socket
import time
from pathlib import Path

import asyncpg

from corpus.common.config import Settings, settings as default_settings
from corpus.common.migrate import apply_shard

log = logging.getLogger("corpus.rebalancer.provision")

PORT_BASE = 16540
PORT_MIN, PORT_MAX = 16540, 16547        # coexistence.md: shard-0 .. shard-7
LABEL = "com.corpusplat=1"
REPO_ROOT = Path(__file__).resolve().parents[2]
PG_CONF = REPO_ROOT / "deploy" / "postgres" / "postgresql.conf"
IMAGE = "postgres:16"


class ProvisionError(RuntimeError):
    pass


def shard_index(shard_id: str) -> int:
    try:
        prefix, n = shard_id.rsplit("-", 1)
        if prefix != "shard":
            raise ValueError
        return int(n)
    except ValueError as e:
        raise ProvisionError(f"shard id must look like 'shard-N', got {shard_id!r}") from e


def port_is_free(port: int, host: str = "127.0.0.1") -> bool:
    """True if nothing accepts TCP connections on host:port (same intent as `lsof -iTCP -sTCP:LISTEN`)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) != 0


async def _docker(*args: str, check: bool = True) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "docker", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await proc.communicate()
    rc = proc.returncode or 0
    if check and rc != 0:
        raise ProvisionError(f"docker {' '.join(args[:2])} failed ({rc}): {err.decode().strip()}")
    return rc, out.decode(), err.decode()


class LocalDockerProvisioner:
    """Creates `cpx-shard-N` (postgres:16, label com.corpusplat=1, 127.0.0.1:16540+N, the repo's
    postgresql.conf bind-mounted by absolute path, labelled named volume `cpx-shard-N-data`, joined
    to the compose project's network when present), waits until it accepts TCP connections, applies
    the shard schema and registers it in identity `shards(state='active')`.

    Resumable: an existing `cpx-shard-N` carrying our label is reused (started if stopped). The port
    must be inside 16540–16547 and free (unless held by that very container), else ProvisionError.
    """

    def __init__(self, settings: Settings | None = None, *, pg_conf: Path | str = PG_CONF,
                 image: str = IMAGE, health_timeout_s: float = 90.0, register: bool = True):
        self.settings = settings or default_settings()
        self.pg_conf = Path(pg_conf).resolve()
        self.image = image
        self.health_timeout_s = health_timeout_s
        self.register = register

    @staticmethod
    def names(shard_id: str) -> tuple[str, str, int]:
        n = shard_index(shard_id)
        return f"cpx-shard-{n}", f"cpx-shard-{n}-data", PORT_BASE + n

    @staticmethod
    def dsn_for(port: int) -> str:
        return f"postgresql://corpus:corpus@127.0.0.1:{port}/corpus"

    async def _inspect(self, name: str) -> dict | None:
        rc, out, _ = await _docker("inspect", "--type", "container", name, check=False)
        if rc != 0:
            return None
        return json.loads(out)[0]

    async def _compose_network(self) -> str | None:
        _, out, _ = await _docker("network", "ls", "--filter",
                                  "label=com.docker.compose.project=corpusplat",
                                  "--format", "{{.Name}}", check=False)
        nets = [n for n in out.split() if n]
        return sorted(nets)[0] if nets else None

    async def provision(self, shard_id: str) -> str:
        name, volume, port = self.names(shard_id)
        if not PORT_MIN <= port <= PORT_MAX:
            raise ProvisionError(f"{shard_id}: port {port} outside {PORT_MIN}-{PORT_MAX} (coexistence.md)")
        info = await self._inspect(name)
        if info is not None:
            labels = (info.get("Config") or {}).get("Labels") or {}
            if labels.get("com.corpusplat") != "1":
                raise ProvisionError(f"container {name} exists without label {LABEL}; refusing to touch it")
            if not info["State"].get("Running"):
                await _docker("start", name)
            log.info("reusing existing container %s", name)
        else:
            if not port_is_free(port):
                raise ProvisionError(f"port {port} is in use; refusing to provision {shard_id} (coexistence.md)")
            if not self.pg_conf.is_file():
                raise ProvisionError(f"postgres config not found: {self.pg_conf}")
            await _docker("volume", "create", "--label", LABEL, volume)
            args = ["run", "-d", "--name", name, "--label", LABEL,
                    "-p", f"127.0.0.1:{port}:5432",
                    "-e", "POSTGRES_USER=corpus", "-e", "POSTGRES_PASSWORD=corpus", "-e", "POSTGRES_DB=corpus",
                    "-v", f"{self.pg_conf}:/etc/postgresql/postgresql.conf:ro",
                    "-v", f"{volume}:/var/lib/postgresql/data",
                    "--shm-size", "1g",
                    "--log-driver", "json-file", "--log-opt", "max-size=20m", "--log-opt", "max-file=2",
                    "--health-cmd", "pg_isready -U corpus", "--health-interval", "2s",
                    "--health-timeout", "3s", "--health-retries", "30"]
            net = await self._compose_network()
            if net:
                args += ["--network", net, "--network-alias", f"shard{shard_index(shard_id)}"]
            args += [self.image, "postgres", "-c", "config_file=/etc/postgresql/postgresql.conf"]
            await _docker(*args)
            log.info("started %s on 127.0.0.1:%d", name, port)
        dsn = self.dsn_for(port)
        await self._wait_ready(name, dsn)
        await apply_shard(dsn)
        if self.register:
            idc = await asyncpg.connect(self.settings.identity_dsn)
            try:
                known = await idc.fetchval("SELECT 1 FROM shards WHERE shard_id = $1", shard_id)
                if not known:
                    # A reused container (e.g. compose cpx-shard-1..3) must be EMPTY: adopting one
                    # that still owns buckets would break single ownership (I6).
                    sc = await asyncpg.connect(dsn)
                    try:
                        owned = await sc.fetchval("SELECT count(*) FROM owned_buckets")
                    finally:
                        await sc.close()
                    if owned:
                        raise ProvisionError(
                            f"{name} is not registered as {shard_id} but owns {owned} buckets; "
                            "refusing to adopt a non-empty shard")
                await idc.execute(
                    "INSERT INTO shards (shard_id, dsn, state) VALUES ($1,$2,'active') "
                    "ON CONFLICT (shard_id) DO UPDATE SET dsn = EXCLUDED.dsn, state = 'active'",
                    shard_id, dsn)
            finally:
                await idc.close()
        return dsn

    async def _wait_ready(self, name: str, dsn: str) -> None:
        """Healthy per docker AND a real TCP query from the host (pg_isready inside the container
        can report ready while the entrypoint's init-only server is up on the unix socket)."""
        deadline = time.monotonic() + self.health_timeout_s
        last: object = None
        while time.monotonic() < deadline:
            info = await self._inspect(name)
            health = ((info or {}).get("State") or {}).get("Health", {}).get("Status")
            if info is not None and not info["State"].get("Running"):
                raise ProvisionError(f"{name} exited: {info['State'].get('Error') or info['State'].get('Status')}")
            if health in ("healthy", None):
                try:
                    c = await asyncpg.connect(dsn, timeout=3)
                    try:
                        await c.fetchval("SELECT 1")
                        return
                    finally:
                        await c.close()
                except (OSError, asyncpg.PostgresError, asyncio.TimeoutError) as e:
                    last = e
            await asyncio.sleep(0.5)
        raise ProvisionError(f"{name} not ready after {self.health_timeout_s}s: {last}")

    async def remove(self, shard_id: str) -> None:
        """Remove ONLY this shard's container and volume (label-checked). Used by tests/teardown."""
        name, volume, _ = self.names(shard_id)
        info = await self._inspect(name)
        if info is not None:
            if ((info.get("Config") or {}).get("Labels") or {}).get("com.corpusplat") != "1":
                raise ProvisionError(f"{name} lacks our label; not removing")
            await _docker("rm", "-f", "-v", name)
        rc, out, _ = await _docker("volume", "inspect", volume, check=False)
        if rc == 0:
            labels = (json.loads(out)[0].get("Labels") or {})
            if labels.get("com.corpusplat") == "1":
                await _docker("volume", "rm", volume)


class AuroraProvisioner:
    """Stub: what provisioning a shard means on AWS (same contract as LocalDockerProvisioner).

    1. rds.create_db_cluster(
           DBClusterIdentifier=f"corpus-{shard_id}", Engine="aurora-postgresql",
           EngineVersion="16.x", ServerlessV2ScalingConfiguration={"MinCapacity": 0.5,
           "MaxCapacity": 64}, DBClusterParameterGroupName="corpus-shard-pg16",
           VpcSecurityGroupIds=[...], DBSubnetGroupName="corpus-db", StorageEncrypted=True,
           ManageMasterUserPassword=True, EnableIAMDatabaseAuthentication=True,
           Tags=[{"Key": "corpus:role", "Value": "shard"}, {"Key": "corpus:shard", "Value": shard_id}])
    2. waiter rds.get_waiter("db_cluster_available").wait(DBClusterIdentifier=...)
    3. rds.create_db_instance(DBInstanceIdentifier=f"corpus-{shard_id}-w1",
           DBClusterIdentifier=..., DBInstanceClass="db.serverless", Engine="aurora-postgresql",
           PerformanceInsightsEnabled=True)  (+ reader instances / auto-scaling policy for replicas:
           application-autoscaling.register_scalable_target(ServiceNamespace="rds",
           ScalableDimension="rds:cluster:ReadReplicaCount", ...))
    4. waiter "db_instance_available"; read the writer endpoint from describe_db_clusters.
    5. Credentials from Secrets Manager (MasterUserSecret) / IAM auth token; DSN built from the
       endpoint. Apply `corpus.common.migrate.apply_shard(dsn)`.
    6. INSERT INTO identity.shards (shard_id, dsn, state='active') ON CONFLICT DO UPDATE.
    Idempotency: every call first describe_db_clusters(DBClusterIdentifier=...) and resumes.
    """

    def __init__(self, settings: Settings | None = None):
        self.settings = settings or default_settings()

    async def provision(self, shard_id: str) -> str:
        raise NotImplementedError("AuroraProvisioner is a documented stub (see class docstring)")
