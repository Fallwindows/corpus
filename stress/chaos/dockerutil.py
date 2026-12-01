"""Thin docker CLI wrapper with the safety rule: act ONLY on containers whose name starts with
`cpx-` AND that carry label `com.corpusplat=1` (coexistence.md). Checked on every call by inspecting
the container; anything else raises `Refused`. Never kills by pattern."""
from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass

LABEL = "com.corpusplat"
LABEL_VALUE = "1"
PREFIX = "cpx-"


class Refused(Exception):
    """Target is not one of ours (name prefix / label check failed)."""


class DockerError(Exception):
    pass


def docker(*args: str, check: bool = True, timeout: float = 600) -> subprocess.CompletedProcess:
    r = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise DockerError(f"docker {' '.join(args[:3])}... failed ({r.returncode}): {r.stderr.strip()}")
    return r


@dataclass
class Container:
    name: str
    id: str
    running: bool
    status: str
    labels: dict
    mounts: list
    health: str | None
    ports: list = None  # published host ports on 127.0.0.1 (ints)


def inspect(name: str) -> Container:
    """Inspect and VERIFY ownership. Raises Refused if not ours (or not found)."""
    if not name.startswith(PREFIX):
        raise Refused(f"refusing to act on {name!r}: name does not start with {PREFIX!r}")
    r = docker("inspect", "--type", "container", name, check=False)
    if r.returncode != 0:
        raise Refused(f"refusing: container {name!r} not found")
    d = json.loads(r.stdout)[0]
    labels = d["Config"].get("Labels") or {}
    if labels.get(LABEL) != LABEL_VALUE:
        raise Refused(f"refusing to act on {name!r}: missing label {LABEL}={LABEL_VALUE}")
    if d["Name"].lstrip("/") != name:
        raise Refused(f"refusing: {name!r} resolved to {d['Name']!r} (use the exact container name)")
    st = d["State"]
    ports = sorted({int(b["HostPort"]) for bl in (d["NetworkSettings"].get("Ports") or {}).values()
                    for b in (bl or []) if b.get("HostPort")})
    return Container(name=name, id=d["Id"], running=bool(st.get("Running")), status=st.get("Status", ""),
                     labels=labels, mounts=d.get("Mounts", []), health=(st.get("Health") or {}).get("Status"),
                     ports=ports)


def volume_ours(name: str) -> dict:
    r = docker("volume", "inspect", name, check=False)
    if r.returncode != 0:
        raise Refused(f"volume {name!r} not found")
    d = json.loads(r.stdout)[0]
    if (d.get("Labels") or {}).get(LABEL) != LABEL_VALUE:
        raise Refused(f"refusing to touch volume {name!r}: missing label {LABEL}={LABEL_VALUE}")
    return d


def data_volume(c: Container, dest: str = "/var/lib/postgresql/data") -> str:
    for m in c.mounts:
        if m.get("Destination") == dest and m.get("Type") == "volume":
            return m["Name"]
    raise Refused(f"{c.name}: no named volume mounted at {dest}")


def kill(name: str, signal: str = "KILL") -> None:
    inspect(name)
    docker("kill", "-s", signal, name)


def start(name: str) -> None:
    inspect(name)
    docker("start", name)


def stop(name: str, timeout: int = 60) -> None:
    inspect(name)
    docker("stop", "-t", str(timeout), name, timeout=timeout + 60)


def pause(name: str) -> None:
    inspect(name)
    docker("pause", name)


def unpause(name: str) -> None:
    inspect(name)
    docker("unpause", name)


def tcp_open(port: int, host: str = "127.0.0.1", timeout: float = 1.0) -> bool:
    import socket
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def app_ready(c: Container) -> bool:
    """Real readiness (Docker Desktop's port proxy accepts TCP before the process listens):
    postgres -> pg_isready inside the container; redpanda -> admin /v1/status/ready;
    redis -> PING; anything else -> TCP on the first published port."""
    img = docker("inspect", "-f", "{{.Config.Image}}", c.name, check=False).stdout.strip()
    if "postgres" in img:
        return docker("exec", c.name, "pg_isready", "-h", "127.0.0.1", "-U", "corpus", check=False).returncode == 0
    if "redpanda" in img:
        import urllib.request
        for port in c.ports or []:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/v1/status/ready", timeout=2) as r:
                    return b"ready" in r.read()
            except Exception:
                continue
        r = docker("exec", c.name, "rpk", "cluster", "health", check=False)
        return r.returncode == 0 and "Healthy:                     true" in r.stdout
    if img.startswith("redis"):
        return "PONG" in docker("exec", c.name, "redis-cli", "ping", check=False).stdout
    return not c.ports or tcp_open(c.ports[0])


def wait_healthy(name: str, timeout: float = 120.0, poll: float = 0.25) -> float:
    """Block until the container is running, healthy (if it has a healthcheck) and the application
    inside answers (app_ready). Returns seconds waited."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        c = inspect(name)
        if c.running and c.health in (None, "healthy") and app_ready(c):
            return time.monotonic() - t0
        time.sleep(poll)
    raise TimeoutError(f"{name} not healthy after {timeout}s")
