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
    cfg = ProjectConfig(**{f: row[f] for f in ProjectConfig.model_fields})
    _CACHE[k] = (time.monotonic(), cfg)
    return cfg


async def create_project(identity: asyncpg.Pool, cfg: ProjectConfig) -> None:
    await identity.execute(
        "INSERT INTO projects (project_id,name,schema_id,schema_version,double_label_rate,"
        "spot_check_rate,trial_size,comparer,comparer_params,lease_seconds) "
        "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) ON CONFLICT (project_id) DO NOTHING",
        cfg.project_id, cfg.name, cfg.schema_id, cfg.schema_version, cfg.double_label_rate,
        cfg.spot_check_rate, cfg.trial_size, cfg.comparer, cfg.comparer_params, cfg.lease_seconds)
