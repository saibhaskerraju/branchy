"""Differential test (docs/test-plan.md, section 4): replay the converted
datasets into SQLite and Postgres through BranchingChat (route + record,
branchy's own placements, as in production) and require identical
snapshots. This also justifies measuring routing quality on one store.

Assistant ids are random uuid4s and timestamps differ, so snapshots are
compared after replacing every assistant id by "<user id>/reply" and
dropping created_at. Everything else must match byte for byte: tree shape,
contents, every routing record (scores, gates, candidates), stickers,
versions.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from stress_helpers import PG_DSN, check_snapshot, make_chat, real_set

pytestmark = pytest.mark.anyio

SETS = ["topiocqa/chains", "qrecc/chains", "multiwoz/domains", "oasst2/trees", "oasst2/forky"]
PARALLEL = 12


def first_difference(x, y, path="") -> str | None:
    """The path and values of the first field that differs, for the message."""
    if type(x) is not type(y):
        return f"{path}: {x!r:.200} != {y!r:.200}"
    if isinstance(x, dict):
        for k in sorted(set(x) | set(y)):
            d = first_difference(x.get(k), y.get(k), f"{path}.{k}")
            if d:
                return d
    elif isinstance(x, list):
        if len(x) != len(y):
            return f"{path}: length {len(x)} != {len(y)}"
        for i, (p, q) in enumerate(zip(x, y)):
            d = first_difference(p, q, f"{path}[{i}]")
            if d:
                return d
    elif x != y:
        return f"{path}: {x!r:.300} != {y!r:.300}"
    return None


def normalise(snap: dict) -> str:
    alias = {n["message_id"]: f"{n['parent_message_id']}/reply"
             for n in snap["nodes"] if n["node_type"] == "assistant"}
    nodes = []
    for n in snap["nodes"]:
        n = {k: v for k, v in n.items() if k != "created_at"}
        llm = (n.get("routing") or {}).get("llm")
        if llm and "latency_ms" in llm:  # wall-clock time of the check, not stored data
            n["routing"] = {**n["routing"], "llm": {**llm, "latency_ms": None}}
        nodes.append(n)
    # neither store orders stickers (no ORDER BY; harmless: loaded by root_id)
    stickers = sorted(snap["stickers"], key=lambda st: st["root_id"])
    text = json.dumps({**snap, "nodes": nodes, "stickers": stickers}, sort_keys=True,
                      ensure_ascii=False)
    for a, b in alias.items():
        text = text.replace(a, b)
    return text


async def replay(chat, convs) -> dict:
    sem = asyncio.Semaphore(PARALLEL)

    async def one(conv):
        async with sem:
            tid = conv["id"]
            for t in conv["turns"]:
                turn = await chat.route(t["user"], thread_id=tid, message_id=t["id"])
                await chat.record(turn, t["assistant"])
            return tid, await chat.store.load(tid)

    return dict(await asyncio.gather(*(one(c) for c in convs)))


@pytest.mark.skipif(not PG_DSN, reason="needs Postgres")
@pytest.mark.parametrize("name", SETS)
async def test_sqlite_and_postgres_store_identical_trees(name, tmp_path, fake_llm):
    convs = real_set(name)
    nul = sum("\x00" in t["user"] + t["assistant"] for c in convs for t in c["turns"])
    assert nul == 0, "dataset text has NUL characters (refused by every store)"
    lite, c1 = await make_chat("sqlite", tmp_path)
    pg, c2 = await make_chat("postgres", tmp_path, max_size=PARALLEL)
    try:
        a, b = await asyncio.gather(replay(lite, convs), replay(pg, convs))
        assert a.keys() == b.keys()
        diffs = [tid for tid in a if normalise(a[tid]) != normalise(b[tid])]
        assert not diffs, (f"{len(diffs)} of {len(a)} threads differ, e.g. {diffs[:3]}; first: "
                           + str(first_difference(json.loads(normalise(a[diffs[0]])),
                                                  json.loads(normalise(b[diffs[0]])))))
        for tid, snap in a.items():
            facts = check_snapshot(snap, tid)
            assert facts["turns"] == len(next(c for c in convs if c["id"] == tid)["turns"])
    finally:
        await c1()
        await c2()
