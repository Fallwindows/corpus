"""Row copying between shards for one bucket (behavior.md §8 steps 2-4, 6).

Every copy pass reads the source inside ONE REPEATABLE READ read-only transaction (one snapshot,
so there are no FK gaps between tables) and writes the target inside ONE maintenance transaction
(append-only and transition triggers bypassed) with `INSERT ... ON CONFLICT (<key>) DO UPDATE`.

Schema traps handled here:
  * `tasks.pool` is GENERATED and `outbox.seq` must never be copied → explicit column lists
    (generated columns, `mod_seq` and `outbox.seq` are left to the target).
  * `tasks.parent_task_id` is a non-deferrable self-FK → tasks are streamed parents-first
    (recursive depth order), so a parent is always in the same or an earlier statement.
  * `disputes_one_open_per_task` is checked per row → resolved disputes are upserted before open
    ones, so a stale open copy is resolved before a newer open dispute of the same task arrives.
  * `outbox`: upsert on `event_id`, target assigns `seq`; `published_at` is never reset to NULL.
  * `idempotency_keys` PK has no bucket → the upsert never rewrites a row of another bucket
    (verification then fails loudly instead of corrupting the other bucket).
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

import asyncpg

from corpus.common.db import maintenance

# FK order (behavior.md §8 step 2) with conflict keys. outbox's natural key is event_id.
TABLES: list[tuple[str, tuple[str, ...]]] = [
    ("assets", ("asset_id",)),
    ("tasks", ("task_id",)),
    ("leases", ("task_id", "lease_version")),
    ("label_versions", ("label_id",)),
    ("reviews", ("review_id",)),
    ("label_corrections", ("correction_id",)),
    ("task_skips", ("skip_id",)),
    ("consensus_pairs", ("pair_id",)),
    ("disputes", ("dispute_id",)),
    ("work_ledger", ("entry_id",)),
    ("export_exclusions", ("label_id",)),
    ("idempotency_keys", ("worker_id", "bucket", "key")),
    ("outbox", ("event_id",)),
]
TABLE_NAMES = [t for t, _ in TABLES]
# Columns the target assigns itself / that legitimately differ between source and target.
_NOT_COPIED = {"mod_seq", "seq"}
_NOT_COMPARED = ("mod_seq", "seq", "published_at")

_cols_cache: dict[str, list[str]] = {}


async def copy_columns(conn: asyncpg.Connection, table: str) -> list[str]:
    cols = _cols_cache.get(table)
    if cols is None:
        rows = await conn.fetch(
            "SELECT attname FROM pg_attribute WHERE attrelid = $1::regclass AND attnum > 0 "
            "AND NOT attisdropped AND attgenerated = '' ORDER BY attnum", table)
        cols = [r["attname"] for r in rows if r["attname"] not in _NOT_COPIED]
        _cols_cache[table] = cols
    return cols


def _source_query(table: str, since: bool) -> str:
    cond = "t.bucket = $1" + (" AND t.mod_seq > $2" if since else "")
    if table == "tasks":
        # Parents first. Every task of a bucket descends from a root task of the same bucket
        # (the parent shares the asset); anything else would surface as a verify mismatch.
        return (
            "WITH RECURSIVE d(task_id, depth) AS ("
            " SELECT task_id, 0 FROM tasks WHERE bucket = $1 AND parent_task_id IS NULL"
            " UNION ALL SELECT c.task_id, d.depth + 1 FROM tasks c JOIN d ON c.parent_task_id = d.task_id"
            "  WHERE c.bucket = $1) "
            f"SELECT t.mod_seq, to_jsonb(t)::text AS j FROM tasks t JOIN d USING (task_id) WHERE {cond} "
            "ORDER BY d.depth, t.task_id")
    order = {"disputes": "(t.state = 'open'), t.dispute_id"}.get(
        table, ", ".join(f"t.{k}" for k in dict(TABLES)[table]))
    return f"SELECT t.mod_seq, to_jsonb(t)::text AS j FROM {table} t WHERE {cond} ORDER BY {order}"


async def _upsert_sql(conn: asyncpg.Connection, table: str) -> str:
    cols = await copy_columns(conn, table)
    keys = dict(TABLES)[table]
    clist = ", ".join(cols)
    upd = [c for c in cols if c not in keys]
    if table == "outbox":
        rest = [c for c in upd if c != "published_at"]
        set_ = ", ".join([f"{c} = EXCLUDED.{c}" for c in rest]
                         + ["published_at = COALESCE(outbox.published_at, EXCLUDED.published_at)"])
        where = (f"({', '.join('outbox.' + c for c in rest)}) IS DISTINCT FROM "
                 f"({', '.join('EXCLUDED.' + c for c in rest)}) "
                 "OR (outbox.published_at IS NULL AND EXCLUDED.published_at IS NOT NULL)")
    else:
        set_ = ", ".join(f"{c} = EXCLUDED.{c}" for c in upd)
        where = (f"({', '.join(f'{table}.{c}' for c in upd)}) IS DISTINCT FROM "
                 f"({', '.join('EXCLUDED.' + c for c in upd)})")
        if table == "idempotency_keys":
            where = f"idempotency_keys.bucket = EXCLUDED.bucket AND ({where})"
    return (f"INSERT INTO {table} ({clist}) SELECT {clist} FROM "
            f"jsonb_populate_recordset(NULL::{table}, $1::text::jsonb) "
            f"ON CONFLICT ({', '.join(keys)}) DO UPDATE SET {set_} WHERE {where}")


@dataclass
class PassResult:
    rows: int            # rows read from the source in this pass
    max_mod_seq: int     # max source mod_seq seen in the snapshot (new watermark)


async def copy_pass(src: asyncpg.Connection, dst: asyncpg.Connection, bucket: int,
                    since: int | None = None, page_rows: int = 2000) -> PassResult:
    """One pass: all rows of `bucket` (since=None) or those with mod_seq > since. Source snapshot
    is REPEATABLE READ read-only; target writes are one maintenance transaction (all or nothing)."""
    total = 0
    max_seq = since or 0
    async with src.transaction(isolation="repeatable_read", readonly=True):
        await src.execute("SET LOCAL TimeZone = 'UTC'")
        async with maintenance(dst):
            await dst.execute("SET LOCAL TimeZone = 'UTC'")
            for table in TABLE_NAMES:
                q = _source_query(table, since is not None)
                args = (bucket, since) if since is not None else (bucket,)
                sql = await _upsert_sql(dst, table)
                page: list[str] = []
                async for rec in src.cursor(q, *args, prefetch=page_rows):
                    page.append(rec["j"])
                    if rec["mod_seq"] > max_seq:
                        max_seq = rec["mod_seq"]
                    if len(page) >= page_rows:
                        await dst.execute(sql, "[" + ",".join(page) + "]")
                        total += len(page)
                        page = []
                if page:
                    await dst.execute(sql, "[" + ",".join(page) + "]")
                    total += len(page)
    return PassResult(total, max_seq)


def _pk_text(table: str) -> str:
    return "ROW(" + ", ".join(f"t.{k}" for k in dict(TABLES)[table]) + ")::text"


async def diff_pass(src: asyncpg.Connection, dst: asyncpg.Connection, bucket: int,
                    page_rows: int = 2000) -> PassResult:
    """Full re-copy by difference: in ONE source snapshot, compare md5(row) per primary key for
    EVERY row of the bucket against the target and upsert only rows that are missing or differ.
    Same end state as a full upsert pass (independent of mod_seq) while shipping only the delta —
    used for the fenced re-copy when `fenced_recopy='diff'`. Rows present only on the target are
    left alone (verification then fails and the migration aborts)."""
    total = 0
    async with src.transaction(isolation="repeatable_read", readonly=True):
        await src.execute("SET LOCAL TimeZone = 'UTC'")
        async with maintenance(dst):
            await dst.execute("SET LOCAL TimeZone = 'UTC'")
            for table in TABLE_NAMES:
                h = f"SELECT {_pk_text(table)} AS k, md5((to_jsonb(t) - 'mod_seq' - 'seq')::text) AS h " \
                    f"FROM {table} t WHERE t.bucket = $1"
                s_rows, d_rows = await asyncio.gather(src.fetch(h, bucket), dst.fetch(h, bucket))
                d_map = {r["k"]: r["h"] for r in d_rows}
                want = [r["k"] for r in s_rows if d_map.get(r["k"]) != r["h"]]
                if not want:
                    continue
                q = _source_query(table, False).replace(
                    "WHERE t.bucket = $1", f"WHERE t.bucket = $1 AND {_pk_text(table)} = ANY($2::text[])")
                sql = await _upsert_sql(dst, table)
                page: list[str] = []
                async for rec in src.cursor(q, bucket, want, prefetch=page_rows):
                    page.append(rec["j"])
                    if len(page) >= page_rows:
                        await dst.execute(sql, "[" + ",".join(page) + "]")
                        total += len(page)
                        page = []
                if page:
                    await dst.execute(sql, "[" + ",".join(page) + "]")
                    total += len(page)
    return PassResult(total, 0)


def _digest_sql(table: str) -> str:
    keys = dict(TABLES)[table]
    pk = "ROW(" + ", ".join(f"t.{k}" for k in keys) + ")::text"
    content = "(to_jsonb(t) " + " ".join(f"- '{c}'" for c in _NOT_COMPARED) + ")::text"
    return (f"SELECT count(*)::bigint AS n, COALESCE(sum(hashtext({pk})), 0)::bigint AS pk_sum, "
            f"COALESCE(sum(hashtext({content})), 0)::bigint AS row_sum FROM {table} t WHERE t.bucket = $1")


async def bucket_digest(conn: asyncpg.Connection, bucket: int) -> dict[str, tuple[int, int, int]]:
    """Per table: (row count, sum(hashtext(pk)), sum(hashtext(row content))). Row content excludes
    mod_seq, outbox.seq and outbox.published_at (assigned independently by each shard)."""
    out = {}
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        await conn.execute("SET LOCAL TimeZone = 'UTC'")
        for table in TABLE_NAMES:
            r = await conn.fetchrow(_digest_sql(table), bucket)
            out[table] = (r["n"], r["pk_sum"], r["row_sum"])
    return out


def digest_mismatches(a: dict, b: dict) -> list[str]:
    return [f"{t}: source={a[t]} target={b[t]}" for t in TABLE_NAMES if a[t] != b[t]]


async def delete_bucket_rows(conn: asyncpg.Connection, bucket: int, *, owned_row: bool) -> int:
    """Delete every row of the bucket (reverse FK order) in ONE maintenance transaction; optionally
    the owned_buckets row too. Caller decides whether that is safe."""
    n = 0
    async with maintenance(conn):
        for table in reversed(TABLE_NAMES):
            res = await conn.execute(f"DELETE FROM {table} WHERE bucket = $1", bucket)
            n += int(res.split()[-1])
        if owned_row:
            await conn.execute("DELETE FROM owned_buckets WHERE bucket = $1", bucket)
    return n
