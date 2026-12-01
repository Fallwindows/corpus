"""Chaos actions against a throw-away container we create ourselves (never the shared shards)."""
import asyncio
import json
import os
import stat
import sys
import subprocess
import threading
import time

import asyncpg
import httpx
import pytest

from stress.chaos import dockerutil as dk
from stress.chaos import faultlog, schedule
from stress.chaos.faults import Injector
from stress.chaos.testing import docker_available, port_free, throwaway_pg
from stress.chaos.toxi import API, Toxi

pytestmark = pytest.mark.skipif(not docker_available(), reason="docker not available")

NAME, PORT = "cpx-chaos-test", 16547


@pytest.fixture(scope="module")
def pg():
    if not port_free(PORT):
        pytest.skip(f"port {PORT} busy")
    with throwaway_pg(NAME, PORT) as dsn:
        yield dsn


@pytest.fixture
def inj(tmp_path):
    return Injector(faultlog.FaultLog(tmp_path / "faults.jsonl"), health_timeout=90)


async def _select1(dsn, timeout=5):
    c = await asyncpg.connect(dsn, timeout=timeout)
    try:
        return await c.fetchval("SELECT 1")
    finally:
        await c.close()


def test_kill_container_recovers_and_logs(pg, inj, tmp_path):
    rec = inj.kill_container(NAME, down_s=1.0)
    assert rec["ok"] and rec["recovery_s"] >= 1.0
    assert asyncio.run(_select1(pg)) == 1
    lines = [json.loads(l) for l in (tmp_path / "faults.jsonl").read_text().splitlines()]
    assert len(lines) == 2 and lines[0]["recovered_at"] is None and lines[1]["recovered_at"]
    assert lines[1]["fault"] == "kill_container" and lines[1]["target"] == NAME
    assert lines[0]["fault_id"] == lines[1]["fault_id"]
    s = faultlog.summarize(tmp_path / "faults.jsonl")
    assert s["injected"] == 1 and s["recovered"] == 1


def test_kill_is_sigkill_and_postgres_crash_recovers(pg, inj):
    async def go():
        c = await asyncpg.connect(pg)
        await c.execute("CREATE TABLE IF NOT EXISTS chaos_t (i int)")
        await c.execute("INSERT INTO chaos_t VALUES (42)")  # committed (sync commit on)
        await c.close()
    asyncio.run(go())
    before = dk.docker("inspect", "-f", "{{.RestartCount}} {{.State.StartedAt}}", NAME).stdout
    assert inj.kill_container(NAME)["ok"]
    after = dk.docker("inspect", "-f", "{{.RestartCount}} {{.State.StartedAt}}", NAME).stdout
    assert before != after

    async def check():
        c = await asyncpg.connect(pg)
        try:
            return await c.fetchval("SELECT count(*) FROM chaos_t WHERE i = 42")
        finally:
            await c.close()
    assert asyncio.run(check()) >= 1  # acknowledged write survived kill -9


def test_pause_and_stop(pg, inj):
    r = inj.pause_container(NAME, 1.5)
    assert r["ok"] and r["recovery_s"] >= 1.5
    assert dk.docker("inspect", "-f", "{{.State.Paused}}", NAME).stdout.strip() == "false"
    r = inj.stop_container(NAME, 1.0)
    assert r["ok"]
    assert asyncio.run(_select1(pg)) == 1


def test_redpanda_restart_refuses_missing_target(inj):
    # `cpx-redpanda` may not exist on this machine; either way nothing foreign is touched.
    r = inj.run({"fault": "redpanda_restart", "duration": 1, "target": "cpx-no-such-container-xyz"})
    assert r["ok"] is False and "Refused" in r["error"]


