"""Isolated throw-away clusters for tests. Each call creates fresh databases (identity + N shards)
on the dev Postgres server(s), applies the schema, assigns buckets, and drops them afterwards, so
many agents/tests can run in parallel without clashing.

    async with temp_cluster(n_shards=4) as c:
        c.identity_dsn, c.shard_dsns  # {"shard-0": dsn, ...}
        pools = await Pools(c.identity_dsn).start()

Server: env CORPUS_TEST_PG (default the RAM-backed cpx-testpg at 127.0.0.1:16531 — see decisions.md #19).
Set CORPUS_TEST_PG_SHARDS to a comma list of server DSNs to spread shards over several servers.
"""
from __future__ import annotations

import os
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import AsyncIterator
from urllib.parse import urlsplit, urlunsplit

import asyncpg

from corpus.common.migrate import apply_identity, apply_shard, init_routing

DEFAULT_SERVER = "postgresql://corpus:corpus@127.0.0.1:16531/postgres"  # cpx-testpg (RAM)


def _with_db(server_dsn: str, db: str) -> str:
    p = urlsplit(server_dsn)
    return urlunsplit((p.scheme, p.netloc, "/" + db, p.query, p.fragment))


@dataclass
class TempCluster:
    identity_dsn: str
    shard_dsns: dict[str, str] = field(default_factory=dict)
    prefix: str = ""
    # Unique per run — pass into Settings(...) so parallel runs never share Redis keys / topics /
    # OpenSearch indexes / S3 buckets (behavior.md §11a).
    redis_prefix: str = ""
    events_topic: str = ""
    resource_prefix: str = ""

    def settings(self, **overrides):
        from corpus.common.config import Settings
        kw = dict(identity_dsn=self.identity_dsn, redis_prefix=self.redis_prefix,
                  events_topic=self.events_topic, resource_prefix=self.resource_prefix)
        kw.update(overrides)
        return Settings(**kw)


@asynccontextmanager
async def temp_cluster(n_shards: int = 4, assign: str | None = None,
                       keep: bool = False) -> AsyncIterator[TempCluster]:
    server = os.environ.get("CORPUS_TEST_PG", DEFAULT_SERVER)
    shard_servers = [s for s in os.environ.get("CORPUS_TEST_PG_SHARDS", "").split(",") if s] or [server]
    prefix = f"cpx_t_{uuid.uuid4().hex[:10]}"
    created: list[tuple[str, str]] = []
    try:
        async def mk(srv: str, db: str) -> str:
            c = await asyncpg.connect(srv)
            try:
                await c.execute(f'CREATE DATABASE "{db}"')
            finally:
                await c.close()
            created.append((srv, db))
            return _with_db(srv, db)

        identity = await mk(server, f"{prefix}_identity")
        await apply_identity(identity)
        cluster = TempCluster(identity_dsn=identity, prefix=prefix, redis_prefix=f"{prefix}:",
                              events_topic=f"{prefix}.events", resource_prefix=prefix.replace("_", "-"))
        for i in range(n_shards):
            dsn = await mk(shard_servers[i % len(shard_servers)], f"{prefix}_shard{i}")
            await apply_shard(dsn)
            cluster.shard_dsns[f"shard-{i}"] = dsn
        await init_routing(identity, cluster.shard_dsns,
                           assign=assign or ("single" if n_shards == 1 else "round_robin"))
        yield cluster
    finally:
        if not keep:
            for srv, db in reversed(created):
                c = await asyncpg.connect(srv)
                try:
                    await c.execute(f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
                finally:
                    await c.close()
