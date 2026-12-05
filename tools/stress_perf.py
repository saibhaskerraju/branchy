"""Performance and scale (docs/test-plan.md, section 6). Dev-time only.

    python tools/stress_perf.py                    # everything (needs Postgres DSN for pg rows)
    python tools/stress_perf.py --only latency,throughput,viewer,memory
    python tools/stress_perf.py --memory-turns 100000

- route()/record() latency p50/p95/p99 at turn 1, 100, 1,000 and 5,000 of
  one thread (cold = first call after the process starts, then warm);
- throughput with K threads written in parallel (K = 1, 10, 100);
- viewer /api/tree time and size with 1,000 threads and one 5,000-turn thread;
- process memory (RSS) and the router memo size over many turns.

Text comes from the converted QReCC set (tools/build_eval_datasets.py).
Writes eval/results/perf.json. The LLM is replaced by a stub that fails at
once, so TENTATIVE checks cost nothing and the rules' placement is kept.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
RESULTS = ROOT / "eval" / "results"
PG_DSN = os.environ.get("BRANCHY_TEST_POSTGRES_DSN")


def stub_llm():
    import litellm

    async def fail(**kwargs):
        raise RuntimeError("no model in perf runs")
    litellm.acompletion = fail


def texts() -> list[tuple[str, str]]:
    convs = json.loads((ROOT / "eval/scenarios-real/qrecc/chains.json").read_text("utf-8"))
    return [(t["user"], t["assistant"]) for c in convs for t in c["turns"]]


def rss_mb() -> float:
    for line in open("/proc/self/status"):
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) / 1024
    return float("nan")


def pct(xs, p):
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(p / 100 * len(xs)))], 2)


def summary(ms: list[float]) -> dict:
    return {"n": len(ms), "p50_ms": pct(ms, 50), "p95_ms": pct(ms, 95), "p99_ms": pct(ms, 99),
            "max_ms": round(max(ms), 2)}


async def open_chat(kind, tmp, schema=None, max_size=10):
    from branchy import BranchingChat
    from branchy.stores import PostgresStore, SQLiteStore

    chat = BranchingChat(model="x/y", thread_id="perf")
    if kind == "postgres":
        chat.store = PostgresStore(PG_DSN, schema=schema or "pf_" + uuid.uuid4().hex[:10],
                                   max_size=max_size)
    else:
        chat.store = SQLiteStore(Path(tmp) / f"perf-{uuid.uuid4().hex[:6]}.sqlite3")
    return chat


async def close_chat(chat, kind):
    await chat.aclose()
    if kind == "postgres":
        import psycopg
        async with await psycopg.AsyncConnection.connect(PG_DSN, autocommit=True) as c:
            await c.execute(f'DROP SCHEMA IF EXISTS "{chat.store.schema}" CASCADE')


def build_thread(n: int, pool, router, thread="perf"):
    """A realistic n-turn thread: QReCC conversations one after another, each
    a topic (chain of turns)."""
    from branchy import ConversationTree

    tree = ConversationTree(tree_id=thread)
    parent = None
    for i in range(n):
        u, a = pool[i % len(pool)]
        if i % 7 == 0:
            parent = None
        uid = tree.add_message(u, a, parent_message_id=parent, user_message_id=f"p{i}")
        parent = tree.messages[uid].child_message_ids[0]
    tree.refresh_stickers(terms_of=router.terms_of)
    return tree


async def save_whole(store, tree):
    snap = tree.to_dict()
    await store.save_turn(tree.tree_id, {"seq": tree.seq, "active_root_id": tree.active_root_id},
                          snap["nodes"], snap["stickers"], expected_version=0)


async def latency(kind, tmp, pool) -> dict:
    out = {}
    held_out = pool[-400:]
    for n in (1, 100, 1000, 5000):
        chat = await open_chat(kind, tmp)
        try:
            tree = build_thread(n, pool, chat.router)
            await save_whole(chat.store, tree)
            route_ms, record_ms = [], []
            for i in range(40):
                q, a = held_out[i]
                t0 = time.perf_counter()
                turn = await chat.route(q, message_id=f"r{i}")
                route_ms.append((time.perf_counter() - t0) * 1000)
                if i < 15:
                    t0 = time.perf_counter()
                    await chat.record(turn, a)
                    record_ms.append((time.perf_counter() - t0) * 1000)
            out[str(n)] = {"route_cold_ms": round(route_ms[0], 1),
                           "route": summary(route_ms[1:]), "record": summary(record_ms)}
            print(kind, n, out[str(n)])
        finally:
            await close_chat(chat, kind)
    return out


async def throughput(kind, tmp, pool, turns_per_thread=20) -> dict:
    out = {}
    for k in (1, 10, 100):
        chat = await open_chat(kind, tmp, max_size=10)
        try:
            async def one(t):
                for j in range(turns_per_thread):
                    u, a = pool[(t * 31 + j) % len(pool)]
                    await chat.add_message(u, a, thread_id=f"k{t}")
            await chat.add_message("warm up", "ok", thread_id="warm")
            t0 = time.perf_counter()
            await asyncio.gather(*(one(t) for t in range(k)))
            secs = time.perf_counter() - t0
            total = k * turns_per_thread
            out[str(k)] = {"threads": k, "turns": total, "seconds": round(secs, 2),
                           "turns_per_second": round(total / secs, 1)}
            print(kind, "K =", k, out[str(k)])
        finally:
            await close_chat(chat, kind)
    return out


async def viewer(kind, tmp, pool) -> dict:
    from branchy.viewer.core import ViewerCore

    out = {}
    chat = await open_chat(kind, tmp)
    try:
        ids = []
        for t in range(1000):
            tree = build_thread(10, pool[t * 10 % len(pool):] + pool, chat.router, f"v{t}")
            await save_whole(chat.store, tree)
            ids.append(f"v{t}")
        app_threads = ids if kind == "postgres" else None
        from branchy.viewer.providers import store_providers
        snap, version, load = store_providers(chat.store, app_threads, hint="")
        core = ViewerCore(snap, version_provider=version, thread_provider=load)
        ms = []
        for _ in range(5):
            t0 = time.perf_counter()
            status, headers, body = await core.handle("GET", "/api/tree")
            ms.append((time.perf_counter() - t0) * 1000)
        t0 = time.perf_counter()
        status304, _, _ = await core.handle("GET", "/api/tree", headers["etag"])
        poll_ms = (time.perf_counter() - t0) * 1000
        out["1000 threads x 10 turns"] = {"api_tree": summary(ms), "bytes": len(body),
                                          "unchanged_poll_ms": round(poll_ms, 1),
                                          "unchanged_status": status304}
        big = build_thread(5000, pool, chat.router, "big")
        await save_whole(chat.store, big)
        snap, version, load = store_providers(chat.store, ["big"], hint="")
        core = ViewerCore(snap, version_provider=version, thread_provider=load)
        ms = []
        for _ in range(5):
            t0 = time.perf_counter()
            status, headers, body = await core.handle("GET", "/api/tree")
            ms.append((time.perf_counter() - t0) * 1000)
        out["one 5000-turn thread"] = {"api_tree": summary(ms), "bytes": len(body)}
        print(kind, "viewer", out)
    finally:
        await close_chat(chat, kind)
    return out


async def memory(kind, tmp, pool, total: int, per_thread: int = 50) -> dict:
    chat = await open_chat(kind, tmp)
    samples = []
    try:
        threads = total // per_thread
        done = 0
        sem = asyncio.Semaphore(16)
        t0 = time.perf_counter()

        async def one(t):
            nonlocal done
            async with sem:
                for j in range(per_thread):
                    u, a = pool[(t * 13 + j) % len(pool)]
                    await chat.add_message(u, a, thread_id=f"m{t}")
                    done += 1
                    if done % 5000 == 0:
                        samples.append({"turns": done, "rss_mb": round(rss_mb(), 1),
                                        "memo_entries": len(chat.router._features) + len(chat.router._terms),
                                        "seconds": round(time.perf_counter() - t0, 1)})
                        print("memory", samples[-1], flush=True)
        await asyncio.gather(*(one(t) for t in range(threads)))
    finally:
        await close_chat(chat, kind)
    first = samples[len(samples) // 4] if samples else None
    return {"turns": total, "threads": total // per_thread, "samples": samples,
            "rss_growth_after_first_quarter_mb":
                round(samples[-1]["rss_mb"] - first["rss_mb"], 1) if first else None,
            "memo_limit": 2 * chat.router._features.size}


async def main_async(args) -> dict:
    import tempfile

    stub_llm()
    pool = texts()
    tmp = tempfile.mkdtemp()
    kinds = ["sqlite"] + (["postgres"] if PG_DSN else [])
    path = RESULTS / "perf.json"
    res = json.loads(path.read_text()) if path.exists() else {}
    only = args.only.split(",")
    for kind in kinds:
        r = res.setdefault(kind, {})
        if "latency" in only:
            r["latency"] = await latency(kind, tmp, pool)
        if "throughput" in only:
            r["throughput"] = await throughput(kind, tmp, pool)
        if "viewer" in only:
            r["viewer"] = await viewer(kind, tmp, pool)
        RESULTS.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(res, indent=1))
    if "memory" in only:
        res["memory_sqlite"] = await memory("sqlite", tmp, pool, args.memory_turns)
        path.write_text(json.dumps(res, indent=1))
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="latency,throughput,viewer,memory")
    ap.add_argument("--memory-turns", type=int, default=100_000)
    args = ap.parse_args()
    asyncio.run(main_async(args))
    print("wrote eval/results/perf.json")


if __name__ == "__main__":
    main()