def test_refuses_unlabelled_cpx_container_and_foreign_names(pg, inj):
    victim = "cpx-chaos-nolabel"
    try:
        dk.docker("run", "-d", "--name", victim, "postgres:16", "sleep", "300")  # NO com.corpusplat label
        with pytest.raises(dk.Refused):
            inj.kill_container(victim)
        with pytest.raises(dk.Refused):
            dk.pause(victim)
        with pytest.raises(dk.Refused):
            dk.stop(victim)
        # still running
        assert dk.docker("inspect", "-f", "{{.State.Running}}", victim).stdout.strip() == "true"
        # run() records the refusal instead of raising / killing
        r = inj.run({"fault": "kill_container", "target": victim})
        assert r["ok"] is False and "Refused" in r["error"]
        assert dk.docker("inspect", "-f", "{{.State.Running}}", victim).stdout.strip() == "true"
    finally:
        dk.docker("rm", "-f", victim, check=False)
    # names without the cpx- prefix are refused before docker is even asked
    for bad in ("postgres", "redis", "other-container", "cpx"):
        with pytest.raises(dk.Refused):
            dk.inspect(bad)
    # label present but wrong prefix cannot be forced through
    with pytest.raises(dk.Refused):
        dk.kill("not-cpx-thing")


def test_cli_refusal_exit_code(tmp_path):
    r = subprocess.run([sys.executable, "-m", "stress.chaos", "--log", str(tmp_path / "f.jsonl"), "kill", "postgres"],
                       capture_output=True, text=True, env={**os.environ, "PYTHONPATH": os.getcwd()})
    assert r.returncode == 3 and "REFUSED" in r.stderr
    assert not (tmp_path / "f.jsonl").exists()


# ---- toxiproxy (real server if the infra stack provides one; proxy shard-7 -> 16547 is ours here)

toxi_up = Toxi().available()


@pytest.mark.skipif(not toxi_up, reason="toxiproxy not running on 16474")
def test_toxiproxy_latency_reset_bandwidth_and_cleanup(pg, inj):
    toxi = inj.toxi
    if "shard-7" not in toxi.proxies():
        pytest.skip("proxy shard-7 not configured")
    via = "postgresql://corpus:corpus@127.0.0.1:16647/corpus"

    async def timed():
        t0 = time.monotonic()
        try:
            await _select1(via, timeout=8)
            return time.monotonic() - t0
        except Exception as e:  # noqa: BLE001
            return type(e).__name__

    base = asyncio.run(timed())
    assert isinstance(base, float) and base < 1.5

    out = {}

    def during(kind, **attrs):
        proxy, name = toxi.add("shard-7", kind, **attrs)
        try:
            out[kind] = asyncio.run(timed())
        finally:
            toxi.remove(proxy, name)

    during("latency", latency_ms=400)
    assert isinstance(out["latency"], float) and out["latency"] > 1.0   # >= 3 round trips x 400 ms
    during("reset_peer", timeout_ms=0)
    assert isinstance(out["reset_peer"], str)                           # connection reset -> error
    during("bandwidth", rate_kbps=1)
    assert isinstance(out["bandwidth"], float) or isinstance(out["bandwidth"], str)
    assert toxi.ours("shard-7") == []
    assert isinstance(asyncio.run(timed()), float)

    # full fault lifecycle incl. logging + timed removal
    r = inj.toxic("latency", "shard-7", 1.0, latency_ms=300)
    assert r["ok"] and r["recovery_s"] >= 1.0 and toxi.ours("shard-7") == []
    r = inj.toxic("down", "shard-7", 1.0)
    assert r["ok"]
    assert isinstance(asyncio.run(timed()), float)
    assert toxi.clear_ours() == 0


@pytest.mark.skipif(not toxi_up, reason="toxiproxy not running on 16474")
def test_toxiproxy_refuses_unknown_and_foreign_proxies():
    t = Toxi()
    from stress.chaos.toxi import ToxiError
    with pytest.raises(ToxiError):
        t.resolve("no-such-proxy")
    with pytest.raises(ToxiError):
        t.remove("shard-7", "someone-elses-toxic")


