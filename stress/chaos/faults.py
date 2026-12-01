"""Fault injectors. Each call: log.begin -> inject -> hold -> heal -> wait for recovery -> log.end.

Containers: only `cpx-*` carrying label com.corpusplat=1 (dockerutil.inspect enforces it on every
call). API pods: `kubectl --context k3d-cpx delete pod -l app=cpx-api --wait=false` (k3d only).
Network faults: Toxiproxy toxics on proxies 16640-16647.
"""
from __future__ import annotations

import json
import subprocess
import threading
import time

from stress.chaos import dockerutil as dk
from stress.chaos.faultlog import FaultLog
from stress.chaos.toxi import Toxi, ToxiError

REDPANDA = "cpx-redpanda"
K8S_CONTEXT = "k3d-cpx"


class Injector:
    def __init__(self, log: FaultLog, toxi: Toxi | None = None, *, kubectl: str = "kubectl",
                 context: str = K8S_CONTEXT, namespace: str = "default", selector: str = "app=cpx-api",
                 health_timeout: float = 180.0, stop_event: threading.Event | None = None):
        if context != K8S_CONTEXT:
            raise ValueError(f"refusing kube context {context!r}; only {K8S_CONTEXT!r}")
        self.log, self.toxi = log, toxi or Toxi()
        self.kubectl, self.context, self.namespace, self.selector = kubectl, context, namespace, selector
        self.health_timeout = health_timeout
        self.stop = stop_event or threading.Event()

    # ---- helpers
    def _hold(self, seconds: float) -> None:
        """Sleep, but wake early if the runner is shutting down (so faults always heal)."""
        self.stop.wait(max(0.0, seconds))

    def _run(self, rec: dict, body) -> dict:
        try:
            body()
            return self.log.end(rec, True)
        except Exception as e:  # noqa: BLE001 - every failure must be recorded, not raised mid-schedule
            return self.log.end(rec, False, f"{type(e).__name__}: {e}")

    # ---- containers
    def kill_container(self, target: str, down_s: float = 0.0) -> dict:
        """docker kill -s KILL (SIGKILL), hold `down_s`, docker start, wait healthy."""
        dk.inspect(target)  # refuse before logging anything for foreign targets
        rec = self.log.begin("kill_container", target, down_s, {"signal": "KILL"})

        def body():
            dk.kill(target, "KILL")
            self._hold(down_s)
            dk.start(target)
            dk.wait_healthy(target, self.health_timeout)
        return self._run(rec, body)

    def pause_container(self, target: str, duration_s: float) -> dict:
        dk.inspect(target)
        rec = self.log.begin("pause_container", target, duration_s)

        def body():
            dk.pause(target)
            try:
                self._hold(duration_s)
            finally:
                dk.unpause(target)
            dk.wait_healthy(target, self.health_timeout)
        return self._run(rec, body)

    def stop_container(self, target: str, duration_s: float, fault: str = "stop_container") -> dict:
        dk.inspect(target)
        rec = self.log.begin(fault, target, duration_s)

        def body():
            dk.stop(target, timeout=30)
            self._hold(duration_s)
            dk.start(target)
            dk.wait_healthy(target, self.health_timeout)
        return self._run(rec, body)

    def redpanda_restart(self, duration_s: float = 10.0, target: str = REDPANDA) -> dict:
        return self.stop_container(target, duration_s, fault="redpanda_restart")

    # ---- k3d API pods
    def _kubectl(self, *args: str) -> str:
        r = subprocess.run([self.kubectl, "--context", self.context, "-n", self.namespace, *args],
                           capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            raise RuntimeError(f"kubectl {' '.join(args[:3])}: {r.stderr.strip()}")
        return r.stdout

    def _ready_pods(self) -> list[str]:
        items = json.loads(self._kubectl("get", "pods", "-l", self.selector, "-o", "json"))["items"]
        out = []
        for it in items:
            if it["metadata"].get("deletionTimestamp"):
                continue
            conds = {c["type"]: c["status"] for c in it["status"].get("conditions", [])}
            if it["status"].get("phase") == "Running" and conds.get("Ready") == "True":
                out.append(it["metadata"]["name"])
        return out

    def api_pods(self, count: int = 0) -> dict:
        """Delete `count` API pods (0 = all) with --wait=false; recovered when as many pods are Ready
        again as before (the pods are replaced by their Deployment)."""
        rec = self.log.begin("api_pods", self.selector, 0.0, {"count": count, "context": self.context})

        def body():
            before = self._ready_pods()
            if not before:
                raise RuntimeError("no ready API pods to delete")
            victims = before[:count] if count else before
            if count and count >= len(before):
                victims = before
            if len(victims) == len(before):
                self._kubectl("delete", "pod", "-l", self.selector, "--wait=false")
            else:
                self._kubectl("delete", "pod", *victims, "--wait=false")
            t0 = time.monotonic()
            while time.monotonic() - t0 < self.health_timeout:
                now = self._ready_pods()
                if len(now) >= len(before) and not set(victims) & set(now):
                    return
                time.sleep(0.5)
            raise TimeoutError("API pods not Ready again")
        return self._run(rec, body)

    # ---- network (toxiproxy)
    def toxic(self, kind: str, target: str, duration_s: float, **attrs) -> dict:
        """kind: latency | timeout | reset_peer | bandwidth | down (disables the proxy)."""
        rec = self.log.begin(f"toxic_{kind}", str(target), duration_s, attrs)

        def body():
            if kind == "down":
                proxy = self.toxi.resolve(target)
                self.toxi.set_enabled(proxy, False)
                try:
                    self._hold(duration_s)
                finally:
                    self.toxi.set_enabled(proxy, True)
                return
            proxy, name = self.toxi.add(target, kind, **attrs)
            try:
                self._hold(duration_s)
            finally:
                self.toxi.remove(proxy, name)
            if self.toxi.ours(proxy):
                raise ToxiError(f"toxics still present on {proxy}")
        return self._run(rec, body)

    # ---- dispatch used by the scheduler
    def run(self, spec: dict) -> dict:
        try:
            return self._run_spec(spec)
        except dk.Refused as e:  # refusal is a recorded outcome in a schedule, never a silent thread death
            rec = self.log.begin(spec["fault"], str(spec.get("target", "")), 0.0, {"refused": True})
            return self.log.end(rec, False, f"Refused: {e}")

    def _run_spec(self, spec: dict) -> dict:
        f = spec["fault"]
        dur = float(spec.get("duration", spec.get("down_s", 0)) or 0)
        if f == "kill_container":
            return self.kill_container(spec["target"], float(spec.get("down_s", spec.get("duration", 0)) or 0))
        if f == "pause_container":
            return self.pause_container(spec["target"], dur)
        if f == "stop_container":
            return self.stop_container(spec["target"], dur)
        if f == "redpanda_restart":
            return self.redpanda_restart(dur or 10.0, spec.get("target", REDPANDA))
        if f == "api_pods":
            return self.api_pods(int(spec.get("count", 0)))
        if f.startswith("toxic_") or f == "toxic":
            kind = spec.get("kind") or f.split("_", 1)[1]
            attrs = {k: v for k, v in spec.items()
                     if k in ("latency_ms", "jitter_ms", "timeout_ms", "rate_kbps", "stream", "toxicity")}
            return self.toxic(kind, spec["target"], dur, **attrs)
        raise ValueError(f"unknown fault {f!r}")
