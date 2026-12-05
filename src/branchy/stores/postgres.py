"""PostgresStore on psycopg 3 (design 0005, §10). Needs branchy-chat[postgres].

Several app instances can share one database. On first use the store creates
its schema and tables itself (CREATE ... IF NOT EXISTS, under an advisory
lock, so instances that start together do not collide); nobody creates them
by hand. Loads are one REPEATABLE READ READ ONLY transaction; a save locks the
thread's row (SELECT ... FOR UPDATE), so writers on one thread are serialised
and different threads never block each other.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Optional

from .base import StoreConflict
from .sqlite import _build

SCHEMA_VERSION = 1

try:
    import psycopg
    from psycopg import sql
    from psycopg_pool import AsyncConnectionPool
except ImportError as exc:  # pragma: no cover - exercised without the extra
    raise ImportError(
        "PostgresStore needs psycopg: install branchy-chat[postgres]"
    ) from exc

_DDL = """
CREATE SCHEMA IF NOT EXISTS {s};
CREATE TABLE IF NOT EXISTS {s}.trees(
    tree_id TEXT PRIMARY KEY,
    seq BIGINT NOT NULL,
    version BIGINT NOT NULL,
    active_root_id TEXT,
    updated_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS {s}.nodes(
    tree_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    parent_message_id TEXT,
    node_type TEXT NOT NULL,
    content TEXT NOT NULL,
    created_seq BIGINT NOT NULL,
    created_at TIMESTAMPTZ,
    tentative BOOLEAN NOT NULL DEFAULT FALSE,
    routing JSONB,
    PRIMARY KEY (tree_id, message_id)
);
CREATE INDEX IF NOT EXISTS nodes_parent ON {s}.nodes(tree_id, parent_message_id);
CREATE TABLE IF NOT EXISTS {s}.stickers(
    tree_id TEXT NOT NULL,
    root_id TEXT NOT NULL,
    text TEXT NOT NULL,
    last_used_seq BIGINT NOT NULL,
    PRIMARY KEY (tree_id, root_id)
);
CREATE TABLE IF NOT EXISTS {s}.meta(schema_version INT NOT NULL);
INSERT INTO {s}.meta(schema_version)
    SELECT {v} WHERE NOT EXISTS (SELECT 1 FROM {s}.meta);
"""


def check_event_loop(loop: asyncio.AbstractEventLoop) -> None:
    """psycopg's async mode cannot run on asyncio's ProactorEventLoop, the
    default on Windows. Fail with what to do instead of psycopg's error."""
    if type(loop).__name__ == "ProactorEventLoop":
        raise RuntimeError(
            "PostgreSQL (psycopg) cannot run on asyncio's ProactorEventLoop, the "
            "Windows default. Run the app on a SelectorEventLoop: "
            "asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop).")


def _rows_for_build(meta: tuple, nodes: list, stickers: list) -> tuple:
    """Postgres rows in the shape _build takes (timestamps as ISO text)."""
    nodes = [(r[0], r[1], r[2], r[3], r[4],
              r[5].isoformat() if r[5] is not None else "", r[6], r[7])
             for r in nodes]
    return meta, nodes, stickers


def _build_pg(thread_id: str, meta: tuple, nodes: list, stickers: list) -> dict:
    """The snapshot dict (CPU work: runs in the executor, including the JSON
    parse of each routing record, fetched as text)."""
    return _build(thread_id, *_rows_for_build(meta, nodes, stickers))


class PostgresStore:
    """A TreeStore in a Postgres schema ("branchy"; tests use their own).
    conninfo is a libpq URL or DSN; the store opens its own pool and closes
    it in aclose()."""

    # the viewer must be limited to some threads on a shared database (§12)
    requires_thread_filter = True

    def __init__(
        self,
        conninfo: str,
        *,
        schema: str = "branchy",
        min_size: int = 1,
        max_size: int = 10,
    ) -> None:
        self.conninfo = conninfo
        self.schema = schema
        self._pool: Optional["AsyncConnectionPool"] = None
        self._min_size, self._max_size = min_size, max_size
        self._open_lock = asyncio.Lock()
        self._ready = False
        s = sql.Identifier(schema)
        q = lambda text: sql.SQL(text).format(s=s)  # noqa: E731
        self._q = {
            "meta": q("SELECT seq, version, active_root_id FROM {s}.trees WHERE tree_id=%s"),
            "nodes": q("SELECT message_id, parent_message_id, node_type, content,"
                       " created_seq, created_at, tentative, routing::text"
                       " FROM {s}.nodes WHERE tree_id=%s ORDER BY created_seq"),
            "stickers": q("SELECT root_id, text, last_used_seq FROM {s}.stickers"
                          " WHERE tree_id=%s"),
            "version": q("SELECT version FROM {s}.trees WHERE tree_id=%s"),
            "global": q("SELECT COALESCE(SUM(version), 0) FROM {s}.trees"),
            "list": q("SELECT tree_id FROM {s}.trees ORDER BY tree_id"),
            "fingerprint": q("SELECT COUNT(*), COALESCE(SUM(version), 0),"
                             " COALESCE(MAX(updated_at)::text, '') FROM {s}.trees"),
            "fingerprint_some": q("SELECT COUNT(*), COALESCE(SUM(version), 0),"
                                  " COALESCE(MAX(updated_at)::text, '') FROM {s}.trees"
                                  " WHERE tree_id = ANY(%s)"),
            "insert_tree": q("INSERT INTO {s}.trees(tree_id, seq, version, active_root_id,"
                             " updated_at) VALUES(%s, 0, 0, NULL, now())"
                             " ON CONFLICT (tree_id) DO NOTHING"),
            "lock": q("SELECT version FROM {s}.trees WHERE tree_id=%s FOR UPDATE"),
            "insert_node": q("INSERT INTO {s}.nodes(tree_id, message_id, parent_message_id,"
                             " node_type, content, created_seq, created_at, tentative,"
                             " routing) VALUES(%s,%s,%s,%s,%s,%s,"
                             " NULLIF(%s, '')::timestamptz,%s,%s::jsonb)"),
            "delete_stickers": q("DELETE FROM {s}.stickers WHERE tree_id=%s"),
            "insert_sticker": q("INSERT INTO {s}.stickers(tree_id, root_id, text,"
                                " last_used_seq) VALUES(%s,%s,%s,%s)"),
            "update_tree": q("UPDATE {s}.trees SET seq=%s, version=%s, active_root_id=%s,"
                             " updated_at=now() WHERE tree_id=%s"),
            "schema_version": q("SELECT max(schema_version) FROM {s}.meta"),
        }
        self._ddl = sql.SQL(_DDL).format(s=s, v=sql.Literal(SCHEMA_VERSION))
        self._ddl_lock_key = f"branchy:{schema}"

    # ------------------------------------------------------------ setup

    async def _get_pool(self) -> "AsyncConnectionPool":
        """The pool, opened once; the tables are created (if missing) and
        their schema version checked on first use."""
        if self._ready:
            return self._pool
        check_event_loop(asyncio.get_running_loop())
        async with self._open_lock:
            if self._ready:
                return self._pool
            if self._pool is None:
                # check: a connection the server dropped while idle (restart,
                # failover, proxy timeout) is replaced on checkout, not handed
                # to a call that would then fail
                pool = AsyncConnectionPool(self.conninfo, min_size=self._min_size,
                                           max_size=self._max_size, open=False,
                                           check=AsyncConnectionPool.check_connection)
                await pool.open()
                self._pool = pool
            async with self._pool.connection() as conn:
                await self._run_ddl(conn)
                await self._check_version(conn)
            self._ready = True
        return self._pool

    async def _run_ddl(self, conn) -> None:
        """CREATE ... IF NOT EXISTS under an advisory lock, so instances that
        start together do not collide."""
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                               (self._ddl_lock_key,))
            await conn.execute(self._ddl)

    async def _check_version(self, conn) -> None:
        async with conn.transaction():
            row = await (await conn.execute(self._q["schema_version"])).fetchone()
        found = row[0] or 0
        if found > SCHEMA_VERSION:
            raise RuntimeError(
                f"schema {self.schema!r}: schema version {found} is newer than "
                f"this release supports ({SCHEMA_VERSION}); upgrade branchy-chat")

    # ------------------------------------------------------------ reads

    async def _read(self, fetch) -> Any:
        """fetch(conn) inside one REPEATABLE READ READ ONLY transaction."""
        pool = await self._get_pool()
        async with pool.connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                return await fetch(conn)

    async def _fetch_thread(self, conn, thread_id: str):
        meta = await (await conn.execute(self._q["meta"], (thread_id,))).fetchone()
        if meta is None:
            return None
        nodes = await (await conn.execute(self._q["nodes"], (thread_id,))).fetchall()
        stickers = await (await conn.execute(self._q["stickers"], (thread_id,))).fetchall()
        return thread_id, tuple(meta), list(nodes), list(stickers)

    async def load(self, thread_id: str) -> Optional[dict]:
        rows = await self._read(lambda c: self._fetch_thread(c, thread_id))
        if rows is None:
            return None
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _build_pg, *rows)

    async def version(self, thread_id: str) -> int:
        async def fetch(conn):
            row = await (await conn.execute(self._q["version"], (thread_id,))).fetchone()
            return row[0] if row else 0
        return await self._read(fetch)

    async def global_version(self) -> int:
        async def fetch(conn):
            row = await (await conn.execute(self._q["global"])).fetchone()
            return int(row[0])
        return await self._read(fetch)

    async def fingerprint(self, thread_ids: Optional[list[str]] = None) -> str:
        """Thread count, summed versions and the latest save time, over
        thread_ids (or every thread): the same from every app instance (see
        SQLiteStore.fingerprint)."""
        async def fetch(conn):
            if thread_ids is None:
                cur = await conn.execute(self._q["fingerprint"])
            else:
                cur = await conn.execute(self._q["fingerprint_some"], (list(thread_ids),))
            row = await cur.fetchone()
            return f"{row[0]}-{row[1]}-{row[2]}"
        return await self._read(fetch)

    async def list_threads(self) -> list[str]:
        async def fetch(conn):
            return [r[0] for r in await (await conn.execute(self._q["list"])).fetchall()]
        return await self._read(fetch)

    async def snapshot_all(self) -> dict:
        """Every thread, from one read transaction. Use a viewer thread filter
        instead on a shared database: this loads every conversation."""
        async def fetch(conn):
            ids = [r[0] for r in await (await conn.execute(self._q["list"])).fetchall()]
            out = []
            for t in ids:
                rows = await self._fetch_thread(conn, t)
                if rows is not None:
                    out.append(rows)
            return out

        all_rows = await self._read(fetch)
        loop = asyncio.get_running_loop()
        trees = await loop.run_in_executor(
            None, lambda: [_build_pg(*rows) for rows in all_rows])
        return {"schema": 1, "trees": trees}

    # ------------------------------------------------------------ write

    async def save_turn(
        self,
        thread_id: str,
        tree_meta: dict,
        nodes: list[dict],
        stickers: list[dict],
        *,
        expected_version: int,
    ) -> None:
        pool = await self._get_pool()
        q = self._q
        async with pool.connection() as conn:
            async with conn.transaction():  # READ COMMITTED (the default)
                await conn.execute(q["insert_tree"], (thread_id,))
                row = await (await conn.execute(q["lock"], (thread_id,))).fetchone()
                stored = row[0]
                if stored != expected_version:
                    raise StoreConflict(
                        f"thread {thread_id!r}: stored version {stored} != "
                        f"expected {expected_version}")
                async with conn.cursor() as cur:
                    await cur.executemany(q["insert_node"], [
                        (thread_id, n["message_id"], n["parent_message_id"],
                         n["node_type"], n["content"], n["created_seq"],
                         n.get("created_at") or "", bool(n.get("tentative")),
                         json.dumps(n["routing"]) if n.get("routing") is not None
                         else None)
                        for n in nodes])
                    await cur.execute(q["delete_stickers"], (thread_id,))
                    await cur.executemany(q["insert_sticker"], [
                        (thread_id, s["root_id"], s["text"], s["last_used_seq"])
                        for s in stickers])
                await conn.execute(q["update_tree"], (
                    tree_meta.get("seq", 0), expected_version + 1,
                    tree_meta.get("active_root_id"), thread_id))

    async def aclose(self) -> None:
        """Close the pool; the next call opens a new one."""
        pool, self._ready = self._pool, False
        if pool is not None:
            self._pool = None
            await pool.close()

