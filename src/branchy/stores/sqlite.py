"""SQLiteStore on aiosqlite (design 0005, §9).

Two connections, each opened lazily and guarded by its own asyncio.Lock: the
write connection serialises save_turn, the read connection serves every
read. In WAL mode reads run while a write is in progress, so a viewer
refresh never waits on a save.

The schema is the 0.4.0 schema, so 0.4.0 files open unchanged. PRAGMA
user_version is set to 1 on the first save (never on a read, so a read-only
file is never written); a file with a higher version is refused.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from datetime import datetime, timezone
from typing import Optional

import aiosqlite

from .base import StoreConflict, snapshot

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS trees(
    tree_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL,
    version INTEGER NOT NULL,
    active_root_id TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS nodes(
    tree_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    parent_message_id TEXT,
    node_type TEXT NOT NULL,
    content TEXT NOT NULL,
    created_seq INTEGER NOT NULL,
    created_at TEXT,
    tentative INTEGER NOT NULL DEFAULT 0,
    routing TEXT,
    PRIMARY KEY(tree_id, message_id)
);
CREATE INDEX IF NOT EXISTS nodes_parent ON nodes(tree_id, parent_message_id);
CREATE TABLE IF NOT EXISTS stickers(
    tree_id TEXT NOT NULL,
    root_id TEXT NOT NULL,
    text TEXT NOT NULL,
    last_used_seq INTEGER NOT NULL,
    PRIMARY KEY(tree_id, root_id)
);
"""

_NODE_COLS = ("message_id, parent_message_id, node_type, content, created_seq,"
              " created_at, tentative, routing")


def _build(thread_id: str, meta: tuple, node_rows: list, sticker_rows: list) -> dict:
    """The snapshot dict from fetched rows (CPU work: runs in the executor)."""
    seq, version, active_root_id = meta
    children: dict[Optional[str], list[str]] = {}
    for r in node_rows:
        children.setdefault(r[1], []).append(r[0])
    nodes = [
        {
            "message_id": r[0],
            "content": r[3],
            "node_type": r[2],
            "parent_message_id": r[1],
            "child_message_ids": children.get(r[0], []),
            "created_seq": r[4],
            "created_at": r[5] or "",
            "tentative": bool(r[6]),
            "routing": json.loads(r[7]) if r[7] else None,
        }
        for r in node_rows
    ]
    stickers = [{"root_id": r[0], "text": r[1], "last_used_seq": r[2]}
                for r in sticker_rows]
    return snapshot(thread_id,
                    {"seq": seq, "version": version, "active_root_id": active_root_id},
                    nodes, stickers)


async def _set_wal(conn: aiosqlite.Connection, budget_s: float = 30.0) -> None:
    """PRAGMA journal_mode=WAL, retried while the file is locked. Switching a
    new file to WAL needs an exclusive lock and SQLite does not apply the busy
    timeout to it, so processes opening a fresh file together would otherwise
    fail at once with "database is locked"."""
    loop = asyncio.get_running_loop()
    deadline, delay = loop.time() + budget_s, 0.01
    while True:
        try:
            await conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or loop.time() + delay > deadline:
                raise
        await asyncio.sleep(delay)
        delay = min(delay * 2, 0.5)


