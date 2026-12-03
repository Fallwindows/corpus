"""Project config (identity.projects), cached in-process for 30 s."""
from __future__ import annotations

import time
from uuid import UUID

import asyncpg

from corpus.common.errors import NotFound
from corpus.contracts.interfaces import ProjectConfig

_CACHE: dict[tuple[int, UUID], tuple[float, ProjectConfig]] = {}
TTL_S = 30.0


async def get_project(identity: asyncpg.Pool, project_id: UUID) -> ProjectConfig:
    k = (id(identity), project_id)
    hit = _CACHE.get(k)
    if hit and time.monotonic() - hit[0] < TTL_S:
        return hit[1]
    row = await identity.fetchrow("SELECT * FROM projects WHERE project_id=$1", project_id)
    if row is None:
        raise NotFound(f"project {project_id}")
    cfg = project_from_row(row)
    _CACHE[k] = (time.monotonic(), cfg)
    return cfg


def project_from_row(row: asyncpg.Record) -> ProjectConfig:
    return ProjectConfig(**{f: row[f] for f in ProjectConfig.model_fields})


def invalidate_project(project_id: UUID) -> None:
    """Drop this process's cached config of a project (after an admin edit). Other processes
    pick the edit up when their 30 s entry expires (decisions.md #51)."""
    for k in [k for k in _CACHE if k[1] == project_id]:
        _CACHE.pop(k, None)


_INSERT_COLS = ("project_id", "name", "schema_id", "schema_version", "double_label_rate",
                "spot_check_rate", "trial_size", "comparer", "comparer_params", "lease_seconds",
                "classes", "instructions_md", "multi_label", "status", "config_version",
                "class_examples", "vendor")


async def create_project(identity: asyncpg.Pool, cfg: ProjectConfig) -> None:
    """Insert a project (idempotent on project_id: an existing row is left unchanged).
    Raises InvalidPayload when the config breaks a rule in `schemas.check_project_config`."""
    from corpus.core.tasks.schemas import check_project_config   # lazy: core.tasks imports us
    check_project_config(cfg)
    data = cfg.model_dump(mode="json")
    vals = [getattr(cfg, c) if c == "project_id" else data[c] for c in _INSERT_COLS]
    await identity.execute(
        f"INSERT INTO projects ({', '.join(_INSERT_COLS)}) "
        f"VALUES ({', '.join(f'${i + 1}' for i in range(len(_INSERT_COLS)))}) "
        "ON CONFLICT (project_id) DO NOTHING", *vals)
