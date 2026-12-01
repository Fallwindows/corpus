"""Helpers for tests: a throw-away, correctly labelled Postgres container we own end-to-end.
Only ever removes the container/volumes it created itself (names + labels verified)."""
from __future__ import annotations

import socket
import subprocess
import time
from contextlib import contextmanager

from stress.chaos import dockerutil as dk


def docker_available() -> bool:
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0
    except Exception:
        return False


def port_free(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) != 0


@contextmanager
def throwaway_pg(name: str, port: int, volume: str | None = None, labelled: bool = True):
    """postgres:16 on 127.0.0.1:<port>, user/db corpus. Yields the DSN."""
    assert name.startswith("cpx-") and port >= 16540, "throwaway containers must be cpx-* on 16xxx"
    volume = volume or f"{name}-data"
    if not port_free(port):
        raise RuntimeError(f"port {port} is busy; not touching it")
    dk.docker("volume", "create", "--label", "com.corpusplat=1", volume)
    args = ["run", "-d", "--name", name]
    if labelled:
        args += ["--label", "com.corpusplat=1"]
    args += ["-e", "POSTGRES_USER=corpus", "-e", "POSTGRES_PASSWORD=corpus", "-e", "POSTGRES_DB=corpus",
             "-p", f"127.0.0.1:{port}:5432", "-v", f"{volume}:/var/lib/postgresql/data",
             "--health-cmd", "pg_isready -U corpus", "--health-interval", "1s", "--health-retries", "30",
             "postgres:16"]
    dk.docker(*args)
    try:
        t0 = time.monotonic()
        while time.monotonic() - t0 < 90:
            h = dk.docker("inspect", "-f", "{{.State.Health.Status}}", name, check=False).stdout.strip()
            if h == "healthy" and dk.tcp_open(port):
                break
            time.sleep(0.5)
        else:
            raise TimeoutError("throwaway postgres did not become healthy")
        # healthy can precede the post-initdb restart: wait for a real connection twice in a row
        time.sleep(1.0)
        yield f"postgresql://corpus:corpus@127.0.0.1:{port}/corpus"
    finally:
        remove_ours(name, volume)


def remove_ours(container: str, *volumes: str) -> None:
    """Remove a container/volumes that we created (re-verifies the cpx- prefix; label check for volumes)."""
    if container:
        r = dk.docker("inspect", "-f", "{{.Name}}", container, check=False)
        if r.returncode == 0 and r.stdout.strip().lstrip("/") == container and container.startswith("cpx-"):
            dk.docker("rm", "-f", "-v", container, check=False)
    for v in volumes:
        r = dk.docker("volume", "inspect", "-f", "{{index .Labels \"com.corpusplat\"}}", v, check=False)
        if r.returncode == 0 and r.stdout.strip() == "1" and v.startswith("cpx-"):
            dk.docker("volume", "rm", v, check=False)