class SQLiteStore:
    """A TreeStore in one SQLite file. Bound to the event loop of its first
    call, like the BranchingChat that owns it."""

    def __init__(self, path: str | os.PathLike = ".branchy/branchy.sqlite3") -> None:
        self.path = str(path)
        self._writer: Optional[aiosqlite.Connection] = None
        self._reader: Optional[aiosqlite.Connection] = None
        self._write_lock = asyncio.Lock()
        self._read_lock = asyncio.Lock()
        self._schema_ready = False

    # ------------------------------------------------------------ connections

    async def _open(self) -> aiosqlite.Connection:
        # isolation_level=None: no implicit transactions; BEGIN/COMMIT are ours
        conn = await aiosqlite.connect(self.path, timeout=30, isolation_level=None)
        try:
            row = await (await conn.execute("PRAGMA user_version")).fetchone()
            if row[0] > SCHEMA_VERSION:
                raise RuntimeError(
                    f"{self.path}: schema version {row[0]} is newer than this "
                    f"release supports ({SCHEMA_VERSION}); upgrade branchy-chat"
                )
            await conn.execute("PRAGMA foreign_keys=ON")
        except BaseException:
            await conn.close()
            raise
        return conn

    async def _write_conn(self) -> aiosqlite.Connection:
        if self._writer is None:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
            conn = await self._open()
            try:
                await _set_wal(conn)
                await conn.execute("PRAGMA synchronous=NORMAL")
            except BaseException:
                await conn.close()
                raise
            self._writer = conn
        return self._writer

    async def _read_conn(self) -> Optional[aiosqlite.Connection]:
        """None while the file does not exist: reads see no threads, and
        nothing is created."""
        if self._reader is None:
            if not os.path.exists(self.path):
                return None
            self._reader = await self._open()
        return self._reader

    async def _ensure_schema(self, conn: aiosqlite.Connection) -> None:
        """Create the tables and set user_version, inside the save's
        transaction. Runs until a save commits: a rolled-back save also rolls
        back the tables."""
        if self._schema_ready:
            return
        for stmt in filter(str.strip, _SCHEMA.split(";")):
            await conn.execute(stmt)
        row = await (await conn.execute("PRAGMA user_version")).fetchone()
        if row[0] == 0:
            await conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    @staticmethod
    async def _end(conn: aiosqlite.Connection, sql: str) -> None:
        """COMMIT or ROLLBACK, shielded so a cancellation never leaves the
        connection inside an open transaction. aiosqlite runs every queued
        call in order, even when its caller was cancelled, so a ROLLBACK
        queued after a cancelled statement still ends that transaction."""
        await asyncio.shield(conn.execute(sql))

    async def _rollback(self, conn: aiosqlite.Connection) -> None:
        try:
            await self._end(conn, "ROLLBACK")
        except sqlite3.Error:
            pass  # no transaction open

    # ------------------------------------------------------------ reads

    async def _read(self, fetch):
        """Run fetch(conn) inside one read transaction; None, [] or 0 when
        the file or its tables do not exist yet."""
        async with self._read_lock:
            conn = await self._read_conn()
            if conn is None:
                return None
            try:
                await conn.execute("BEGIN")
                result = await fetch(conn)
            except sqlite3.OperationalError as exc:
                await self._rollback(conn)
                if "no such table" in str(exc):
                    return None
                raise
            except BaseException:
                await self._rollback(conn)
                raise
            await self._end(conn, "COMMIT")
            return result

    @staticmethod
    async def _fetch_thread(conn: aiosqlite.Connection, thread_id: str):
        meta = await (await conn.execute(
            "SELECT seq, version, active_root_id FROM trees WHERE tree_id=?",
            (thread_id,))).fetchone()
        if meta is None:
            return None
        nodes = await conn.execute_fetchall(
            f"SELECT {_NODE_COLS} FROM nodes WHERE tree_id=? ORDER BY created_seq",
            (thread_id,))
        stickers = await conn.execute_fetchall(
            "SELECT root_id, text, last_used_seq FROM stickers WHERE tree_id=?",
            (thread_id,))
        return thread_id, tuple(meta), list(nodes), list(stickers)

    async def load(self, thread_id: str) -> Optional[dict]:
        rows = await self._read(lambda c: self._fetch_thread(c, thread_id))
        if rows is None:
            return None
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _build, *rows)

    async def version(self, thread_id: str) -> int:
        async def fetch(conn):
            row = await (await conn.execute(
                "SELECT version FROM trees WHERE tree_id=?", (thread_id,))).fetchone()
            return row[0] if row else 0
        return await self._read(fetch) or 0

    async def global_version(self) -> int:
        async def fetch(conn):
            row = await (await conn.execute(
                "SELECT COALESCE(SUM(version),0) FROM trees")).fetchone()
            return int(row[0])
        return await self._read(fetch) or 0

    async def fingerprint(self, thread_ids: Optional[list[str]] = None) -> str:
        """A label of the stored state, the same from every process: thread
        count, summed versions and the latest save time, over thread_ids (or
        every thread). It changes on every save, and after a database reset
        even if the versions sum to the same number. The viewer's ETag."""
        where, args = "", ()
        if thread_ids is not None:
            if not thread_ids:
                return "0-0-"
            where = f" WHERE tree_id IN ({','.join('?' * len(thread_ids))})"
            args = tuple(thread_ids)

        async def fetch(conn):
            row = await (await conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(version),0), COALESCE(MAX(updated_at),'')"
                f" FROM trees{where}", args)).fetchone()
            return f"{row[0]}-{row[1]}-{row[2]}"
        return await self._read(fetch) or "0-0-"

    async def list_threads(self) -> list[str]:
        async def fetch(conn):
            rows = await conn.execute_fetchall(
                "SELECT tree_id FROM trees ORDER BY tree_id")
            return [r[0] for r in rows]
        return await self._read(fetch) or []

    async def snapshot_all(self) -> dict:
        """Every thread, from one read transaction."""
        async def fetch(conn):
            ids = [r[0] for r in await conn.execute_fetchall(
                "SELECT tree_id FROM trees ORDER BY tree_id")]
            return [rows for rows in [await self._fetch_thread(conn, t) for t in ids]
                    if rows is not None]

        all_rows = await self._read(fetch) or []
        loop = asyncio.get_running_loop()
        trees = await loop.run_in_executor(
            None, lambda: [_build(*rows) for rows in all_rows])
        return {"schema": 1, "trees": trees}

    # ------------------------------------------------------------ write

    async def _before_commit(self) -> None:
        """Test hook: runs inside the save's transaction, before COMMIT."""

    async def save_turn(
        self,
        thread_id: str,
        tree_meta: dict,
        nodes: list[dict],
        stickers: list[dict],
        *,
        expected_version: int,
    ) -> None:
        async with self._write_lock:
            conn = await self._write_conn()
            committing = False
            try:
                await conn.execute("BEGIN IMMEDIATE")
                await self._ensure_schema(conn)
                row = await (await conn.execute(
                    "SELECT version FROM trees WHERE tree_id=?", (thread_id,))).fetchone()
                stored = row[0] if row else 0
                if stored != expected_version:
                    raise StoreConflict(
                        f"thread {thread_id!r}: stored version {stored} != "
                        f"expected {expected_version}"
                    )
                if row is None:
                    await conn.execute(
                        "INSERT INTO trees(tree_id, seq, version, active_root_id,"
                        " updated_at) VALUES(?,?,?,?,?)",
                        (thread_id, 0, 0, None, ""))
                await conn.executemany(
                    f"INSERT INTO nodes(tree_id, {_NODE_COLS}) VALUES(?,?,?,?,?,?,?,?,?)",
                    [(thread_id, n["message_id"], n["parent_message_id"],
                      n["node_type"], n["content"], n["created_seq"],
                      n.get("created_at", ""), int(bool(n.get("tentative"))),
                      json.dumps(n["routing"]) if n.get("routing") is not None else None)
                     for n in nodes])
                await conn.execute("DELETE FROM stickers WHERE tree_id=?", (thread_id,))
                await conn.executemany(
                    "INSERT INTO stickers(tree_id, root_id, text, last_used_seq)"
                    " VALUES(?,?,?,?)",
                    [(thread_id, s["root_id"], s["text"], s["last_used_seq"])
                     for s in stickers])
                await conn.execute(
                    "UPDATE trees SET seq=?, version=?, active_root_id=?, updated_at=?"
                    " WHERE tree_id=?",
                    (tree_meta.get("seq", 0), expected_version + 1,
                     tree_meta.get("active_root_id"),
                     datetime.now(timezone.utc).isoformat(), thread_id))
                await self._before_commit()
                committing = True
                await self._end(conn, "COMMIT")
            except asyncio.CancelledError:
                # cancelled while COMMIT ran: it finishes on its own (shielded),
                # committed or not; a retry with the same Turn is safe
                if not committing:
                    await self._rollback(conn)
                raise
            except BaseException:
                await self._rollback(conn)
                raise
            self._schema_ready = True

    async def aclose(self) -> None:
        for name in ("_writer", "_reader"):
            conn = getattr(self, name)
            if conn is not None:
                setattr(self, name, None)
                await conn.close()
