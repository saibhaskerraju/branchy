"""Concurrency (docs/test-plan.md, section 4).

- N asyncio tasks x M OS processes writing to the SAME thread on Postgres
  (and SQLite): stored turns == turns submitted, no duplicates, the tree is
  well formed, and record() raises StoreConflict only after 5 conflicting
  save attempts. How often that happens is written to eval/results/.
- M processes starting at once on an empty Postgres schema: the tables are
  created once, every process works.
"""

from __future__ import annotations

import asyncio
import json
import multiprocessing as mp
import time
import uuid
from collections import Counter

import pytest

from stress_helpers import PG_DSN, PROMPTS, ROOT, check_snapshot, drop_pg_schema

RESULTS = ROOT / "eval" / "results"
CTX = mp.get_context("spawn")


def _worker(args) -> dict:
    """One OS process: `tasks` asyncio tasks, each adding `turns` turns to the
    same thread. Counts conflicting save attempts per message."""
    kind, where, thread, w, tasks, turns, barrier = args
    import litellm

    async def no_llm(**kwargs):  # TENTATIVE checks fail fast: rules' placement kept
        raise RuntimeError("no model in this test")

    litellm.acompletion = no_llm
    from branchy import BranchingChat, StoreConflict
    from branchy.stores import PostgresStore, SQLiteStore

    async def main():
        chat = BranchingChat(model="x/y", thread_id=thread)
        chat.store = (PostgresStore(PG_DSN, schema=where, max_size=tasks) if kind == "postgres"
                      else SQLiteStore(where))
        conflicts: Counter = Counter()
        real_save = chat.store.save_turn

        async def counting_save(thread_id, meta, nodes, stickers, *, expected_version):
            try:
                return await real_save(thread_id, meta, nodes, stickers,
                                       expected_version=expected_version)
            except StoreConflict:
                conflicts[nodes[0]["message_id"]] += 1
                raise

        chat.store.save_turn = counting_save
        gave_up, gave_up_attempts, errors, retries = [], [], [], 0

        async def task(k):
            nonlocal retries
            for j in range(turns):
                mid = f"w{w}-k{k}-j{j}"
                prompt = f"{PROMPTS[(w + k + j) % len(PROMPTS)]} ({mid})"
                turn = await chat.route(prompt, message_id=mid)
                for _ in range(50):  # record() again is safe: retry until stored
                    try:
                        await chat.record(turn, f"answer {mid}")
                        break
                    except StoreConflict:
                        gave_up.append(mid)
                        gave_up_attempts.append(conflicts[mid])
                        retries += 1
                    except Exception as exc:  # anything else is a failure
                        errors.append(f"{mid}: {type(exc).__name__}: {exc}")
                        return

        barrier.wait()
        t0 = time.perf_counter()
        await asyncio.gather(*(task(k) for k in range(tasks)))
        secs = time.perf_counter() - t0
        await chat.aclose()
        return {"submitted": tasks * turns, "gave_up": len(gave_up),
                "gave_up_attempts": gave_up_attempts, "errors": errors,
                "conflicts": sum(conflicts.values()), "seconds": secs}

    return asyncio.run(main())


def _run_pool(kind, where, thread, procs, tasks, turns):
    with CTX.Manager() as m:
        barrier = m.Barrier(procs)
        with CTX.Pool(procs) as pool:
            return pool.map(_worker, [(kind, where, thread, w, tasks, turns, barrier)
                                      for w in range(procs)])


async def _load(kind, where, thread):
    from branchy.stores import PostgresStore, SQLiteStore

    store = PostgresStore(PG_DSN, schema=where) if kind == "postgres" else SQLiteStore(where)
    try:
        return await store.load(thread)
    finally:
        await store.aclose()


def _record(name, data):
    RESULTS.mkdir(parents=True, exist_ok=True)
    path = RESULTS / "concurrency.json"
    all_ = json.loads(path.read_text()) if path.exists() else {}
    all_[name] = data
    path.write_text(json.dumps(all_, indent=1))


