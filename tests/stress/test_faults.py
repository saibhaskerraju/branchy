"""Fault injection (docs/test-plan.md, section 4). Required result in every
case: a turn is either fully saved (user message, reply, version + 1) or
absent, a retry with the same message_id stores it exactly once, and nothing
hangs. The LLM check's failures are in test_routing_properties.py.
"""

from __future__ import annotations

import asyncio
import json
import multiprocessing as mp
import os
import random
import signal
import sqlite3
import time
import uuid

import pytest

from stress_helpers import PG_DSN, PROMPTS, check_snapshot, drop_pg_schema, make_chat

pytestmark = pytest.mark.anyio
CTX = mp.get_context("spawn")
needs_pg = pytest.mark.skipif(not PG_DSN, reason="needs Postgres")


async def stored(chat, thread="t"):
    snap = await chat.store.load(thread)
    return check_snapshot(snap, thread)


def admin(sql: str, *args):
    import psycopg

    with psycopg.connect(PG_DSN, autocommit=True) as c:
        cur = c.execute(sql, args or None)
        return cur.fetchall() if cur.description else None


# ------------------------------------------------------------ Postgres: backend killed mid-record

def install_kill_trigger(schema: str, kills: int, row: str):
    """The next `kills` inserts into nodes of the given row type
    (user | assistant) terminate their own backend: the connection dies in
    the middle of record()'s transaction. A sequence counts (not rolled back)."""
    s = f'"{schema}"'
    admin(f"CREATE SEQUENCE {s}.fault_seq")
    admin(f"""CREATE FUNCTION {s}.fault() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF nextval('{schema}.fault_seq') <= {kills} THEN
            PERFORM pg_terminate_backend(pg_backend_pid());
          END IF;
          RETURN NEW;
        END $$""")
    admin(f"CREATE TRIGGER fault BEFORE INSERT ON {s}.nodes FOR EACH ROW "
          f"WHEN (NEW.node_type = '{row}') EXECUTE FUNCTION {s}.fault()")


@needs_pg
@pytest.mark.parametrize("row", ["user", "assistant"])
async def test_backend_terminated_during_record(tmp_path, fake_llm, row):
    chat, cleanup = await make_chat("postgres", tmp_path, thread_id="t")
    try:
        await chat.add_message(PROMPTS[3], "CREATE INDEX.", message_id="u1")
        install_kill_trigger(chat.store.schema, kills=3, row=row)
        turn = await chat.route(PROMPTS[4], message_id="u2")
        failures = 0
        for _ in range(10):  # an app retries the same Turn
            try:
                await chat.record(turn, "Add a WHERE clause.")
                break
            except Exception as exc:
                failures += 1
                assert "terminat" in str(exc).lower() or "closed" in str(exc).lower(), exc
                facts = await stored(chat)  # nothing partial: absent, version unchanged
                assert facts["users"] == ["u1"]
        assert failures == 3
        facts = await stored(chat)
        assert facts["users"] == ["u1", "u2"]
        again = await chat.record(turn, "a different answer")
        assert again.replayed and again.answer == "Add a WHERE clause."
    finally:
        await cleanup()


@needs_pg
async def test_idle_pool_connections_dropped(tmp_path, fake_llm):
    """Postgres restarted / failed over / a proxy closed idle connections.
    Required: no data loss, and no call fails: the pool checks a connection
    on checkout and replaces a dead one (BUG-6, fixed)."""
    chat, cleanup = await make_chat("postgres", tmp_path, thread_id="t", max_size=4)
    try:
        await asyncio.gather(*(chat.add_message(PROMPTS[i], "a", thread_id=f"w{i}")
                               for i in range(4)))  # open several pool connections
        turn = await chat.route(PROMPTS[4], thread_id="w0", message_id="after")
        killed = admin("SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity "
                       "WHERE usename = current_user AND pid <> pg_backend_pid() "
                       "AND datname = current_database() AND state = 'idle'")[0][0]
        assert killed >= 1
        failed = 0
        for _ in range(killed + 3):
            try:
                await chat.record(turn, "a")
                break
            except Exception as exc:
                failed += 1
                assert "terminat" in str(exc).lower() or "closed" in str(exc).lower(), exc
        assert failed == 0, (failed, killed)
        assert (await stored(chat, "w0"))["users"][-1] == "after"
        for i in range(4):
            await chat.add_message("follow-up", "b", thread_id=f"w{i}")
        assert json.dumps({"killed": killed, "failed_calls": failed})
        _note("idle connections dropped", {"pooled_connections_killed": killed,
                                           "calls_failed_before_recovery": failed})
    finally:
        await cleanup()


