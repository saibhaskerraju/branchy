from __future__ import annotations

import os
import uuid

import pytest

from branchy import ConversationTree, ThreadRouter


class Script:
    """Feed (user, canned assistant reply) turns through the router and the
    tree, the same way BranchingChat does, without an LLM or a store."""

    def __init__(self, router: ThreadRouter | None = None) -> None:
        self.router = router or ThreadRouter()
        self.tree = ConversationTree()
        self.users: list[str] = []       # user message ids, in order
        self.assistants: list[str] = []  # their replies
        self.decisions = []

    def say(self, user: str, assistant: str, **kwargs):
        decision = self.router.route(self.tree, user, **kwargs)
        uid = self.tree.add_message(
            user, assistant,
            parent_message_id=decision.target_message_id,
            tentative=decision.tentative,
            routing=decision.model_dump(),
        )
        self.users.append(uid)
        self.assistants.append(self.tree.messages[uid].child_message_ids[0])
        self.decisions.append(decision)
        return decision

    def A(self, n: int) -> str:
        """Assistant message of turn n (1-based)."""
        return self.assistants[n - 1]

    def U(self, n: int) -> str:
        return self.users[n - 1]

    def parent_of_turn(self, n: int):
        return self.tree.messages[self.U(n)].parent_message_id


@pytest.fixture(scope="session")
def router() -> ThreadRouter:
    return ThreadRouter()


@pytest.fixture
def script(router) -> Script:
    return Script(router)


class FakeLLM:
    """Stands in for litellm.acompletion: replies come from `replies` (or a
    stub), routing checks get `judge_answer`. Every call is recorded. `delay`
    (seconds) makes each call sleep first, to test timeouts."""

    def __init__(self) -> None:
        self.delay = 0.0
        self.replies: dict[str, str] = {}
        self.judge_answer = ""  # "" = unparseable -> the rules' decision stays
        self.reply_calls: list[list[dict]] = []
        self.judge_calls: list[list[dict]] = []

    def __call__(self, **kwargs):
        from types import SimpleNamespace

        from branchy.router.judge import SYSTEM_PROMPT

        messages = kwargs["messages"]
        if messages[0]["content"] == SYSTEM_PROMPT:
            self.judge_calls.append(messages)
            text = self.judge_answer
        else:
            self.reply_calls.append(messages)
            user = messages[-1]["content"]
            text = self.replies.get(user, f"(stub) {user}")
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])

    async def acompletion(self, **kwargs):
        import asyncio

        response = self(**kwargs)  # recorded before the delay
        if self.delay:
            await asyncio.sleep(self.delay)
        return response

    def histories(self) -> list[list[dict]]:
        """The history each reply call got (system prompt and new message removed)."""
        return [m[1:-1] for m in self.reply_calls]


@pytest.fixture
def fake_llm(monkeypatch) -> FakeLLM:
    import litellm

    fake = FakeLLM()
    monkeypatch.setattr(litellm, "acompletion", fake.acompletion)
    return fake


@pytest.fixture(autouse=True)
def _own_working_dir(tmp_path, monkeypatch):
    """BranchingChat keeps SQLite in .branchy/branchy.sqlite3 under the
    working directory, so every test runs in its own."""
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def anyio_backend():
    """Async tests run on asyncio only (branchy does not support trio)."""
    return "asyncio"


# ------------------------------------------------------------ stores

PG_DSN = os.environ.get("BRANCHY_TEST_POSTGRES_DSN")
# Postgres joins every store fixture when a test database is given
STORE_KINDS = ["sqlite"] + (["postgres"] if PG_DSN else [])
# the schema BranchingChat(postgres_url=...) always uses
CHAT_SCHEMA = "branchy"


def pytest_sessionstart(session):
    """With BRANCHY_TEST_POSTGRES_DSN set, stop at once when Postgres is not
    reachable, instead of every Postgres test waiting 30 s for the pool."""
    if not PG_DSN:
        return
    import psycopg

    try:
        psycopg.connect(PG_DSN, connect_timeout=5).close()
    except Exception as exc:
        pytest.exit(f"BRANCHY_TEST_POSTGRES_DSN is set but Postgres is not reachable "
                    f"({exc.__class__.__name__}: {str(exc).strip()}). Start it "
                    "(docker compose up -d postgres) or unset the variable "
                    "(make test-no-postgres).", returncode=1)


def fresh_pg_schema() -> str:
    return "t_" + uuid.uuid4().hex[:16]


async def drop_pg_schema(schema: str) -> None:
    import psycopg

    async with await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True) as conn:
        await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


async def open_test_store(kind: str, tmp_path):
    """(store, cleanup coroutine function) for one test."""
    from branchy.stores import SQLiteStore

    if kind == "sqlite":
        store = SQLiteStore(tmp_path / "s.db")
    else:
        from branchy.stores import PostgresStore

        store = PostgresStore(PG_DSN, schema=fresh_pg_schema(), max_size=4)

    async def cleanup():
        await store.aclose()
        if kind == "postgres":
            await drop_pg_schema(store.schema)

    return store, cleanup


async def open_test_chat(kind: str, **kwargs):
    """(BranchingChat, cleanup) on SQLite (in the test's working directory)
    or on Postgres, in the fixed "branchy" schema, dropped before and after."""
    from branchy import BranchingChat

    if kind == "postgres":
        await drop_pg_schema(CHAT_SCHEMA)
        chat = BranchingChat(postgres_url=PG_DSN, **kwargs)
    else:
        chat = BranchingChat(**kwargs)

    async def cleanup():
        await chat.aclose()
        if kind == "postgres":
            await drop_pg_schema(CHAT_SCHEMA)

    return chat, cleanup
