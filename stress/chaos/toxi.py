"""Toxiproxy client. API 127.0.0.1:16474; proxies shard-0..7 listen on 16640..16647.

Safety: we only touch proxies whose listen port is in 16640..16647, and only toxics WE created
(names start with `cpx-chaos-`). Everything is removed again by `clear_ours`."""
from __future__ import annotations

import re
import uuid

import httpx

API = "http://127.0.0.1:16474"
PORT_RANGE = range(16640, 16648)
PREFIX = "cpx-chaos-"

# fault name -> (toxic type, attribute builder)
KINDS = {
    "latency": ("latency", lambda a: {"latency": int(a.get("latency_ms", 500)), "jitter": int(a.get("jitter_ms", 0))}),
    "timeout": ("timeout", lambda a: {"timeout": int(a.get("timeout_ms", 0))}),       # 0 = hold forever
    "reset_peer": ("reset_peer", lambda a: {"timeout": int(a.get("timeout_ms", 0))}),
    "bandwidth": ("bandwidth", lambda a: {"rate": int(a.get("rate_kbps", 50))}),       # KB/s
}


class ToxiError(Exception):
    pass


class Toxi:
    def __init__(self, api: str = API, client: httpx.Client | None = None):
        self.api = api.rstrip("/")
        self.http = client or httpx.Client(timeout=5.0)

    def available(self) -> bool:
        try:
            return self.http.get(f"{self.api}/version").status_code == 200
        except httpx.HTTPError:
            return False

    def proxies(self) -> dict:
        r = self.http.get(f"{self.api}/proxies")
        r.raise_for_status()
        return r.json()

    def resolve(self, target: str | int) -> str:
        """Accept 'shard-3', '3', 16643 or the proxy name; verify it is one of ours."""
        t = str(target)
        ps = self.proxies()
        if re.fullmatch(r"\d{1,2}", t):
            t = f"shard-{t}"
        if t.isdigit() and int(t) in PORT_RANGE:
            for n, p in ps.items():
                if p["listen"].rsplit(":", 1)[-1] == t:
                    return n
        if t not in ps:
            raise ToxiError(f"unknown proxy {target!r}; have {sorted(ps)}")
        port = int(ps[t]["listen"].rsplit(":", 1)[-1])
        if port not in PORT_RANGE:
            raise ToxiError(f"refusing proxy {t!r}: listen port {port} outside 16640-16647")
        return t

    def add(self, target: str | int, kind: str, stream: str = "downstream", toxicity: float = 1.0, **attrs) -> tuple[str, str]:
        """Install a toxic; returns (proxy, toxic_name)."""
        if kind not in KINDS:
            raise ToxiError(f"unknown toxic kind {kind!r}; one of {sorted(KINDS)}")
        proxy = self.resolve(target)
        ttype, build = KINDS[kind]
        name = f"{PREFIX}{kind}-{uuid.uuid4().hex[:6]}"
        r = self.http.post(f"{self.api}/proxies/{proxy}/toxics", json={
            "name": name, "type": ttype, "stream": stream, "toxicity": toxicity, "attributes": build(attrs)})
        if r.status_code >= 300:
            raise ToxiError(f"add toxic failed: {r.status_code} {r.text}")
        return proxy, name

    def remove(self, proxy: str, name: str) -> None:
        if not name.startswith(PREFIX):
            raise ToxiError(f"refusing to remove toxic {name!r}: not created by chaos")
        r = self.http.delete(f"{self.api}/proxies/{proxy}/toxics/{name}")
        if r.status_code not in (204, 404):
            raise ToxiError(f"remove toxic failed: {r.status_code} {r.text}")

    def set_enabled(self, proxy: str, enabled: bool) -> None:
        proxy = self.resolve(proxy)
        r = self.http.post(f"{self.api}/proxies/{proxy}", json={"enabled": enabled})
        if r.status_code >= 300:
            raise ToxiError(f"set enabled failed: {r.status_code} {r.text}")

    def ours(self, proxy: str) -> list[str]:
        r = self.http.get(f"{self.api}/proxies/{proxy}/toxics")
        r.raise_for_status()
        return [t["name"] for t in r.json() if t["name"].startswith(PREFIX)]

    def clear_ours(self) -> int:
        n = 0
        for name, p in self.proxies().items():
            if int(p["listen"].rsplit(":", 1)[-1]) not in PORT_RANGE:
                continue
            for t in self.ours(name):
                self.remove(name, t)
                n += 1
        return n