@needs_pg
async def test_first_call_after_connection_loss_succeeds(tmp_path, fake_llm):
    chat, cleanup = await make_chat("postgres", tmp_path, thread_id="t")
    try:
        await chat.add_message(PROMPTS[0], "a")
        admin("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = "
              "current_user AND pid <> pg_backend_pid() AND datname = current_database() "
              "AND state = 'idle'")
        await chat.add_message(PROMPTS[1], "b")
    finally:
        await cleanup()


@needs_pg
async def test_unreachable_server_fails_cleanly():
    from branchy.stores import PostgresStore

    store = PostgresStore("postgresql://branchy:branchy@127.0.0.1:1/none")
    t0 = time.monotonic()
    with pytest.raises(Exception) as info:
        await asyncio.wait_for(store.load("t"), 90)  # never hangs
    secs = time.monotonic() - t0
    assert type(info.value).__name__ == "PoolTimeout" and secs < 40
    _note("unreachable server", {"error": type(info.value).__name__,
                                 "seconds_to_fail": round(secs, 1)})
    await store.aclose()


@needs_pg
async def test_pool_of_one_with_many_tasks(tmp_path, fake_llm):
    chat, cleanup = await make_chat("postgres", tmp_path, max_size=1)
    try:
        t0 = time.monotonic()
        await asyncio.wait_for(asyncio.gather(*(
            chat.add_message(PROMPTS[i % len(PROMPTS)], "a", thread_id=f"p{i}")
            for i in range(60))), 120)
        assert len(await chat.store.list_threads()) == 60
        # the only connection held by a long transaction: others wait, then finish
        pool = await chat.store._get_pool()

        async def hold():
            async with pool.connection() as conn:
                await conn.execute("SELECT pg_sleep(2)")

        holder = asyncio.create_task(hold())
        await asyncio.sleep(0.2)
        waiters = asyncio.gather(*(chat.add_message("And then?", "b", thread_id=f"p{i}")
                                   for i in range(10)))
        await asyncio.wait_for(asyncio.gather(holder, waiters), 60)
        _note("pool max_size=1", {"tasks": 60, "seconds": round(time.monotonic() - t0, 1)})
    finally:
        await cleanup()


# ------------------------------------------------------------ cancellation at random times

async def test_cancelled_record_is_all_or_nothing(kind, tmp_path, fake_llm):
    chat, cleanup = await make_chat(kind, tmp_path, thread_id="t")
    rng = random.Random(11)
    outcomes = {"saved": 0, "absent": 0}
    try:
        await chat.add_message(PROMPTS[0], "a", message_id="u0")
        for i in range(1, 81):
            turn = await chat.route(PROMPTS[i % len(PROMPTS)], message_id=f"u{i}")
            task = asyncio.create_task(chat.record(turn, f"answer {i}"))
            await asyncio.sleep(rng.uniform(0, 0.02))
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            facts = await stored(chat)          # well formed after every cancel
            present = f"u{i}" in facts["users"]
            outcomes["saved" if present else "absent"] += 1
            saved = await chat.record(turn, f"answer {i}")  # retry: stored exactly once
            assert saved.answer == f"answer {i}"
            facts = await stored(chat)
            assert facts["users"].count(f"u{i}") == 1 and facts["turns"] == i + 1
        assert outcomes["saved"] and outcomes["absent"]  # both cases were exercised
        _note(f"cancel during record ({kind})", outcomes)
    finally:
        await cleanup()


# ------------------------------------------------------------ processes killed

