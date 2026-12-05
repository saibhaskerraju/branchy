"""Shared helpers for the stress suite (docs/test-plan.md, sections 3-6).

Every test under tests/stress/ is marked `stress` and skipped by a plain
`pytest`; run them with `make stress` (pytest -m stress tests/stress).
Postgres tests use BRANCHY_TEST_POSTGRES_DSN, as the rest of the suite.

Tests for bugs found by this suite name them BUG-n (see REPORT.md). All
nine are fixed; a known bug added later is marked xfail(strict=True) with
its id, so the suite fails as soon as it is fixed and the marker comes off.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

import os

PG_DSN = os.environ.get("BRANCHY_TEST_POSTGRES_DSN")
STORE_KINDS = ["sqlite"] + (["postgres"] if PG_DSN else [])


async def drop_pg_schema(schema: str) -> None:
    import psycopg

    async with await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True) as conn:
        await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')

ROOT = Path(__file__).resolve().parents[2]
REAL = ROOT / "eval" / "scenarios-real"
MODEL = "openai/fake-model"

# real sentences (QReCC / TopiOCQA style) for tests that need prompts but no dataset
PROMPTS = [
    "What is a physician's assistant?",
    "What are the educational requirements required to become one?",
    "What does it cost?",
    "How do I build an index in Postgres?",
    "And a partial index?",
    "when will the new dunkirk film be released on dvd",
    "can you mention a few members of the cast?",
    "Give me a vegan pasta sauce recipe",
    "How many gunicorn workers should the Flask container run?",
    "Should the Docker base image be alpine instead of slim?",
    "Who won the 2014 world cup?",
    "why?",
    "tell me more",
    "Back to the index question: does it lock the table?",
    "What is the recipe for chilean empanadas?",
    "convert those in metrics, please.",
]
ANSWERS = [
    "Physician assistants are licensed to diagnose and treat illness.",
    "A bachelor's degree, then a two-year accredited PA programme.",
    "Use CREATE INDEX on the column; CONCURRENTLY avoids locking writes.",
    "Fry onions and garlic, add tomatoes, simmer, finish with basil.",
    "Start with 2 x CPU cores + 1 workers.",
]


def new_id(prefix: str = "x") -> str:
    return f"{prefix}{uuid.uuid4().hex[:12]}"


async def make_chat(kind: str, tmp_path, *, schema: str | None = None, max_size: int = 4,
                    **kwargs):
    """(BranchingChat, cleanup) on SQLite (a file in tmp_path) or Postgres (its
    own schema). The store is swapped in before first use, so no I/O happens
    on the default one."""
    from branchy import BranchingChat
    from branchy.stores import PostgresStore, SQLiteStore

    chat = BranchingChat(model=MODEL, **kwargs)
    if kind == "postgres":
        schema = schema or new_id("st_")
        chat.store = PostgresStore(PG_DSN, schema=schema, max_size=max_size)
    else:
        chat.store = SQLiteStore(tmp_path / "stress.sqlite3")

    async def cleanup():
        await chat.aclose()
        if kind == "postgres":
            await drop_pg_schema(schema)

    return chat, cleanup


def check_snapshot(snap: dict | None, thread_id: str) -> dict:
    """Assert the stored thread is a well-formed tree; return facts about it.

    - every parent exists, user nodes hang under assistants (or are roots),
      every user node has exactly one assistant reply, no cycles;
    - child lists match parent links; created_seq unique, seq is the max;
    - version == number of turns (one save per turn, +1 each);
    - each turn's routing target is its parent; topic_id is the root of
      its parent's topic; stickers only for existing topics.
    """
    if snap is None:
        return {"turns": 0, "users": []}
    assert snap["thread_id"] == snap["tree_id"] == thread_id
    nodes = {n["message_id"]: n for n in snap["nodes"]}
    assert len(nodes) == len(snap["nodes"]), "duplicate message ids"
    users = [n for n in snap["nodes"] if n["node_type"] == "user"]
    for n in snap["nodes"]:
        p = n["parent_message_id"]
        if n["node_type"] == "assistant":
            assert p in nodes and nodes[p]["node_type"] == "user", n
        elif p is not None:
            assert p in nodes and nodes[p]["node_type"] == "assistant", n
        kids = sorted(c["message_id"] for c in snap["nodes"] if c["parent_message_id"] == n["message_id"])
        assert sorted(n["child_message_ids"]) == kids
    for u in users:
        replies = [c for c in u["child_message_ids"] if nodes[c]["node_type"] == "assistant"]
        assert len(replies) == 1, f"user {u['message_id']} has {len(replies)} replies"
    roots = {}
    for n in snap["nodes"]:  # no cycles; root of each node
        seen, cur = set(), n
        while cur["parent_message_id"] is not None:
            assert cur["message_id"] not in seen, "cycle"
            seen.add(cur["message_id"])
            cur = nodes[cur["parent_message_id"]]
        roots[n["message_id"]] = cur["message_id"]
    seqs = [n["created_seq"] for n in snap["nodes"]]
    assert len(set(seqs)) == len(seqs), "created_seq repeats"
    assert snap["seq"] == (max(seqs) if seqs else 0)
    assert snap["version"] == len(users), (snap["version"], len(users))
    for u in users:
        r = u.get("routing")
        if r is None:
            continue
        assert r["target_message_id"] == u["parent_message_id"]
        if u["parent_message_id"] is not None:
            assert r.get("topic_id") == roots[u["parent_message_id"]]
    root_ids = {u["message_id"] for u in users if u["parent_message_id"] is None}
    assert {s["root_id"] for s in snap["stickers"]} <= root_ids
    return {"turns": len(users), "users": [u["message_id"] for u in users],
            "nodes": nodes, "roots": root_ids}


def real_set(name: str) -> list[dict]:
    path = REAL / f"{name}.json"
    if not path.exists():
        pytest.skip(f"{path.relative_to(ROOT)} missing: run python tools/build_eval_datasets.py")
    return json.loads(path.read_text("utf-8"))