@pytest.mark.parametrize("kind,procs,tasks,turns", [
    ("postgres", 2, 2, 10),
    ("postgres", 4, 4, 5),
    ("postgres", 8, 8, 3),
    ("sqlite", 2, 4, 5),
    ("sqlite", 4, 4, 5),
])
def test_many_writers_on_one_thread(kind, procs, tasks, turns, tmp_path):
    if kind == "postgres" and not PG_DSN:
        pytest.skip("needs Postgres")
    where = (f"cc_{uuid.uuid4().hex[:10]}" if kind == "postgres"
             else str(tmp_path / "shared.sqlite3"))
    thread = "hot"

    try:
        out = _run_pool(kind, where, thread, procs, tasks, turns)
        snap = asyncio.run(_load(kind, where, thread))
    finally:
        if kind == "postgres":
            asyncio.run(drop_pg_schema(where))
    errors = [e for o in out for e in o["errors"]]
    assert not errors, errors[:5]
    submitted = sum(o["submitted"] for o in out)
    facts = check_snapshot(snap, thread)
    assert facts["turns"] == submitted                       # none lost
    assert len(set(facts["users"])) == submitted             # no duplicates
    expected = {f"w{w}-k{k}-j{j}" for w in range(procs) for k in range(tasks)
                for j in range(turns)}
    assert set(facts["users"]) == expected
    attempts = [a for o in out for a in o["gave_up_attempts"]]
    assert all(a % 5 == 0 and a >= 5 for a in attempts), attempts  # only after 5 conflicts
    conflicts = sum(o["conflicts"] for o in out)
    _record(f"{kind} {procs}x{tasks}x{turns}", {
        "processes": procs, "tasks_per_process": tasks, "turns_per_task": turns,
        "turns": submitted, "conflicting_save_attempts": conflicts,
        "conflicts_per_turn": round(conflicts / submitted, 2),
        "record_raised_store_conflict": len(attempts),
        "record_raised_share": round(len(attempts) / submitted, 4),
        # timed inside the workers, after the start barrier (process start-up excluded)
        "seconds": round(max(o["seconds"] for o in out), 1),
        "turns_per_second": round(submitted / max(o["seconds"] for o in out), 1)})


def _starter(args):
    where, i, barrier, kind = args
    from branchy.stores import PostgresStore, SQLiteStore

    async def main():
        store = (PostgresStore(PG_DSN, schema=where, max_size=2) if kind == "postgres"
                 else SQLiteStore(where))
        barrier.wait()
        node = {"message_id": f"u{i}", "content": "hi", "node_type": "user",
                "parent_message_id": None, "child_message_ids": [], "created_seq": 1,
                "created_at": "", "tentative": False, "routing": None}
        await store.save_turn(f"t{i}", {"seq": 1, "active_root_id": f"u{i}"}, [node], [],
                              expected_version=0)
        await store.aclose()
        return "ok"

    try:
        return asyncio.run(main())
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"


@pytest.mark.skipif(not PG_DSN, reason="needs Postgres")
def test_processes_starting_together_on_an_empty_database():
    schema = f"cs_{uuid.uuid4().hex[:10]}"
    procs = 8
    try:
        with CTX.Manager() as m:
            barrier = m.Barrier(procs)
            with CTX.Pool(procs) as pool:
                out = pool.map(_starter, [(schema, i, barrier, "postgres")
                                          for i in range(procs)])
        assert out == ["ok"] * procs, out
        import psycopg

        with psycopg.connect(PG_DSN) as c:
            rows = c.execute(f'SELECT schema_version FROM "{schema}".meta').fetchall()
            tables = c.execute("SELECT count(*) FROM information_schema.tables "
                               "WHERE table_schema=%s", (schema,)).fetchone()[0]
            trees = c.execute(f'SELECT count(*) FROM "{schema}".trees').fetchone()[0]
        assert rows == [(1,)] and tables == 4 and trees == procs
    finally:
        asyncio.run(drop_pg_schema(schema))


def test_processes_starting_together_on_a_fresh_sqlite_file(tmp_path):
    """BUG-5 (fixed): the switch to WAL is retried while the file is locked."""
    procs, failures = 4, []
    for trial in range(10):
        path = str(tmp_path / f"fresh{trial}.sqlite3")
        with CTX.Manager() as m:
            barrier = m.Barrier(procs)
            with CTX.Pool(procs) as pool:
                out = pool.map(_starter, [(path, i, barrier, "sqlite") for i in range(procs)])
        failures += [o for o in out if o != "ok"]
    assert not failures, f"{len(failures)} of {10 * procs} first saves failed: {failures[0]}"