def test_toxi_client_requests_mocked():
    calls = []

    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path, json.loads(req.content) if req.content else None))
        if req.url.path == "/proxies":
            return httpx.Response(200, json={"shard-2": {"name": "shard-2", "listen": "[::]:16642"},
                                             "evil": {"name": "evil", "listen": "[::]:9999"}})
        return httpx.Response(200, json={})
    t = Toxi(client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert t.resolve(16642) == "shard-2" and t.resolve("2") == "shard-2"
    from stress.chaos.toxi import ToxiError
    with pytest.raises(ToxiError):
        t.resolve("evil")
    proxy, name = t.add("shard-2", "latency", latency_ms=700, jitter_ms=5)
    m, path, body = calls[-1]
    assert (m, path) == ("POST", "/proxies/shard-2/toxics")
    assert body["type"] == "latency" and body["attributes"] == {"latency": 700, "jitter": 5}
    t.add("shard-2", "bandwidth", rate_kbps=10)
    assert calls[-1][2]["attributes"] == {"rate": 10}
    t.add("shard-2", "timeout", timeout_ms=100)
    assert calls[-1][2]["type"] == "timeout"
    t.add("shard-2", "reset_peer")
    assert calls[-1][2]["type"] == "reset_peer"


# ---- api pods via a stub kubectl

STUB = """#!/bin/sh
# stub kubectl: state in $STUBDIR/{pods,log}; `get` lists pods, `delete` removes them and a
# background "deployment" re-creates replacements 2 s later.
D="$STUBDIR"
echo "$@" >> "$D/log"
case "$*" in
  *"get pods"*)
    python3 - "$D" <<'PY'
import json, sys
pods = [l.strip() for l in open(sys.argv[1] + "/pods") if l.strip()]
print(json.dumps({"items": [{"metadata": {"name": p}, "status": {"phase": "Running",
      "conditions": [{"type": "Ready", "status": "True"}]}} for p in pods]}))
PY
    ;;
  *"delete pod"*)
    cp "$D/pods" "$D/old"
    : > "$D/pods"
    ( sleep 2; printf 'api-new-1\\napi-new-2\\n' > "$D/pods" ) >/dev/null 2>&1 &
    ;;
esac
"""


def test_api_pods_with_stub_kubectl(tmp_path, monkeypatch):
    d = tmp_path / "k"
    d.mkdir()
    (d / "pods").write_text("api-a\napi-b\n")
    k = tmp_path / "kubectl"
    k.write_text(STUB)
    k.chmod(k.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("STUBDIR", str(d))
    inj = Injector(faultlog.FaultLog(tmp_path / "f.jsonl"), kubectl=str(k), health_timeout=20)
    r = inj.api_pods(0)
    assert r["ok"] and r["recovery_s"] >= 2.0
    log = (d / "log").read_text()
    assert "--context k3d-cpx" in log and "delete pod -l app=cpx-api --wait=false" in log
    with pytest.raises(ValueError):
        Injector(faultlog.FaultLog(tmp_path / "g.jsonl"), context="docker-desktop")


# ---- schedule runner

def test_schedule_runs_plan_and_logs(pg, tmp_path):
    plan = {"name": "t", "faults": [
        {"at": 0.5, "fault": "kill_container", "target": NAME, "down_s": 0},
        {"at": 12, "fault": "pause_container", "target": NAME, "duration": 1},
        {"at": 14, "fault": "kill_container", "target": "cpx-definitely-not-ours"},
    ]}
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan))
    res = schedule.run_plan_file(str(path), str(tmp_path / "faults.jsonl"), health_timeout=90)
    assert len(res) == 3
    summ = faultlog.summarize(tmp_path / "faults.jsonl")
    assert summ["injected"] == 3 and summ["recovered"] == 2 and summ["failed_to_recover"] == 1
    assert "failures injected" in summ["sentence"]
    rows = faultlog.read(tmp_path / "faults.jsonl")
    assert [r["fault"] for r in rows] == ["kill_container", "pause_container", "kill_container"]
    assert asyncio.run(_select1(pg)) == 1


def test_plan_validation_and_yaml(tmp_path):
    y = tmp_path / "p.yaml"
    y.write_text("faults:\n  - {at: 5, fault: toxic_latency, target: shard-1, duration: 3, latency_ms: 200}\n"
                 "  - {at: 1, fault: redpanda_restart, duration: 5}\n")
    plan = schedule.load_plan(y)
    assert [f["at"] for f in plan["faults"]] == [1, 5]
    for bad in ({"faults": []}, {"faults": [{"at": 1, "fault": "nuke"}]},
                {"faults": [{"at": 1, "fault": "kill_container"}]},
                {"faults": [{"fault": "api_pods"}]}):
        with pytest.raises(ValueError):
            schedule.validate(bad)
