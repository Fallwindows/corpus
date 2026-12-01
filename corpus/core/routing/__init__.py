"""Shard routing (behavior.md §0, §1). See router.py."""
from corpus.core.routing.router import ShardRouter, map_db_error

__all__ = ["ShardRouter", "map_db_error"]
