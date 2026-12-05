"""Build the real-conversation eval sets (dev-time; nothing here is shipped).

    python tools/build_eval_datasets.py                 # download (pinned) and convert
    python tools/build_eval_datasets.py --sample 500    # conversations per dataset (default)
    python tools/build_eval_datasets.py --only qrecc,oasst2

Every source is downloaded at a pinned revision and checked against a pinned
sha256, cached in tools/.cache/, and converted into the eval scenario format
(eval/README.md) under eval/scenarios-real/<dataset>/<set>.json. The generated
files are git-ignored: no third-party text is committed.

No dataset labels branchy's actions directly. Each converter turns a human
annotation into a `gold` parent (a proxy), described per dataset below and in
REPORT.md. Turn fields beyond the base format:

  accept   other turn ids that are also a right parent
  ignore   true: the turn is added to the tree but not scored
  tags     labels for slicing the results (e.g. "needs_context")

Datasets (docs/test-plan.md, section 1; default selection):

  topiocqa  McGill-NLP/TopiOCQA dev split, CC BY-NC-SA 4.0. Gold: every turn
            continues the previous one (topic changes are drill-downs).
            Sets: chains, interleaved (blocks of 4), detours (random blocks).
  qrecc     QReCC test split (HF mirror svakulenk0/qrecc), CC BY-SA 3.0. Gold:
            every turn continues the previous one; turns whose question
            differs from its context-free rewrite are tagged needs_context.
            Sets: chains, interleaved, detours.
  multiwoz  MultiWOZ 2.2 test split. Gold from the annotated active domain:
            same domain = continue, unseen domain = NEW, earlier domain =
            return to its last turn. Turns with no active domain are ignored.
  oasst2    OpenAssistant oasst2 ready trees, English. Gold: the real
            parent_id. Several follow-ups to one answer are natural forks.
            Sets: trees (random), forky (trees with at least one fork).
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import random
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "tools" / ".cache"
OUT = ROOT / "eval" / "scenarios-real"
sys.path.insert(0, str(ROOT / "tools"))

import build_topiocqa_eval as topi  # noqa: E402

SEED = 20261204
NO_ANSWER = "I couldn't find an answer to that."

# (url, cache path, sha256): every download is pinned by revision and hash
SOURCES = {
    "qrecc": [(
        "https://huggingface.co/datasets/svakulenk0/qrecc/resolve/"
        "433e142816781b4cb97022bc2bd245e138a82140/qrecc-test.json",
        "qrecc/qrecc-test.json",
        "f7e4f9171329fa6e746fcc660f43ec1903f7505d7a1aa262665f56ccf34aee46")],
    "multiwoz": [(
        "https://raw.githubusercontent.com/budzianowski/multiwoz/"
        f"fe0c8e65cfcd8462bd33c86e35f21addc84ca82b/data/MultiWOZ_2.2/test/{name}",
        f"multiwoz/{name}", sha)
        for name, sha in (
            ("dialogues_001.json",
             "d6f43876cf130fdb2dfa8f96bc056b0995354137f02122e004925d01264ed386"),
            ("dialogues_002.json",
             "89af95d8f596a448e733d59b31be78f1dd1632eddd99d5cb298a3fcb1ac9d185"))],
    "oasst2": [(
        "https://huggingface.co/datasets/OpenAssistant/oasst2/resolve/"
        "179dd21fc55192153d94adb0e0ce8f69e222bf75/2023-11-05_oasst2_ready.trees.jsonl.gz",
        "oasst2/trees.jsonl.gz",
        "7a886a16ccfc1173c4f00a6897523e3c95b2785a86ee44a18a98f4f2807ee29b")],
}


def fetch(dataset: str, refresh: bool = False) -> list[Path]:
    paths = []
    for url, rel, sha in SOURCES[dataset]:
        dest = CACHE / rel
        if refresh or not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            print(f"download {url}")
            req = urllib.request.Request(url, headers={"User-Agent": "branchy-eval-build"})
            with urllib.request.urlopen(req, timeout=600) as r:
                dest.write_bytes(r.read())
        digest = hashlib.sha256(dest.read_bytes()).hexdigest()
        if digest != sha:
            raise SystemExit(f"{dest}: sha256 {digest} does not match the pinned {sha}")
        paths.append(dest)
    return paths


# ------------------------------------------------------------ generic transforms

def pair_up(convs: list[dict], rng: random.Random) -> list[tuple[dict, dict]]:
    pool = list(convs)
    rng.shuffle(pool)
    return [(pool[i], pool[i + 1]) for i in range(0, len(pool) - 1, 2)]


def interleave(a: dict, b: dict, blocks, prefix: str) -> dict:
    """Two chain conversations (gold = previous turn) interleaved in blocks;
    blocks() gives the next block length. The first turn of each is NEW, the
    first turn of every later block returns to that side's last turn."""
    sides = {"a": a["turns"], "b": b["turns"]}
    cursor = {"a": 0, "b": 0}
    last = {"a": "NEW", "b": "NEW"}
    turns = []
    while cursor["a"] < len(sides["a"]) or cursor["b"] < len(sides["b"]):
        for side in ("a", "b"):
            n = blocks()
            for t in sides[side][cursor[side]:cursor[side] + n]:
                tid = f"{side}-{t['id']}"
                out = {**t, "id": tid, "gold": last[side]}
                if "accept" in t:
                    out["accept"] = [f"{side}-{x}" for x in t["accept"]]
                turns.append(out)
                last[side] = tid
            cursor[side] += n
    return {"id": f"{prefix}:{a['id']}x{b['id']}",
            "note": f"{a['id']} (a) and {b['id']} (b) interleaved", "turns": turns}


