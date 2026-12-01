"""python -m corpus.api --port 16800 --workers N"""
from __future__ import annotations

import argparse

import uvicorn


def main() -> None:
    p = argparse.ArgumentParser(prog="corpus.api")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=16800)
    p.add_argument("--workers", type=int, default=1)
    # must exceed the ingress's idle upstream timeout (Traefik 90 s) or it reuses closed sockets -> 502
    p.add_argument("--timeout-keep-alive", type=int, default=120)
    p.add_argument("--log-level", default="info")
    a = p.parse_args()
    if not 16800 <= a.port <= 16819:
        raise SystemExit("API port must be in 16800..16819 (coexistence.md)")
    uvicorn.run("corpus.api.app:create_app", factory=True, host=a.host, port=a.port,
                workers=a.workers, timeout_keep_alive=a.timeout_keep_alive, log_level=a.log_level)


if __name__ == "__main__":
    main()
