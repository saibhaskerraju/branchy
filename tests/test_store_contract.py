"""The TreeStore contract, for every store (design 0005, §8 and §9)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3

import pytest

from branchy.stores import SQLiteStore, StoreConflict, TreeStore

from conftest import PG_DSN, STORE_KINDS, open_test_store  # noqa: E402

pytestmark = pytest.mark.anyio


def node(mid, parent, kind, content, seq, routing=None):
    return {"message_id": mid, "parent_message_id": parent, "node_type": kind,
            "content": content, "created_seq": seq, "created_at": "",
            "tentative": False, "routing": routing, "child_message_ids": []}


def turn_rows(n: int, parent=None):
    """The rows of the n-th turn (u<n>, a<n>), placed under parent."""
    return [node(f"u{n}", parent, "user", f"question {n}", 2 * n - 1,
                 {"action": "NEW", "n": n}),
            node(f"a{n}", f"u{n}", "assistant", f"answer {n}", 2 * n)]


def sticker(root, seq):
    return {"root_id": root, "text": f"topic {root}", "last_used_seq": seq}


async def save(store, thread, n, expected, parent=None):
    await store.save_turn(thread, {"seq": 2 * n, "active_root_id": "u1"},
                          turn_rows(n, parent), [sticker("u1", 2 * n)],
                          expected_version=expected)


@pytest.fixture(params=STORE_KINDS)
async def store(request, tmp_path):
    s, cleanup = await open_test_store(request.param, tmp_path)
    yield s
    await cleanup()


# ------------------------------------------------------------ every store

async def test_is_a_tree_store(store):
    assert isinstance(store, TreeStore)


async def test_fresh_thread(store):
    assert await store.load("t") is None
    assert await store.version("t") == 0
    assert await store.list_threads() == []
    assert await store.global_version() == 0
    assert await store.snapshot_all() == {"schema": 1, "trees": []}


async def test_save_and_load(store):
    await save(store, "t", 1, 0)
    await save(store, "t", 2, 1, parent="a1")
    snap = await store.load("t")
    assert snap["thread_id"] == snap["tree_id"] == "t"
    assert snap["version"] == 2 and snap["seq"] == 4 and snap["active_root_id"] == "u1"
    by_id = {n["message_id"]: n for n in snap["nodes"]}
    assert [n["message_id"] for n in snap["nodes"]] == ["u1", "a1", "u2", "a2"]
    assert by_id["a1"]["child_message_ids"] == ["u2"]
    assert by_id["u2"]["routing"] == {"action": "NEW", "n": 2}
    assert snap["stickers"] == [sticker("u1", 4)]
    assert await store.version("t") == 2


async def test_load_returns_a_private_copy(store):
    await save(store, "t", 1, 0)
    snap = await store.load("t")
    snap["nodes"].clear()
    assert len((await store.load("t"))["nodes"]) == 2


async def test_threads_are_separate(store):
    await save(store, "b", 1, 0)
    await save(store, "a", 1, 0)
    await save(store, "a", 2, 1, parent="a1")
    assert await store.list_threads() == ["a", "b"]
    assert await store.global_version() == 3
    trees = (await store.snapshot_all())["trees"]
    assert [(t["thread_id"], t["version"]) for t in trees] == [("a", 2), ("b", 1)]


async def test_version_conflict(store):
    await save(store, "t", 1, 0)
    with pytest.raises(StoreConflict):
        await save(store, "t", 2, 0, parent="a1")
    with pytest.raises(StoreConflict):
        await save(store, "new", 1, 3)
    assert await store.version("t") == 1 and await store.load("new") is None
    await save(store, "t", 2, 1, parent="a1")  # the store is still usable
    assert await store.version("t") == 2


async def test_conflict_on_first_save_then_save(store):
    """A first save that rolls back must not leave the store thinking the
    schema exists."""
    with pytest.raises(StoreConflict):
        await save(store, "t", 1, 5)
    await save(store, "t", 1, 0)
    assert await store.version("t") == 1


async def test_aclose_then_reuse(store):
    await save(store, "t", 1, 0)
    await store.aclose()
    await store.aclose()  # twice is fine
    assert await store.version("t") == 1  # reopens lazily


async def test_load_concurrent_with_saves_is_never_mixed(store):
    await save(store, "t", 1, 0)

    async def writer():
        for n in range(2, 12):
            await save(store, "t", n, n - 1, parent=f"a{n - 1}")
            await asyncio.sleep(0)

    async def reader():
        seen = []
        for _ in range(40):
            snap = await store.load("t")
            # each version v holds exactly v turns and a sticker of seq 2v
            assert len(snap["nodes"]) == 2 * snap["version"]
            assert snap["seq"] == 2 * snap["version"]
            assert snap["stickers"] == [sticker("u1", 2 * snap["version"])]
            seen.append(snap["version"])
            await asyncio.sleep(0)
        return seen

    _, seen = await asyncio.gather(writer(), reader())
    assert seen == sorted(seen)
    assert len(set(seen)) > 2  # the reads did interleave with the saves


async def test_concurrent_saves_on_different_threads(store):
    await asyncio.gather(*(save(store, f"t{i}", 1, 0) for i in range(5)))
    assert await store.list_threads() == [f"t{i}" for i in range(5)]


# ------------------------------------------------------------ SQLite only

class PausingStore(SQLiteStore):
    """Holds each save open inside its transaction until released."""

    def __init__(self, path):
        super().__init__(path)
        self.inside = asyncio.Event()
        self.release = asyncio.Event()

    async def _before_commit(self):
        self.inside.set()
        await self.release.wait()


async def test_cancelled_save_rolls_back_and_store_stays_usable(tmp_path):
    store = PausingStore(tmp_path / "s.db")
    store.release.set()
    await save(store, "t", 1, 0)
    store.release.clear()
    task = asyncio.create_task(save(store, "t", 2, 1, parent="a1"))
    await store.inside.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await store.version("t") == 1  # not committed
    store.release.set()
    await save(store, "t", 2, 1, parent="a1")  # the next save succeeds
    assert await store.version("t") == 2
    await store.aclose()


async def test_reads_run_while_a_save_is_held_open(tmp_path):
    store = PausingStore(tmp_path / "s.db")
    store.release.set()
    await save(store, "t", 1, 0)
    store.release.clear()
    store.inside.clear()
    task = asyncio.create_task(save(store, "t", 2, 1, parent="a1"))
    await store.inside.wait()
    snap = await asyncio.wait_for(store.snapshot_all(), 5)  # does not wait on the save
    assert [t["version"] for t in snap["trees"]] == [1]
    assert await asyncio.wait_for(store.load("t"), 5) is not None
    store.release.set()
    await task
    assert await store.version("t") == 2
    await store.aclose()


async def test_newer_schema_version_is_refused(tmp_path):
    path = tmp_path / "s.db"
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA user_version=2")
    store = SQLiteStore(path)
    with pytest.raises(RuntimeError, match="schema version 2"):
        await store.load("t")
    with pytest.raises(RuntimeError, match="schema version 2"):
        await save(store, "t", 1, 0)
    await store.aclose()


async def test_first_save_sets_user_version(tmp_path):
    path = tmp_path / "s.db"
    store = SQLiteStore(path)
    await save(store, "t", 1, 0)
    await store.aclose()
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1


async def test_reads_never_write_the_file(tmp_path):
    """A 0.4.0 file (user_version 0) opened for reads only stays unchanged,
    as the viewer needs on a read-only volume."""
    from branchy.stores.sqlite import _SCHEMA  # the 0.4.0 schema, unchanged

    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:  # what 0.4.0 wrote: no user_version
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_SCHEMA)
        conn.execute("INSERT INTO trees VALUES('t', 2, 1, 'u1', '')")
        for n in turn_rows(1):
            conn.execute(
                "INSERT INTO nodes VALUES(?,?,?,?,?,?,?,?,?)",
                ("t", n["message_id"], n["parent_message_id"], n["node_type"],
                 n["content"], n["created_seq"], "", 0,
                 json.dumps(n["routing"]) if n["routing"] else None))
        conn.execute("INSERT INTO stickers VALUES('t', 'u1', 'topic u1', 2)")
    with sqlite3.connect(path) as conn:  # fold the WAL into the main file
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()

    store = SQLiteStore(path)
    snap = await store.load("t")
    assert snap["version"] == 1 and len(snap["nodes"]) == 2
    assert await store.list_threads() == ["t"]
    await store.snapshot_all()
    await store.aclose()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0


async def test_missing_file_is_not_created_by_reads(tmp_path):
    path = tmp_path / "sub" / "none.db"
    store = SQLiteStore(path)
    assert await store.load("t") is None and await store.list_threads() == []
    assert not path.exists()
    await store.aclose()


async def test_fingerprint_changes_on_each_save_and_respects_the_filter(store):
    empty = await store.fingerprint()
    assert empty == await store.fingerprint(["t"]) == "0-0-"
    await save(store, "t", 1, 0)
    first = await store.fingerprint()
    assert first != empty and first == await store.fingerprint()  # stable
    only_t = await store.fingerprint(["t"])
    await save(store, "other", 1, 0)
    assert await store.fingerprint() != first          # any thread changed
    assert await store.fingerprint(["t"]) == only_t   # "t" did not
    await save(store, "t", 2, 1, parent="a1")
    assert await store.fingerprint(["t"]) != only_t
    assert await store.fingerprint([]) == "0-0-"


async def test_fingerprint_differs_after_a_reset_with_the_same_versions(
        store, request, tmp_path):
    """The case the old per-process token covered: a reset database whose
    versions sum to the same number still gives another fingerprint."""
    await save(store, "t", 1, 0)
    before = await store.fingerprint()
    await asyncio.sleep(0.01)  # a later save time
    reset_dir = tmp_path / "reset"
    reset_dir.mkdir()
    fresh, cleanup = await open_test_store(request.node.callspec.params["store"], reset_dir)
    try:
        await save(fresh, "t", 1, 0)  # same thread, same version, new database
        assert await fresh.fingerprint() != before
    finally:
        await cleanup()


# ------------------------------------------------------------ Postgres only

needs_pg = pytest.mark.skipif(not PG_DSN, reason="set BRANCHY_TEST_POSTGRES_DSN")


@needs_pg
async def test_postgres_instances_start_together_on_an_empty_schema():
    from branchy.stores import PostgresStore
    from conftest import drop_pg_schema, fresh_pg_schema

    schema = fresh_pg_schema()
    stores = [PostgresStore(PG_DSN, schema=schema, max_size=2) for _ in range(4)]
    try:
        await asyncio.gather(*(s.list_threads() for s in stores))  # DDL in each
        await asyncio.gather(*(save(s, f"t{i}", 1, 0) for i, s in enumerate(stores)))
        assert await stores[0].list_threads() == ["t0", "t1", "t2", "t3"]
    finally:
        for s in stores:
            await s.aclose()
        await drop_pg_schema(schema)


@needs_pg
async def test_postgres_concurrent_saves_on_one_thread_conflict():
    """Two instances save on one thread from the same version: exactly one
    wins (the row lock serialises them)."""
    from branchy.stores import PostgresStore
    from conftest import drop_pg_schema, fresh_pg_schema

    schema = fresh_pg_schema()
    a, b = (PostgresStore(PG_DSN, schema=schema) for _ in range(2))
    try:
        await save(a, "t", 1, 0)
        results = await asyncio.gather(save(a, "t", 2, 1, parent="a1"),
                                       save(b, "t", 2, 1, parent="a1"),
                                       return_exceptions=True)
        assert sorted(type(r).__name__ for r in results) == ["NoneType", "StoreConflict"]
        assert await b.version("t") == 2
    finally:
        await a.aclose()
        await b.aclose()
        await drop_pg_schema(schema)


@needs_pg
async def test_postgres_newer_schema_version_is_refused():
    import psycopg

    from branchy.stores import PostgresStore
    from conftest import drop_pg_schema, fresh_pg_schema

    schema = fresh_pg_schema()
    store = PostgresStore(PG_DSN, schema=schema)
    try:
        await store.list_threads()
        async with await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True) as c:
            await c.execute(f'UPDATE "{schema}".meta SET schema_version = 2')
        await store.aclose()
        with pytest.raises(RuntimeError, match="schema version 2"):
            await store.list_threads()
    finally:
        await store.aclose()
        await drop_pg_schema(schema)


@needs_pg
async def test_postgres_creates_its_tables_and_keeps_them():
    """Nobody creates tables by hand: the first call creates the schema, and
    a later instance (an app restart) finds the data and creates nothing."""
    import psycopg

    from branchy.stores import PostgresStore
    from conftest import drop_pg_schema, fresh_pg_schema

    schema = fresh_pg_schema()
    store = PostgresStore(PG_DSN, schema=schema)
    try:
        assert await store.load("t") is None  # schema and tables created here
        await save(store, "t", 1, 0)
        await store.aclose()
        again = PostgresStore(PG_DSN, schema=schema)
        assert [n["message_id"] for n in (await again.load("t"))["nodes"]] == ["u1", "a1"]
        await again.aclose()
        async with await psycopg.AsyncConnection.connect(PG_DSN) as c:
            rows = await (await c.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema=%s ORDER BY 1", (schema,))).fetchall()
        assert [r[0] for r in rows] == ["meta", "nodes", "stickers", "trees"]
    finally:
        await store.aclose()
        await drop_pg_schema(schema)


def test_postgres_refuses_the_windows_proactor_loop_clearly():
    """psycopg async cannot run on ProactorEventLoop (the Windows default);
    branchy says how to fix it before psycopg fails less clearly."""
    pytest.importorskip("psycopg")
    from branchy.stores.postgres import check_event_loop

    class ProactorEventLoop:  # stands in for Windows' loop on any platform
        pass

    with pytest.raises(RuntimeError, match="loop_factory=asyncio.SelectorEventLoop"):
        check_event_loop(ProactorEventLoop())
    loop = asyncio.new_event_loop()  # a selector loop on Linux and macOS
    try:
        check_event_loop(loop)
    finally:
        loop.close()


async def test_postgres_checks_the_loop_before_connecting(monkeypatch):
    pytest.importorskip("psycopg")
    from branchy.stores import postgres

    def refuse(loop):
        raise RuntimeError("wrong loop")

    monkeypatch.setattr(postgres, "check_event_loop", refuse)
    store = postgres.PostgresStore("postgresql://nobody@127.0.0.1:1/none")
    with pytest.raises(RuntimeError, match="wrong loop"):  # before any connection
        await store.load("t")