def interleaved_sets(chains: list[dict], rng: random.Random, name: str) -> dict:
    pairs = pair_up(chains, rng)
    fixed = [interleave(a, b, lambda: 4, f"{name}-il") for a, b in pairs]
    detour_rng = random.Random(rng.random())
    detours = [interleave(a, b, lambda: detour_rng.choice([1, 2, 3, 4, 5, 6, 8]),
                          f"{name}-dt") for a, b in pairs]
    return {"interleaved": fixed, "detours": detours}


def sample(items: list, n: int, rng: random.Random) -> list:
    return items if len(items) <= n else rng.sample(items, n)


# ------------------------------------------------------------ TopiOCQA

def build_topiocqa(n: int, rng: random.Random) -> dict:
    convs = topi.load(topi.fetch("valid", False))
    convs = dict(sample(sorted(convs.items()), n, rng))
    chains = topi.chains(convs, "valid")
    for conv, rows in zip(chains, convs.values()):
        first = rows[0]["Topic"]
        seen = set()
        for i, (t, row) in enumerate(zip(conv["turns"], rows)):
            tags = []
            if row["Topic"] != first:
                tags.append("drift")
            if i and row["Topic"] != rows[i - 1]["Topic"]:
                tags.append("topic_return" if row["Topic"] in seen else "topic_shift")
            seen.add(row["Topic"])
            if tags:
                t["tags"] = tags
    sets = {"chains": chains}
    # the bundled interleaving (same pairing as eval/scenarios-topiocqa) plus detours
    sets["interleaved"] = topi.interleaved(convs, "valid")
    pool = list(chains)
    detour_rng = random.Random(rng.random())
    pairs = []
    while len(pool) >= 2:  # partners with no shared topic, as the bundled set
        a = pool.pop(0)
        ta = {x for x in a["note"].split(": ", 1)[1].split(" > ")}
        idx = next((i for i, b in enumerate(pool)
                    if ta.isdisjoint(b["note"].split(": ", 1)[1].split(" > "))), None)
        if idx is not None:
            pairs.append((a, pool.pop(idx)))
    sets["detours"] = [interleave(a, b, lambda: detour_rng.choice([1, 2, 3, 4, 5, 6, 8]),
                                  "topiocqa-dt") for a, b in pairs]
    return sets


# ------------------------------------------------------------ QReCC

def build_qrecc(n: int, rng: random.Random) -> dict:
    rows = json.loads(fetch("qrecc")[0].read_text("utf-8"))
    by_conv: dict[int, list[dict]] = {}
    for r in rows:
        by_conv.setdefault(r["Conversation_no"], []).append(r)
    eligible = [(no, sorted(rs, key=lambda r: r["Turn_no"])) for no, rs in
                sorted(by_conv.items()) if len(rs) >= 3]
    chains = []
    for no, rs in sample(eligible, n, rng):
        turns, prev = [], "NEW"
        for r in rs:
            tid = f"t{r['Turn_no']}"
            t = {"id": tid, "gold": prev, "user": r["Question"].strip(),
                 "assistant": (r["Answer"] or "").strip() or NO_ANSWER}
            if prev != "NEW" and r["Question"].strip().lower() != r["Rewrite"].strip().lower():
                t["tags"] = ["needs_context"]
            turns.append(t)
            prev = tid
        chains.append({"id": f"qrecc-{no}",
                       "note": f"QReCC test conversation {no} ({rs[0]['Conversation_source']})",
                       "turns": turns})
    chains.sort(key=lambda c: int(c["id"].split("-")[1]))
    return {"chains": chains, **interleaved_sets(chains, rng, "qrecc")}


# ------------------------------------------------------------ MultiWOZ 2.2

