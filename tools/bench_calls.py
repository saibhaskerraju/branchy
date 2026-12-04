"""Time the per-call CPU work that design 0005 adds when there is no tree cache.

    uv run python tools/bench_calls.py            # 50, 120 and 500 messages
    uv run python tools/bench_calls.py --sizes 50 1000 --repeat 50

0.4.0 keeps one ConversationTree in memory, so a call only routes. Design 0005
keeps nothing in memory, so every call also rebuilds the tree from the stored
snapshot, and every record() also rebuilds the topic stickers on a fresh tree.
This script measures those steps separately, on threads built by routing the
bundled eval conversations one after another (repeated until the size is
reached):

    json        json.loads(json.dumps(snapshot)): the parse a store load does
    from_dict   ConversationTree.from_dict(snapshot)
    route       router.route(tree, prompt) on the rebuilt tree (warm router memo)
    stickers    tree.add_message(...) + tree.refresh_stickers() on a fresh tree

"route call" = json + from_dict + route; "record call" = json + from_dict +
stickers. "0.4.0 route" is router.route on a tree kept in memory, for
comparison. Times are wall-clock milliseconds on one thread (median and p95).

The design's trigger to revisit a cache is more than 50 ms per call at 500
messages, measured on 0.5.0. Dev-time only; not part of the package.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from branchy import ConversationTree, ThreadRouter  # noqa: E402

SCENARIOS = ["handwritten.json", "live.json", "reference-and-rare-term.json",
             "affirmation.json"]


def turns() -> list[tuple[str, str]]:
    """Every (user, assistant) pair of the bundled scenarios, in file order."""
    out = []
    for name in SCENARIOS:
        for conv in json.loads((ROOT / "eval" / "scenarios" / name).read_text("utf-8")):
            out.extend((t["user"], t["assistant"]) for t in conv["turns"])
    return out


def build(router: ThreadRouter, n_messages: int) -> ConversationTree:
    """A thread of n_messages (user + assistant) placed by the router."""
    pairs = turns()
    tree = ConversationTree(tree_id="bench")
    i = 0
    while len(tree.messages) < n_messages:
        user, assistant = pairs[i % len(pairs)]
        d = router.route(tree, user)
        tree.add_message(user=user, assistant=assistant,
                         parent_message_id=d.target_message_id,
                         tentative=d.tentative, routing=d.model_dump())
        i += 1
    return tree


def timed(fn, repeat: int) -> list[float]:
    out = []
    for _ in range(repeat):
        t0 = time.perf_counter()
        fn()
        out.append((time.perf_counter() - t0) * 1000)
    return out


def summary(ms: list[float]) -> str:
    p95 = sorted(ms)[max(0, int(len(ms) * 0.95) - 1)]
    return f"{statistics.median(ms):7.2f} {p95:7.2f}"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sizes", type=int, nargs="+", default=[50, 120, 500])
    ap.add_argument("--repeat", type=int, default=30)
    args = ap.parse_args()

    router = ThreadRouter()
    pairs = turns()
    prompt, answer = pairs[len(pairs) // 2]

    cols = ["json", "from_dict", "route", "stickers", "route call", "record call",
            "0.4.0 route"]
    print(f"{'messages':>8}  " + "  ".join(f"{c:>15}" for c in cols))
    print(f"{'':>8}  " + "  ".join(f"{'median     p95':>15}" for _ in cols))
    for size in args.sizes:
        tree = build(router, size)
        snap = tree.to_dict()
        text = json.dumps(snap)
        rebuilt = ConversationTree.from_dict(snap)
        router.route(rebuilt, prompt)  # warm the router memo, as a server would be

        def do_json():
            json.loads(text)

        def do_from_dict():
            ConversationTree.from_dict(snap)

        def do_route():
            router.route(rebuilt, prompt)

        def do_stickers():
            t = ConversationTree.from_dict(snap)  # fresh tree: cold term cache
            t.add_message(user=prompt, assistant=answer, parent_message_id=None)
            t.refresh_stickers()

        def route_call():
            t = ConversationTree.from_dict(json.loads(text))
            router.route(t, prompt)

        def record_call():
            t = ConversationTree.from_dict(json.loads(text))
            t.add_message(user=prompt, assistant=answer, parent_message_id=None)
            t.refresh_stickers()

        def old_route():
            router.route(tree, prompt)

        fns = [do_json, do_from_dict, do_route, do_stickers, route_call,
               record_call, old_route]
        # stickers alone includes from_dict; the column shows add + refresh only
        res = {f: timed(f, args.repeat) for f in fns}
        base = statistics.median(res[do_from_dict])
        sticker_only = [max(0.0, x - base) for x in res[do_stickers]]
        rows = [res[do_json], res[do_from_dict], res[do_route], sticker_only,
                res[route_call], res[record_call], res[old_route]]
        print(f"{len(tree.messages):>8}  " + "  ".join(f"{summary(r):>15}" for r in rows))


if __name__ == "__main__":
    main()
