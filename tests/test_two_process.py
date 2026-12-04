"""Two processes on one store (design 0005, Step 10).

A child process routes a turn, the parent then routes and records a turn on
the same parent, and only then does the child record. The child's record()
must see the newer version, keep its target, re-apply the action (CONTINUE
becomes FORK) and store each message once. Runs on a SQLite file, and on
Postgres when BRANCHY_TEST_POSTGRES_DSN is set."""

from __future__ import annotations

import asyncio
import multiprocessing

import pytest

from conftest import PG_DSN, drop_pg_schema, fresh_pg_schema

pytestmark = pytest.mark.anyio

MODEL = "openai/fake-model"
SEED = ("How do I deploy a Flask app with Docker?",
        "Write a Dockerfile using the python:3.12-slim base image, install the "
        "requirements, run gunicorn. Then docker build and docker run the container.")
CHILD = "How many gunicorn workers should the Flask container run?"
PARENT = "Should the Docker base image be alpine instead of slim?"
TIMEOUT = 60


def _open(spec):
    """A store from a picklable spec: ("sqlite", path) or ("postgres", schema)."""
    from branchy.stores import PostgresStore, SQLiteStore

    kind, arg = spec
    if kind == "sqlite":
        return SQLiteStore(arg)
    return PostgresStore(PG_DSN, schema=arg, max_size=2)


def _worker(spec, cmd_q, out_q) -> None:
    """Child process: route CHILD, send the Turn, wait for 'record', record it."""
    import litellm

    async def no_llm(**kwargs):
        raise AssertionError("FIRM turns never call the model")

    litellm.acompletion = no_llm

    from branchy import BranchingChat

    async def main() -> None:
        store = _open(spec)
        async with BranchingChat(model=MODEL, store=store, thread_id="t") as chat:
            turn = await chat.route(CHILD, message_id="child")
            out_q.put(("routed", turn.model_dump(mode="json")))
            assert cmd_q.get(timeout=TIMEOUT) == "record"
            saved = await chat.record(turn, "Add a HEALTHCHECK line.")
            out_q.put(("recorded", saved.model_dump(mode="json")))
        await store.aclose()

    try:
        asyncio.run(main())
    except BaseException as exc:  # report it, so the parent fails with the reason
        out_q.put(("error", repr(exc)))
        raise


async def _get(q):
    item = await asyncio.to_thread(q.get, True, TIMEOUT)
    if item[0] == "error":
        pytest.fail(f"child process failed: {item[1]}")
    return item[1]


@pytest.fixture(params=["sqlite"] + (["postgres"] if PG_DSN else []))
async def spec(request, tmp_path):
    if request.param == "sqlite":
        yield ("sqlite", str(tmp_path / "s.db"))
    else:
        schema = fresh_pg_schema()
        yield ("postgres", schema)
        await drop_pg_schema(schema)


async def test_two_processes_record_on_one_parent(spec, fake_llm):
    from branchy import BranchingChat, Turn

    store = _open(spec)
    try:
        async with BranchingChat(model=MODEL, store=store, thread_id="t") as chat:
            await chat.add_message(*SEED, message_id="u1")
            a1 = await chat.message_id("A1")

            ctx = multiprocessing.get_context("spawn")
            cmd_q, out_q = ctx.Queue(), ctx.Queue()
            child = ctx.Process(target=_worker, args=(spec, cmd_q, out_q))
            child.start()
            finished = False
            try:
                routed = Turn.model_validate(await _get(out_q))
                # guard: this only tests a re-apply if both turns are FIRM
                # CONTINUEs on A1, so a router change fails here, not below
                assert (routed.decision.action, routed.decision.confidence) == \
                    ("CONTINUE", "FIRM")
                assert routed.decision.target_message_id == a1

                mine = await chat.route(PARENT, message_id="parent")
                assert (mine.decision.action, mine.decision.confidence) == \
                    ("CONTINUE", "FIRM")
                assert mine.decision.target_message_id == a1
                await chat.record(mine, "Slim is usually safer.")

                cmd_q.put("record")
                saved = Turn.model_validate(await _get(out_q))
                finished = True
            finally:
                # a failed assert leaves the child waiting for "record"
                child.join(TIMEOUT if finished else 1)
                if child.is_alive():
                    child.kill()
            assert child.exitcode == 0

            d = saved.decision
            assert d.target_message_id == a1
            assert d.stale and d.action == "FORK" and d.reclassified_from == "CONTINUE"
            assert (d.base_version, d.saved_version) == (1, 3)

            snap = await store.load("t")
            ids = [n["message_id"] for n in snap["nodes"]]
            assert len(ids) == len(set(ids)) == 6
            users = {n["message_id"]: n for n in snap["nodes"]
                     if n["message_id"] in ("child", "parent")}
            assert set(users) == {"child", "parent"}
            assert all(n["parent_message_id"] == a1 for n in users.values())
    finally:
        await store.aclose()