def build_multiwoz(n: int, rng: random.Random) -> dict:
    dialogues = []
    for p in fetch("multiwoz"):
        dialogues.extend(json.loads(p.read_text("utf-8")))
    dialogues.sort(key=lambda d: d["dialogue_id"])
    out = []
    for dl in sample(dialogues, n, rng):
        turns = []
        current = None              # the domain the conversation is in
        last_of: dict[str, str] = {}  # domain -> its latest turn id
        utts = dl["turns"]
        for i, t in enumerate(utts):
            if t["speaker"] != "USER":
                continue
            reply = utts[i + 1]["utterance"] if i + 1 < len(utts) else "Goodbye."
            tid = f"t{len(turns) + 1}"
            active = [f["service"] for f in t["frames"]
                      if f["state"]["active_intent"] != "NONE"]
            prev = turns[-1]["id"] if turns else "NEW"
            turn = {"id": tid, "user": t["utterance"].strip(), "assistant": reply.strip()}
            tags = []
            if len(active) > 1:
                tags.append("multi_domain")
            if not active or (current in active):
                # no domain ("thanks, bye") or the same domain: continues
                turn["gold"] = prev
                if not active:
                    turn["ignore"] = True
                    tags.append("no_domain")
                domain = current
            else:
                domain = active[0]
                if domain in last_of:
                    turn["gold"] = last_of[domain]
                    tags.append("domain_return")
                elif current is None and not turns:
                    turn["gold"] = "NEW"
                else:
                    turn["gold"] = "NEW"
                    tags.append("new_domain")
                    if domain == "taxi":  # a taxi links places named earlier
                        turn["accept"] = [prev] if prev != "NEW" else []
                        tags.append("taxi")
            if turn.get("accept") == []:
                del turn["accept"]
            if tags:
                turn["tags"] = tags
            turns.append(turn)
            if domain is not None:
                last_of[domain] = tid
                current = domain
            elif turns and current is not None:
                last_of[current] = tid
        if turns and turns[0]["gold"] != "NEW":
            turns[0]["gold"] = "NEW"
        if len(turns) >= 2:
            out.append({"id": f"multiwoz-{dl['dialogue_id'].split('.')[0]}",
                        "note": f"MultiWOZ 2.2 test {dl['dialogue_id']}: "
                                f"{', '.join(dl['services'])}",
                        "turns": turns})
    return {"domains": out}


# ------------------------------------------------------------ oasst2

def _oasst_turns(prompt: dict) -> list[dict]:
    """One conversation from an oasst2 tree. Each user message keeps one
    assistant reply: the one with the most user follow-ups (best rank on a
    tie), so real forks are kept. Follow-ups under other replies are dropped."""
    flat = []  # (created, user node, reply node, parent user node)

    def rank(a):
        r = a.get("rank")
        return 99 if r in (None, "None") else int(r)

    def walk(user, parent_user):
        replies = [a for a in user.get("replies", []) if a["role"] == "assistant"]
        if not replies:
            return
        best = min(replies, key=lambda a: (-sum(c["role"] == "prompter"
                                                for c in a.get("replies", [])), rank(a)))
        flat.append((user["created_date"], user, best, parent_user))
        for c in best.get("replies", []):
            if c["role"] == "prompter" and c.get("lang", "en") == "en":
                walk(c, user)

    walk(prompt, None)
    flat.sort(key=lambda x: x[0])
    ids = {u["message_id"]: f"t{i + 1}" for i, (_, u, _, _) in enumerate(flat)}
    turns = []
    for _, u, a, p in flat:
        turns.append({"id": ids[u["message_id"]],
                      "gold": "NEW" if p is None else ids[p["message_id"]],
                      "user": u["text"].strip(), "assistant": a["text"].strip()})
    return turns


def build_oasst2(n: int, rng: random.Random) -> dict:
    convs = []
    with gzip.open(fetch("oasst2")[0], "rt", encoding="utf-8") as f:
        for line in f:
            tree = json.loads(line)
            p = tree["prompt"]
            if p.get("lang") != "en" or tree.get("tree_state") != "ready_for_export":
                continue
            turns = _oasst_turns(p)
            if len(turns) >= 2:
                convs.append({"id": f"oasst2-{tree['message_tree_id'][:8]}",
                              "note": f"oasst2 tree {tree['message_tree_id']}",
                              "turns": turns})
    convs.sort(key=lambda c: c["id"])

    def forks(c):
        golds = [t["gold"] for t in c["turns"] if t["gold"] != "NEW"]
        return len(golds) - len(set(golds))

    trees = sample(convs, n, random.Random(rng.random()))
    forky = sample([c for c in convs if forks(c) > 0], n, random.Random(rng.random()))
    print(f"  oasst2: {len(convs)} English trees with >= 2 turns, "
          f"{sum(forks(c) > 0 for c in convs)} with a fork")
    return {"trees": trees, "forky": forky}


BUILDERS = {"topiocqa": build_topiocqa, "qrecc": build_qrecc,
            "multiwoz": build_multiwoz, "oasst2": build_oasst2}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", type=int, default=500, help="conversations per dataset")
    ap.add_argument("--seed", type=int, default=SEED)
    ap.add_argument("--only", default=",".join(BUILDERS))
    args = ap.parse_args()
    for name in args.only.split(","):
        rng = random.Random(f"{args.seed}:{name}")
        sets = BUILDERS[name](args.sample, rng)
        d = OUT / name
        d.mkdir(parents=True, exist_ok=True)
        for set_name, convs in sets.items():
            path = d / f"{set_name}.json"
            path.write_text(json.dumps(convs, indent=1, ensure_ascii=False) + "\n", "utf-8")
            turns = [t for c in convs for t in c["turns"]]
            print(f"{path.relative_to(ROOT)}: {len(convs)} conversations, {len(turns)} turns, "
                  f"{sum(t['gold'] == 'NEW' for t in turns)} NEW, "
                  f"{sum(bool(t.get('ignore')) for t in turns)} ignored")


if __name__ == "__main__":
    main()
