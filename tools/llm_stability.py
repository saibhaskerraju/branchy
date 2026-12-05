"""Stability with the real LLM (rules + LLM check), through BranchingChat.

    python tools/llm_stability.py                 # every part
    python tools/llm_stability.py --only traffic,replies

Needs LLM_MODEL / LLM_API_KEY / LLM_API_BASE (a litellm model string, e.g.
openai/<model> for an OpenAI-compatible endpoint) and, for the Postgres rows,
BRANCHY_TEST_POSTGRES_DSN. Text comes from the converted real sets
(tools/build_eval_datasets.py). Nothing is stubbed except where a part says
so. Each check is pass/fail; numbers go to eval/results/llm-stability.json.

Parts:
  traffic   real conversations through route() + record() on each store,
            16 threads at once: every turn stored once, every tree well
            formed, no exception; LLM check count, failures, latency.
  replies   add_message() with the model writing every reply (the full
            product path): no exception, non-empty replies, all stored.
  hot       4 processes x 3 tasks writing to ONE thread with real LLM checks
            between route() and record(): none lost or duplicated.
  faults    wrong key, unreachable endpoint, a timeout shorter than the
            call: route() keeps the rules'
            placement and never raises; add_message() raises and stores
            nothing (no reply can be written).
  burst     200 route() calls at once, each needing an LLM check.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import multiprocessing as mp
import os
import random
import sys
import tempfile
import time
import uuid
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests" / "stress"))
RESULTS = ROOT / "eval" / "results"
OUT = RESULTS / "llm-stability.json"
PG_DSN = os.environ.get("BRANCHY_TEST_POSTGRES_DSN")
KINDS = ["sqlite"] + (["postgres"] if PG_DSN else [])
CHECKS: list[dict] = []


def check(name: str, ok: bool, detail="") -> bool:
    CHECKS.append({"check": name, "pass": bool(ok), "detail": detail})
    print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail else ""), flush=True)
    return ok


def llm_env(**over) -> dict:
    env = {"model": os.environ["LLM_MODEL"], "api_key": os.environ.get("LLM_API_KEY"),
           "api_base": os.environ.get("LLM_API_BASE") or None}
    env.update(over)
    return env


def pct(xs, p):
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(p / 100 * len(xs)))]) if xs else None


def open_chat(kind: str, tmp: Path, schema: str | None = None, **over):
    from branchy import BranchingChat
    from branchy.stores import PostgresStore, SQLiteStore

    chat = BranchingChat(**llm_env(**over))
    if kind == "postgres":
        chat.store = PostgresStore(PG_DSN, schema=schema or "ls_" + uuid.uuid4().hex[:10],
                                   max_size=8)
    else:
        chat.store = SQLiteStore(tmp / f"ls-{uuid.uuid4().hex[:6]}.sqlite3")
    return chat


async def close_chat(chat, kind: str) -> None:
    await chat.aclose()
    if kind == "postgres":
        from stress_helpers import drop_pg_schema
        await drop_pg_schema(chat.store.schema)


def sample(name: str, n: int, seed: int = 7) -> list[dict]:
    convs = json.loads((ROOT / "eval/scenarios-real" / f"{name}.json").read_text("utf-8"))
    return random.Random(seed).sample(convs, min(n, len(convs)))


def summarise_turns(turns) -> dict:
    reviewed = [t for t in turns if t.decision.llm is not None]
    errors = Counter((t.decision.llm.error or "").split(":")[0]
                     for t in reviewed if t.decision.llm.error)
    lat = [t.decision.llm.latency_ms for t in reviewed if t.decision.llm.latency_ms is not None]
    return {"turns": len(turns), "checked_by_llm": len(reviewed),
            "decided_by_llm": sum(t.decision.decided_by == "llm" for t in turns),
            "check_errors": dict(errors),
            "check_latency_ms": {"p50": pct(lat, 50), "p95": pct(lat, 95),
                                 "p99": pct(lat, 99), "max": max(lat) if lat else None},
            "stale": sum(bool(t.decision.stale) for t in turns)}


# ------------------------------------------------------------ traffic

async def traffic(kind: str, tmp: Path) -> dict:
    from stress_helpers import check_snapshot

    convs = (sample("qrecc/interleaved", 60) + sample("multiwoz/domains", 40)
             + sample("topiocqa/detours", 20) + sample("oasst2/trees", 40))
    chat = open_chat(kind, tmp)
    sem = asyncio.Semaphore(16)
    routed, recorded, errors, route_ms = [], [], [], {"firm": [], "tentative": []}

    async def one(conv):
        async with sem:
            tid = "c-" + conv["id"].replace("/", "-")[:100]
            for t in conv["turns"]:
                try:
                    t0 = time.perf_counter()
                    turn = await chat.route(t["user"], thread_id=tid,
                                            message_id=t["id"].replace("/", "-")[:120])
                    ms = (time.perf_counter() - t0) * 1000
                    route_ms["tentative" if turn.decision.tentative else "firm"].append(ms)
                    routed.append(turn)
                    recorded.append(await chat.record(turn, t["assistant"]))
                except Exception as exc:
                    errors.append(f"{tid}/{t['id']}: {type(exc).__name__}: {exc}"[:300])
            return tid, len(conv["turns"])

    t0 = time.perf_counter()
    try:
        threads = await asyncio.gather(*(one(c) for c in convs))
        secs = time.perf_counter() - t0
        bad_trees, stored = [], 0
        for tid, n in threads:
            try:
                facts = check_snapshot(await chat.store.load(tid), tid)
                stored += facts["turns"]
                if facts["turns"] != n or len(set(facts["users"])) != n:
                    bad_trees.append(f"{tid}: {facts['turns']} stored of {n}")
            except AssertionError as exc:
                bad_trees.append(f"{tid}: {exc}"[:200])
    finally:
        await close_chat(chat, kind)
    submitted = sum(n for _, n in threads)
    s = summarise_turns(routed)
    s.update(conversations=len(convs), submitted=submitted, stored=stored,
             seconds=round(secs, 1), turns_per_second=round(submitted / secs, 1),
             route_ms_firm={"p50": pct(route_ms["firm"], 50), "p95": pct(route_ms["firm"], 95)},
             route_ms_tentative={"p50": pct(route_ms["tentative"], 50),
                                 "p95": pct(route_ms["tentative"], 95),
                                 "max": pct(route_ms["tentative"], 100)},
             exceptions=errors[:10], bad_trees=bad_trees[:10])
    check(f"traffic/{kind}: no exception in {submitted} route()+record()", not errors,
          errors[:2])
    check(f"traffic/{kind}: every turn stored exactly once, every tree well formed",
          stored == submitted and not bad_trees, f"{stored}/{submitted}; {bad_trees[:2]}")
    check(f"traffic/{kind}: the LLM checked every TENTATIVE turn",
          s["checked_by_llm"] == sum(t.decision.tentative for t in routed),
          f"{s['checked_by_llm']} checks")
    fail_share = sum(s["check_errors"].values()) / max(1, s["checked_by_llm"])
    check(f"traffic/{kind}: LLM check failures under 1%", fail_share < 0.01,
          f"{s['check_errors']}")
    return s


# ------------------------------------------------------------ replies

async def replies(tmp: Path) -> dict:
    from stress_helpers import check_snapshot

    convs = sample("qrecc/interleaved", 10, seed=11) + sample("multiwoz/domains", 5, seed=11)
    chat = open_chat("sqlite", tmp)
    sem = asyncio.Semaphore(5)
    turns, errors, ms = [], [], []

    async def one(conv):
        async with sem:
            tid = "r-" + conv["id"].replace("/", "-")[:100]
            for t in conv["turns"][:6]:
                try:
                    t0 = time.perf_counter()
                    turn = await chat.add_message(t["user"], thread_id=tid)
                    ms.append((time.perf_counter() - t0) * 1000)
                    turns.append(turn)
                except Exception as exc:
                    errors.append(f"{tid}: {type(exc).__name__}: {exc}"[:300])
            return tid

    try:
        tids = await asyncio.gather(*(one(c) for c in convs))
        stored = 0
        for tid in tids:
            stored += check_snapshot(await chat.store.load(tid), tid)["turns"]
    finally:
        await close_chat(chat, "sqlite")
    s = summarise_turns(turns)
    s.update(submitted=sum(min(6, len(c["turns"])) for c in convs), stored=stored,
             empty_replies=sum(not (t.answer or "").strip() for t in turns),
             add_message_ms={"p50": pct(ms, 50), "p95": pct(ms, 95), "max": pct(ms, 100)},
             exceptions=errors[:10])
    check(f"replies: {s['submitted']} add_message() calls with real replies, no exception",
          not errors, errors[:2])
    check("replies: every reply non-empty and stored",
          s["empty_replies"] == 0 and stored == s["submitted"],
          f"{stored}/{s['submitted']} stored, {s['empty_replies']} empty")
    return s


# ------------------------------------------------------------ hot thread

HOT_SEED = [("How do I build an index in Postgres?", "Use CREATE INDEX."),
            ("What is the capital of France?", "Paris.")]
HOT_PROMPTS = ["can we use that in python", "and how do I drop it", "is it fast",
               "what about the other one", "can we use fastapi in that",
               "does that work on windows"]


def _hot_worker(args) -> dict:
    kind, where, w, tasks, turns, barrier, env = args
    os.environ.update(env)
    from branchy import BranchingChat, StoreConflict
    from branchy.stores import PostgresStore, SQLiteStore

    async def main():
        chat = BranchingChat(**llm_env())
        chat.store = (PostgresStore(PG_DSN, schema=where, max_size=tasks) if kind == "postgres"
                      else SQLiteStore(where))
        out = {"stale": 0, "gave_up": 0, "errors": [], "checked": 0}

        async def task(k):
            for j in range(turns):
                mid = f"w{w}-k{k}-j{j}"
                try:
                    turn = await chat.route(f"{HOT_PROMPTS[(w + k + j) % 6]} ({mid})",
                                            thread_id="hot", message_id=mid)
                    out["checked"] += turn.decision.llm is not None
                    for _ in range(20):
                        try:
                            saved = await chat.record(turn, f"answer {mid}")
                            out["stale"] += bool(saved.decision.stale)
                            break
                        except StoreConflict:
                            out["gave_up"] += 1
                except Exception as exc:
                    out["errors"].append(f"{mid}: {type(exc).__name__}: {exc}"[:200])

        barrier.wait()
        await asyncio.gather(*(task(k) for k in range(tasks)))
        await chat.aclose()
        return out

    return asyncio.run(main())


async def hot(kind: str, tmp: Path) -> dict:
    from stress_helpers import check_snapshot, drop_pg_schema

    procs, tasks, turns = 4, 3, 4
    where = ("lh_" + uuid.uuid4().hex[:10]) if kind == "postgres" else str(tmp / "hot.sqlite3")
    chat = open_chat(kind, tmp, schema=where if kind == "postgres" else None)
    if kind == "sqlite":
        from branchy.stores import SQLiteStore
        chat.store = SQLiteStore(where)
    for u, a in HOT_SEED:
        await chat.add_message(u, a, thread_id="hot")
    await chat.aclose()
    env = {k: v for k, v in os.environ.items() if k.startswith(("LLM_", "BRANCHY_"))}
    ctx = mp.get_context("spawn")
    t0 = time.perf_counter()
    with ctx.Manager() as m:
        barrier = m.Barrier(procs)
        with ctx.Pool(procs) as pool:
            out = pool.map(_hot_worker, [(kind, where, w, tasks, turns, barrier, env)
                                         for w in range(procs)])
    secs = time.perf_counter() - t0
    from branchy.stores import PostgresStore, SQLiteStore
    store = PostgresStore(PG_DSN, schema=where) if kind == "postgres" else SQLiteStore(where)
    try:
        facts = check_snapshot(await store.load("hot"), "hot")
    finally:
        await store.aclose()
        if kind == "postgres":
            await drop_pg_schema(where)
    submitted = procs * tasks * turns
    errors = [e for o in out for e in o["errors"]]
    expected = {f"w{w}-k{k}-j{j}" for w in range(procs) for k in range(tasks)
                for j in range(turns)}
    got = set(facts["users"]) - {u for u in facts["users"] if not u.startswith("w")}
    s = {"writers": procs * tasks, "turns": submitted, "seconds": round(secs, 1),
         "llm_checks": sum(o["checked"] for o in out),
         "stale_saves": sum(o["stale"] for o in out),
         "record_raised_store_conflict": sum(o["gave_up"] for o in out), "errors": errors[:5]}
    check(f"hot/{kind}: {procs * tasks} writers on one thread with LLM checks, no exception",
          not errors, errors[:2])
    check(f"hot/{kind}: all {submitted} turns stored once, tree well formed",
          got == expected and facts["turns"] == submitted + len(HOT_SEED),
          f"{len(got)}/{submitted}")
    return s


# ------------------------------------------------------------ faults

async def faults(tmp: Path) -> dict:
    import branchy.chat
    from stress_helpers import check_snapshot

    cases = {
        "wrong API key": {"api_key": "sk-wrong-" + uuid.uuid4().hex},
        "unreachable endpoint": {"api_base": "http://127.0.0.1:9/v1"},
        "timeout shorter than the call": {},
    }
    out = {}
    for name, over in cases.items():
        chat = open_chat("sqlite", tmp, **over)
        old = branchy.chat.JUDGE_TIMEOUT_S
        if name.startswith("timeout"):
            branchy.chat.JUDGE_TIMEOUT_S = 0.05
        try:
            await chat.record(await chat.route("who are you", thread_id="f"),
                              "I am an assistant.")
            rules = chat.router.route(
                __import__("branchy").ConversationTree.from_dict(await chat.store.load("f")),
                "can we use fastapi in that")
            t0 = time.perf_counter()
            turn = await chat.route("can we use fastapi in that", thread_id="f")
            secs = time.perf_counter() - t0
            d = turn.decision
            kept = (d.decided_by == "rules" and d.target_message_id == rules.target_message_id
                    and d.llm is not None and bool(d.llm.error))
            reply_error = None
            if not name.startswith("timeout"):
                try:
                    await chat.add_message("what else should I know?", thread_id="f")
                except Exception as exc:
                    reply_error = type(exc).__name__
            facts = check_snapshot(await chat.store.load("f"), "f")
            out[name] = {"check_error": (d.llm.error or "")[:120] if d.llm else None,
                         "route_seconds": round(secs, 2), "add_message_error": reply_error,
                         "turns_stored": facts["turns"]}
            check(f"faults/{name}: route() returns the rules' placement, error recorded",
                  rules.tentative and kept, out[name]["check_error"])
            if not name.startswith("timeout"):
                check(f"faults/{name}: add_message() raises and stores nothing",
                      reply_error is not None and facts["turns"] == 1,
                      f"{reply_error}; {facts['turns']} turn(s) stored")
        finally:
            branchy.chat.JUDGE_TIMEOUT_S = old
            await close_chat(chat, "sqlite")
    return out


# ------------------------------------------------------------ burst

async def burst(tmp: Path, n: int = 200) -> dict:
    chat = open_chat("sqlite", tmp)
    try:
        for i in range(n):
            await chat.record(await chat.route("who are you", thread_id=f"b{i}"),
                              "I am an assistant.")
        t0 = time.perf_counter()
        res = await asyncio.gather(*(chat.route("can we use fastapi in that", thread_id=f"b{i}")
                                     for i in range(n)), return_exceptions=True)
        secs = time.perf_counter() - t0
    finally:
        await close_chat(chat, "sqlite")
    exc = [r for r in res if isinstance(r, BaseException)]
    turns = [r for r in res if not isinstance(r, BaseException)]
    s = summarise_turns(turns)
    s.update(calls=n, seconds=round(secs, 1), exceptions=[repr(e)[:200] for e in exc[:5]])
    check(f"burst: {n} route() calls at once all return", not exc, s["exceptions"][:2])
    check(f"burst: every call reached the LLM check", s["checked_by_llm"] == n,
          f"{s['checked_by_llm']}/{n}")
    return s


# ------------------------------------------------------------ main

async def main_async(only: list[str]) -> dict:
    tmp = Path(tempfile.mkdtemp())
    res: dict = json.loads(OUT.read_text()) if OUT.exists() else {}
    res["model"] = os.environ["LLM_MODEL"]
    parts = {
        "traffic": lambda: {k: traffic(k, tmp) for k in KINDS},
        "replies": lambda: replies(tmp),
        "hot": lambda: {k: hot(k, tmp) for k in KINDS},
        "faults": lambda: faults(tmp),
        "burst": lambda: burst(tmp),
    }
    for name in only:
        made = parts[name]()
        if isinstance(made, dict):
            res[name] = {k: await v for k, v in made.items()}
        else:
            res[name] = await made
        res.setdefault("checks", {})[name] = [c for c in CHECKS
                                              if c["check"].startswith(name)]
        RESULTS.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps(res, indent=1, default=str))
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="traffic,replies,hot,faults,burst")
    args = ap.parse_args()
    asyncio.run(main_async(args.only.split(",")))
    failed = [c for c in CHECKS if not c["pass"]]
    print(f"\n{len(CHECKS) - len(failed)} passed, {len(failed)} failed; "
          f"wrote {OUT.relative_to(ROOT)}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
