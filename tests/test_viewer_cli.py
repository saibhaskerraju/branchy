"""python -m branchy.viewer: choosing the store and the thread filter
(design 0005, §12, Step 11)."""

from __future__ import annotations

import pytest

from branchy import BranchingChat
from branchy.stores import SQLiteStore
from branchy.viewer.__main__ import ENV_VAR, prepare, redact

pytestmark = pytest.mark.anyio

PG_URL = "postgresql://u:secret@db.example:5432/app"


def usage_error(capsys, argv, environ=None) -> str:
    """The message of the usage error prepare() exits with."""
    with pytest.raises(SystemExit) as info:
        prepare(argv, environ or {})
    assert info.value.code == 2
    return capsys.readouterr().err


async def opened(argv, environ=None):
    args, store, target, providers = prepare(argv, environ or {})
    await store.aclose()
    return target, store, providers


# ------------------------------------------------------------ which store

async def test_store_wins_over_db_and_the_env(tmp_path):
    a, b, c = (str(tmp_path / n) for n in ("a.db", "b.db", "c.db"))
    target, store, _ = await opened(["--store", a, "--db", b], {ENV_VAR: c})
    assert target == a and isinstance(store, SQLiteStore)


async def test_db_is_an_alias_and_wins_over_the_env(tmp_path):
    b, c = str(tmp_path / "b.db"), str(tmp_path / "c.db")
    target, _, _ = await opened(["--db", b], {ENV_VAR: c})
    assert target == b


async def test_env_is_used_when_no_option_is_given(tmp_path):
    c = f"sqlite:///{tmp_path / 'c.db'}"
    target, store, _ = await opened([], {ENV_VAR: c})
    assert target == c and isinstance(store, SQLiteStore)


def test_no_store_is_a_usage_error(capsys):
    # the test runs in an empty directory: no .branchy/branchy.sqlite3 either
    err = usage_error(capsys, [], {ENV_VAR: ""})
    assert "no store given and no .branchy/branchy.sqlite3 here" in err


async def test_the_apps_default_file_is_found_in_the_current_directory(fake_llm):
    async with BranchingChat(model="openai/fake-model") as chat:
        await chat.add_message("hi", "hello")
    target, store, _ = await opened([])
    assert target == ".branchy/branchy.sqlite3" and isinstance(store, SQLiteStore)


def test_unsupported_url_is_a_usage_error(capsys):
    assert "unsupported store URL" in usage_error(capsys, ["--store", "mysql://x/y"])


def test_bad_thread_id_is_a_usage_error(capsys, tmp_path):
    err = usage_error(capsys, ["--store", str(tmp_path / "a.db"), "--thread", "<b>"])
    assert "thread_id" in err


# ------------------------------------------------------------ Postgres

def test_postgres_without_thread_is_a_usage_error(capsys):
    err = usage_error(capsys, ["--store", PG_URL])
    assert "the viewer on PostgresStore needs a thread filter: pass --thread ID" in err


def test_postgres_from_the_env_without_thread_is_a_usage_error(capsys):
    assert "--thread" in usage_error(capsys, [], {ENV_VAR: PG_URL})


async def test_postgres_with_thread_is_accepted():
    # no connection is made: the pool opens at the first query
    target, store, _ = await opened(["--store", PG_URL, "--thread", "t1"])
    assert type(store).__name__ == "PostgresStore" and target == PG_URL


def test_redact_hides_the_password():
    assert redact(PG_URL) == "postgresql://u:***@db.example:5432/app"
    assert redact("postgresql://db.example/app") == "postgresql://db.example/app"
    assert redact("/data/branchy.sqlite3") == "/data/branchy.sqlite3"


# ------------------------------------------------------------ the filter

async def test_thread_filter_limits_what_the_viewer_reads(tmp_path, fake_llm):
    path = tmp_path / ".branchy" / "branchy.sqlite3"  # the app's default file
    async with BranchingChat(model="openai/fake-model") as chat:
        await chat.add_message("How do I build an index in Postgres?", "CREATE INDEX.",
                               thread_id="a")
        await chat.add_message("Why is the sky blue?", "Rayleigh scattering.",
                               thread_id="b")
    args, store, _, (snapshot, version, load_thread) = prepare(
        ["--store", str(path), "--thread", "a"], {})
    try:
        assert [t["thread_id"] for t in (await snapshot())["trees"]] == ["a"]
        assert await version() == await store.fingerprint(["a"])
        assert await load_thread("b") is None and await load_thread("a") is not None
    finally:
        await store.aclose()

    args, store, _, (snapshot, _, _) = prepare(["--store", str(path)], {})
    try:  # SQLite without a filter shows every thread
        assert sorted(t["thread_id"] for t in (await snapshot())["trees"]) == ["a", "b"]
    finally:
        await store.aclose()