def _route_then_die(args):
    kind, where, out = args
    import litellm

    async def no_llm(**kwargs):
        raise RuntimeError("no model")

    litellm.acompletion = no_llm
    from branchy import BranchingChat
    from branchy.stores import PostgresStore, SQLiteStore

    async def main():
        chat = BranchingChat(model="x/y", thread_id="t")
        chat.store = (PostgresStore(PG_DSN, schema=where) if kind == "postgres"
                      else SQLiteStore(where))
        turn = await chat.route("And a partial index?", message_id="orphan")
        tmp = out + ".tmp"
        with open(tmp, "w") as f:
            f.write(turn.model_dump_json())
        os.replace(tmp, out)
        os._exit(9)  # killed between route() and record(): no cleanup at all

    asyncio.run(main())


def _save_forever(args):
    kind, where, start, ready = args
    import litellm

    async def no_llm(**kwargs):
        raise RuntimeError("no model")

    litellm.acompletion = no_llm
    from branchy import BranchingChat
    from branchy.stores import PostgresStore, SQLiteStore

    async def main():
        chat = BranchingChat(model="x/y", thread_id="t")
        chat.store = (PostgresStore(PG_DSN, schema=where) if kind == "postgres"
                      else SQLiteStore(where))
        for i in range(start, start + 100000):
            await chat.add_message(PROMPTS[i % len(PROMPTS)], f"answer {i}", message_id=f"k{i}")
            if i == start:
                open(ready, "w").close()  # saving: the kill timer may start

    asyncio.run(main())


async def _wait_for_file(path, timeout):
    t0 = time.monotonic()
    while not os.path.exists(path):
        assert time.monotonic() - t0 < timeout, f"child never wrote {path}"
        await asyncio.sleep(0.05)


async def _where(kind, tmp_path):
    return (f"fk_{uuid.uuid4().hex[:10]}" if kind == "postgres"
            else str(tmp_path / "k.sqlite3"))


async def test_process_killed_between_route_and_record(kind, tmp_path, fake_llm):
    from branchy import Turn

    where = await _where(kind, tmp_path)
    chat, cleanup = await make_chat(kind, tmp_path, thread_id="t",
                                    schema=where if kind == "postgres" else None)
    if kind == "sqlite":
        from branchy.stores import SQLiteStore
        chat.store = SQLiteStore(where)
    try:
        await chat.add_message(PROMPTS[3], "CREATE INDEX.", message_id="u1")
        out = str(tmp_path / "turn.json")
        p = CTX.Process(target=_route_then_die, args=((kind, where, out),))
        p.start()
        await _wait_for_file(out, 180)  # a fresh interpreter imports litellm slowly
        turn = Turn.model_validate_json(open(out).read())
        await asyncio.to_thread(p.join, 30)
        assert p.exitcode == 9
        assert (await stored(chat))["users"] == ["u1"]     # route() wrote nothing
        await chat.add_message("Give me a vegan pasta sauce recipe", "x", message_id="u2")
        saved = await chat.record(turn, "Add a WHERE clause.")  # finished by this process
        assert saved.decision.stale  # another turn was saved in between
        assert (await stored(chat))["users"] == ["u1", "u2", "orphan"]
    finally:
        await cleanup()


