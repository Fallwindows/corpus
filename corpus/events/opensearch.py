"""Minimal async OpenSearch REST client (httpx). Only what the read model needs, with optimistic
concurrency (if_seq_no / if_primary_term) so concurrent writers never lose an update."""
from __future__ import annotations

from typing import Any

import httpx


class Conflict(Exception):
    """Version conflict (HTTP 409)."""


class OpenSearchHttp:
    def __init__(self, url: str, timeout: float = 10.0):
        self._c = httpx.AsyncClient(base_url=url.rstrip("/"), timeout=timeout)

    async def close(self) -> None:
        await self._c.aclose()

    async def ensure_index(self, index: str, mappings: dict[str, Any] | None = None) -> None:
        body: dict[str, Any] = {"settings": {"number_of_shards": 1, "number_of_replicas": 0}}
        if mappings:
            body["mappings"] = mappings
        r = await self._c.put(f"/{index}", json=body)
        if r.status_code == 400 and "resource_already_exists" in r.text:
            return
        r.raise_for_status()

    async def delete_index(self, index: str) -> None:
        r = await self._c.delete(f"/{index}")
        if r.status_code not in (200, 404):
            r.raise_for_status()

    async def get(self, index: str, doc_id: str) -> tuple[dict[str, Any], int, int] | None:
        r = await self._c.get(f"/{index}/_doc/{doc_id}")
        if r.status_code == 404:
            return None
        r.raise_for_status()
        d = r.json()
        return d["_source"], d["_seq_no"], d["_primary_term"]

    async def index(self, index: str, doc_id: str, body: dict[str, Any],
                    if_seq_no: int | None = None, if_primary_term: int | None = None) -> None:
        params: dict[str, Any] = {}
        if if_seq_no is None:
            params["op_type"] = "create"
        else:
            params.update(if_seq_no=if_seq_no, if_primary_term=if_primary_term)
        r = await self._c.put(f"/{index}/_doc/{doc_id}", params=params, json=body)
        if r.status_code == 409:
            raise Conflict(r.text)
        r.raise_for_status()

    async def refresh(self, index: str) -> None:
        (await self._c.post(f"/{index}/_refresh")).raise_for_status()

    async def search(self, index: str, query: dict[str, Any] | None = None, size: int = 100) -> list[dict[str, Any]]:
        r = await self._c.post(f"/{index}/_search", json={"query": query or {"match_all": {}}, "size": size})
        r.raise_for_status()
        return [h["_source"] for h in r.json()["hits"]["hits"]]

    async def count(self, index: str) -> int:
        r = await self._c.get(f"/{index}/_count")
        r.raise_for_status()
        return r.json()["count"]

    async def reachable(self) -> bool:
        try:
            return (await self._c.get("/")).status_code == 200
        except Exception:
            return False