async def test_process_killed_during_saves(kind, tmp_path, fake_llm):
    """SIGKILL a process that saves turns in a loop, at a random moment, five
    times. After each kill: the file/schema is intact, every stored turn is
    complete, the version matches; then every in-flight turn is retried from
    this process and stored exactly once."""
    where = await _where(kind, tmp_path)
    chat, cleanup = await make_chat(kind, tmp_path, thread_id="t",
                                    schema=where if kind == "postgres" else None)
    if kind == "sqlite":
        from branchy.stores import SQLiteStore
        chat.store = SQLiteStore(where)
    rng = random.Random(5)
    start, killed_at = 0, []
    try:
        await chat.add_message(PROMPTS[0], "warm-up", message_id="w0")
        for round_ in range(5):
            ready = str(tmp_path / f"ready{round_}")
            p = CTX.Process(target=_save_forever, args=((kind, where, start, ready),))
            p.start()
            await _wait_for_file(ready, 180)
            await asyncio.sleep(rng.uniform(0.5, 2.0))
            os.kill(p.pid, signal.SIGKILL)
            await asyncio.to_thread(p.join, 30)
            if kind == "sqlite":
                with sqlite3.connect(where) as c:
                    assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            facts = await stored(chat)
            done = [u for u in facts["users"] if u.startswith("k")]
            last = max((int(u[1:]) for u in done), default=start - 1)
            killed_at.append(last - start + 1)
            # retry the in-flight one and the next: each stored exactly once
            for i in (last + 1, last + 2):
                t = await chat.route(PROMPTS[i % len(PROMPTS)], message_id=f"k{i}")
                if not t.replayed:
                    await chat.record(t, f"answer {i}")
            facts = await stored(chat)
            ids = facts["users"]
            assert len(ids) == len(set(ids))
            start = last + 3
        assert all(n > 0 for n in killed_at), killed_at
        _note(f"SIGKILL during saves ({kind})", {"turns_saved_before_each_kill": killed_at})
    finally:
        await cleanup()


# ------------------------------------------------------------ schema versions

async def test_sqlite_file_from_0_4_opens_and_upgrades(tmp_path, fake_llm):
    """A 0.4.0 file (same tables, user_version 0) opens, keeps its turns and
    gets user_version 1 on the first save."""
    from branchy.stores import SQLiteStore
    from branchy.stores.sqlite import _SCHEMA

    path = tmp_path / "old.sqlite3"
    with sqlite3.connect(path) as c:
        c.executescript(_SCHEMA)
        c.execute("INSERT INTO trees VALUES('t', 2, 1, 'u1', '')")
        c.execute("INSERT INTO nodes VALUES('t','u1',NULL,'user','How do I index?',1,'',0,NULL)")
        c.execute("INSERT INTO nodes VALUES('t','a1','u1','assistant','CREATE INDEX',2,'',0,NULL)")
    chat, cleanup = await make_chat("sqlite", tmp_path, thread_id="t")
    chat.store = SQLiteStore(path)
    try:
        t = await chat.add_message("And a partial one?", "WHERE.")
        assert t.decision.target_message_id == "a1"
        replay = await chat.route("How do I index?", message_id="u1")
        assert replay.replayed and replay.decision.action == "NEW"
        check_snapshot(await chat.store.load("t"), "t")
    finally:
        await cleanup()
    with sqlite3.connect(path) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == 1


@needs_pg
@pytest.mark.parametrize("meta", ["missing table", "empty", "version 0", "version 1",
                                  "version 2", "two rows"])
async def test_postgres_meta_table_states(fake_llm, tmp_path, meta):
    from branchy.stores import PostgresStore

    schema = f"mt_{uuid.uuid4().hex[:10]}"
    s = f'"{schema}"'
    try:
        store = PostgresStore(PG_DSN, schema=schema)
        await store.list_threads()  # create everything
        await store.aclose()
        admin(f"DROP TABLE {s}.meta")
        if meta != "missing table":
            admin(f"CREATE TABLE {s}.meta(schema_version INT NOT NULL)")
            rows = {"empty": [], "version 0": [0], "version 1": [1], "version 2": [2],
                    "two rows": [1, 2]}[meta]
            for v in rows:
                admin(f"INSERT INTO {s}.meta VALUES({v})")
        store = PostgresStore(PG_DSN, schema=schema)
        newer = meta in ("version 2", "two rows")
        if newer:
            with pytest.raises(RuntimeError, match="newer"):
                await store.list_threads()
        else:
            assert await store.list_threads() == []
            got = admin(f"SELECT schema_version FROM {s}.meta ORDER BY 1")
            assert got == ([(0,)] if meta == "version 0" else [(1,)])
        await store.aclose()
    finally:
        await drop_pg_schema(schema)


def _note(name, data):
    from stress_helpers import ROOT

    path = ROOT / "eval" / "results" / "faults.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    all_ = json.loads(path.read_text()) if path.exists() else {}
    all_[name] = data
    path.write_text(json.dumps(all_, indent=1))
