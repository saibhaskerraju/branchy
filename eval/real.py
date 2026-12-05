"""Routing quality on the real-conversation sets (docs/test-plan.md, section 2).

    python tools/build_eval_datasets.py      # once: download and convert
    python eval/real.py                      # every set, rules only
    python eval/real.py --sets qrecc/chains --boot 200
    python eval/real.py --llm                # + the LLM check on TENTATIVE turns

--llm uses LLM_MODEL / LLM_API_KEY / LLM_API_BASE, the product's own client
and timeout (BranchingChat's LiteLLMClient, JUDGE_TIMEOUT_S), and writes
eval/results/real-llm.json. Answers are cached in eval/results/llm-cache.json
(git-ignored), so a rerun is offline. A failed first attempt is counted as a
failure the product would have had (it keeps the rules' placement); the
harness then retries up to 3 times so the accuracy reflects the model.

Two modes per set:

  teacher-forced  each turn is routed on the gold tree (single-step accuracy,
                  as eval/run.py);
  free-running    each turn is routed on the tree branchy itself built, so
                  mistakes compound (how a deployment behaves).

Gold action of a turn: the action the gold parent implies on the gold tree
(NEW, CONTINUE = the active leaf, FORK = an answer that already has a
reply, SWITCH = any other branch's leaf), from the router's own _classify.

Writes eval/results/real.json (metrics with 95% cluster-bootstrap intervals,
resampling conversations) and eval/results/audit/<dataset>-<set>.md (100
random teacher-forced disagreements, for the hand audit). Both git-ignored.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import random
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from branchy import ConversationTree, ThreadRouter  # noqa: E402
from branchy.router.router import derive_state  # noqa: E402

DATA = ROOT / "eval" / "scenarios-real"
RESULTS = ROOT / "eval" / "results"
ACTIONS = ["CONTINUE", "SWITCH", "FORK", "NEW"]
DETOUR_BUCKETS = [("1", 1, 1), ("2", 2, 2), ("3-5", 3, 5), ("6+", 6, 10**9)]
SEED = 20261204


def detour_bucket(d: int) -> str | None:
    for name, lo, hi in DETOUR_BUCKETS:
        if lo <= d <= hi:
            return name
    return None


# ------------------------------------------------------------ routing

def route_conversation(conv: dict, router: ThreadRouter, mode: str) -> list[dict]:
    """One record per turn. mode: 'tf' (gold tree) or 'free' (own tree)."""
    return asyncio.run(route_conversation_async(conv, router, mode))


async def route_conversation_async(conv: dict, router: ThreadRouter, mode: str,
                                   review=None) -> list[dict]:
    """route_conversation; review(tree, text, decision) -> (decision, info), if
    given, is the LLM check of each decision (TENTATIVE ones only)."""
    tree = ConversationTree(tree_id="eval")
    gold_tree = ConversationTree(tree_id="gold") if mode == "free" else tree
    reply_of: dict[str, str] = {}       # turn id -> assistant id in tree
    gold_reply_of: dict[str, str] = {}  # turn id -> assistant id in gold_tree
    turn_of: dict[str, str] = {}        # assistant id in tree -> turn id
    index: dict[str, int] = {}
    decay = router.config.activity_decay
    out = []
    for i, turn in enumerate(conv["turns"]):
        gold = turn["gold"]
        gparent_gold_tree = None if gold == "NEW" else gold_reply_of[gold]
        gold_action = ThreadRouter._classify(
            gold_tree, gparent_gold_tree, derive_state(gold_tree, decay))
        gold_parent = None if gold == "NEW" else reply_of[gold]
        accept = {reply_of[a] for a in turn.get("accept", [])}
        d = rules = router.route(tree, turn["user"])
        llm = None
        if review is not None:
            d, llm = await review(tree, turn["user"], rules)
        pred = d.target_message_id
        exact = pred == gold_parent
        accepted = not exact and pred is not None and pred in accept
        ok = exact or accepted
        loss = None
        if gold_parent is not None:
            path = ({n.message_id for n in tree.get_path_to_root(pred)} if pred else set())
            loss = gold_parent not in path and not accepted
        out.append({
            "conv": conv["id"], "turn": turn["id"], "i": i,
            "gold": gold, "pred": "NEW" if pred is None else turn_of.get(pred, "?"),
            "gold_action": gold_action, "pred_action": d.action,
            "ok": ok, "exact": exact, "accepted": accepted, "loss": loss,
            "tentative": d.tentative, "uncertainty": d.uncertainty,
            "detour": (i - index[gold] - 1) if gold != "NEW" else None,
            "tags": turn.get("tags", []), "ignore": bool(turn.get("ignore")),
            "user": turn["user"], "reason": d.reason,
            "rules_ok": (rules.target_message_id == gold_parent
                         or (rules.target_message_id is not None
                             and rules.target_message_id in accept)),
            "llm": llm,
        })
        # grow the trees: tf follows gold, free follows the prediction
        parent = gold_parent if mode == "tf" else pred
        uid = tree.add_message(turn["user"], turn["assistant"], parent_message_id=parent)
        aid = tree.messages[uid].child_message_ids[0]
        reply_of[turn["id"]] = aid
        turn_of[aid] = turn["id"]
        if mode == "free":
            g = gold_tree.add_message(turn["user"], turn["assistant"],
                                      parent_message_id=gparent_gold_tree)
            gold_reply_of[turn["id"]] = gold_tree.messages[g].child_message_ids[0]
        else:
            gold_reply_of[turn["id"]] = aid
        index[turn["id"]] = i
    return out


def run_set(args: tuple[str, str]) -> tuple[str, str, list[dict]]:
    name, mode = args
    router = ThreadRouter()
    convs = json.loads((DATA / f"{name}.json").read_text("utf-8"))
    recs = []
    for c in convs:
        recs.extend(route_conversation(c, router, mode))
    return name, mode, recs


# ------------------------------------------------------------ with the LLM check

def _is_transient(error: str) -> bool:
    return error.split(":")[0] in {
        "TimeoutError", "RateLimitError", "InternalServerError", "ServiceUnavailableError",
        "APIConnectionError", "Timeout", "BadGatewayError", "APIError"}


class LLMReviewer:
    """The product's LLM check (RoutingJudge + LiteLLMClient + JUDGE_TIMEOUT_S),
    with an answer cache and, for the eval only, retries after a first failure."""

    def __init__(self, concurrency: int = 16) -> None:
        from branchy.llm import JUDGE_TIMEOUT_S, LiteLLMClient
        from branchy.router import RoutingJudge

        self.timeout = JUDGE_TIMEOUT_S
        self.client = LiteLLMClient(os.environ["LLM_MODEL"], os.environ.get("LLM_API_KEY"),
                                    os.environ.get("LLM_API_BASE") or None)
        self.judge = RoutingJudge(model_name=os.environ["LLM_MODEL"])
        self.cache_path = RESULTS / "llm-cache.json"
        self.cache = (json.loads(self.cache_path.read_text("utf-8"))
                      if self.cache_path.exists() else {})
        self.sem = asyncio.Semaphore(concurrency)
        self.new = 0

    async def _live(self, messages) -> tuple[str | None, str | None, float, int]:
        """(answer, first_error, latency_ms of the first attempt, attempts)."""
        from branchy.llm import describe_error

        first_error, latency, delay = None, 0.0, 2.0
        for attempt in range(1, 5):
            async with self.sem:
                t0 = time.perf_counter()
                try:
                    answer = await asyncio.wait_for(self.client.acomplete(messages),
                                                    self.timeout)
                    if attempt == 1:
                        latency = (time.perf_counter() - t0) * 1000
                    return answer, first_error, latency, attempt
                except Exception as exc:
                    err = describe_error(exc, timeout=self.timeout)
                    if attempt == 1:
                        first_error, latency = err, (time.perf_counter() - t0) * 1000
                    if not _is_transient(err):
                        return None, first_error, latency, attempt
            await asyncio.sleep(delay)
            delay *= 2
        return None, first_error, latency, 4

    async def __call__(self, tree, text, decision):
        request = self.judge.prepare(tree, text, decision, self.router)
        if request is None:
            return decision, None
        info = {"cached": False, "first_error": None, "latency_ms": None, "attempts": 0}
        answer = error = None
        if request.error:
            error = request.error
        else:
            key = hashlib.sha256(json.dumps(request.messages, sort_keys=True)
                                 .encode()).hexdigest()
            if key in self.cache:
                info.update(self.cache[key]["info"], cached=True)
            else:
                answer, first, lat, attempts = await self._live(request.messages)
                info.update(first_error=first, latency_ms=round(lat), attempts=attempts)
                if answer is not None:
                    self.cache[key] = {"answer": answer, "info": {
                        "first_error": first, "latency_ms": round(lat), "attempts": attempts}}
                    self.new += 1
                    if self.new % 250 == 0:
                        self.save()
                else:
                    error = info["first_error"] or "no answer"
            if key in self.cache:
                answer = self.cache[key]["answer"]
        final = self.judge.conclude(tree, decision, self.router, request,
                                    answer=answer, error=error)
        info.update(answer=(answer or "")[:40], error=final.llm.error if final.llm else None,
                    agreed=final.llm.agreed if final.llm else None,
                    changed=final.target_message_id != decision.target_message_id)
        return final, info

    def save(self) -> None:
        RESULTS.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(self.cache), "utf-8")


async def run_all_llm(names: list[str], reviewer: LLMReviewer,
                      parallel_convs: int = 24) -> dict:
    router = ThreadRouter()
    reviewer.router = router
    sem = asyncio.Semaphore(parallel_convs)
    done: dict = {}

    async def one(name, mode, conv):
        async with sem:
            return await route_conversation_async(conv, router, mode, reviewer)

    for name in names:
        convs = json.loads((DATA / f"{name}.json").read_text("utf-8"))
        for mode in ("tf", "free"):
            t0 = time.time()
            parts = await asyncio.gather(*(one(name, mode, c) for c in convs))
            done[(name, mode)] = [x for p in parts for x in p]
            reviewer.save()
            print(f"  {name} {mode}: {len(done[(name, mode)])} turns, "
                  f"{time.time() - t0:.0f}s, {reviewer.new} new answers so far", flush=True)
    return done


def llm_metrics(recs: list[dict]) -> dict:
    """What the LLM check did: reviews, failures, overrides, latency."""
    r = [x for x in recs if not x["ignore"]]
    rev = [x for x in r if x["llm"]]
    # latency of the first attempt, as the product would wait (cached answers
    # keep the latency measured when they were fetched)
    lat = sorted(x["llm"]["latency_ms"] for x in rev if x["llm"]["latency_ms"] is not None)

    def pct(p):
        return lat[min(len(lat) - 1, int(p / 100 * len(lat)))] if lat else None
    changed = [x for x in rev if x["llm"]["changed"]]
    unparsed = [x for x in rev if (x["llm"]["error"] or "").startswith("ValueError")]
    return {
        "reviewed": len(rev), "turns": len(r),
        "rules_exact": sum(x["rules_ok"] for x in r) / len(r) if r else None,
        "final_exact": sum(x["ok"] for x in r) / len(r) if r else None,
        "first_attempt_failed": sum(bool(x["llm"]["first_error"]) for x in rev),
        "first_attempt_errors": sorted({(x["llm"]["first_error"] or "").split(":")[0]
                                        for x in rev if x["llm"]["first_error"]}),
        "failed_after_retries": sum(bool(x["llm"]["error"]) and not
                                    (x["llm"]["error"] or "").startswith("ValueError")
                                    for x in rev),
        "unparseable_answers": len(unparsed),
        "unparseable_examples": sorted({x["llm"]["answer"] for x in unparsed})[:10],
        "changed": len(changed),
        "fixed": sum(x["ok"] and not x["rules_ok"] for x in changed),
        "broke": sum(x["rules_ok"] and not x["ok"] for x in changed),
        "moved_still_wrong": sum(not x["rules_ok"] and not x["ok"] for x in changed),
        "agreed": sum(bool(x["llm"]["agreed"]) for x in rev),
        "latency_ms_p50": pct(50), "latency_ms_p95": pct(95), "latency_ms_p99": pct(99),
        "latency_ms_max": lat[-1] if lat else None,
        "over_5s": sum(v > 5000 for v in lat),
    }


# ------------------------------------------------------------ metrics

def metrics(recs: list[dict]) -> dict:
    """Point metrics over scored (non-ignored) records."""
    r = [x for x in recs if not x["ignore"]]
    n = len(r)

    def rate(num, den):
        return num / den if den else None

    attach = [x for x in r if x["gold"] != "NEW"]
    new_gold = [x for x in r if x["gold"] == "NEW"]
    new_pred = [x for x in r if x["pred"] == "NEW"]
    fork_gold = [x for x in r if x["gold_action"] == "FORK"]
    fork_pred = [x for x in r if x["pred_action"] == "FORK"]
    switch_gold = [x for x in r if x["gold_action"] == "SWITCH"]
    firm = [x for x in r if not x["tentative"]]
    tent = [x for x in r if x["tentative"]]
    m = {
        "turns": n,
        "exact": rate(sum(x["ok"] for x in r), n),
        "context_loss": rate(sum(bool(x["loss"]) for x in attach), len(attach)),
        "new_precision": rate(sum(x["gold"] == "NEW" for x in new_pred), len(new_pred)),
        "new_recall": rate(sum(x["pred"] == "NEW" for x in new_gold), len(new_gold)),
        "fork_precision": rate(sum(x["ok"] for x in fork_pred), len(fork_pred)),
        "fork_recall": rate(sum(x["ok"] for x in fork_gold), len(fork_gold)),
        "fork_context_kept": rate(sum(not x["loss"] for x in fork_gold), len(fork_gold)),
        "switch_accuracy": rate(sum(x["ok"] for x in switch_gold), len(switch_gold)),
        "tentative_share": rate(len(tent), n),
        "firm_error_rate": rate(sum(not x["ok"] for x in firm), len(firm)),
        "tent_error_rate": rate(sum(not x["ok"] for x in tent), len(tent)),
    }
    for b, lo, hi in DETOUR_BUCKETS:
        s = [x for x in switch_gold if x["detour"] is not None and lo <= x["detour"] <= hi]
        m[f"switch_detour_{b}"] = rate(sum(x["ok"] for x in s), len(s))
    return m


def supports(recs: list[dict]) -> dict:
    r = [x for x in recs if not x["ignore"]]
    s = {"conversations": len({x["conv"] for x in recs}), "turns": len(r),
         "ignored": len(recs) - len(r),
         "attach": sum(x["gold"] != "NEW" for x in r),
         "firm": sum(not x["tentative"] for x in r),
         "tent": sum(x["tentative"] for x in r),
         "new_pred": sum(x["pred"] == "NEW" for x in r),
         "fork_pred": sum(x["pred_action"] == "FORK" for x in r)}
    for a in ACTIONS:
        s[f"gold_{a}"] = sum(x["gold_action"] == a for x in r)
    for b, lo, hi in DETOUR_BUCKETS:
        s[f"switch_detour_{b}"] = sum(
            x["gold_action"] == "SWITCH" and x["detour"] is not None
            and lo <= x["detour"] <= hi for x in r)
    return s


def bootstrap(recs: list[dict], b: int, seed: int) -> dict:
    """95% percentile intervals, resampling whole conversations."""
    by_conv: dict[str, list[dict]] = {}
    for x in recs:
        by_conv.setdefault(x["conv"], []).append(x)
    groups = list(by_conv.values())
    rng = random.Random(seed)
    samples: dict[str, list[float]] = {}
    for _ in range(b):
        pick = [x for _ in groups for x in groups[rng.randrange(len(groups))]]
        for k, v in metrics(pick).items():
            if v is not None and k != "turns":
                samples.setdefault(k, []).append(v)
    ci = {}
    for k, vals in samples.items():
        vals.sort()
        ci[k] = [vals[int(0.025 * (len(vals) - 1))], vals[int(0.975 * (len(vals) - 1))]]
    return ci


def confusion(recs: list[dict]) -> dict:
    m = {g: {p: 0 for p in ACTIONS} for g in ACTIONS}
    for x in recs:
        if not x["ignore"]:
            m[x["gold_action"]][x["pred_action"]] += 1
    return m


def by_tag(recs: list[dict]) -> dict:
    out: dict[str, dict] = {}
    for x in recs:
        for t in x["tags"]:
            o = out.setdefault(t, {"n": 0, "ok": 0, "loss": 0, "attach": 0, "scored": 0})
            o["n"] += 1
            if x["ignore"]:
                continue
            o["scored"] += 1
            o["ok"] += x["ok"]
            if x["gold"] != "NEW":
                o["attach"] += 1
                o["loss"] += bool(x["loss"])
    return out


def drift(tf: list[dict], free: list[dict]) -> dict:
    """How far errors spread when the tree is branchy's own."""
    after_first_err = []
    convs: dict[str, list[dict]] = {}
    for x in free:
        convs.setdefault(x["conv"], []).append(x)
    for turns in convs.values():
        seen = False
        for x in turns:
            if x["ignore"]:
                continue
            if seen:
                after_first_err.append(x["ok"])
            if not x["ok"]:
                seen = True
    tf_ok = {(x["conv"], x["turn"]): x["ok"] for x in tf if not x["ignore"]}
    flipped = sum(1 for x in free if not x["ignore"]
                  and tf_ok[(x["conv"], x["turn"])] and not x["ok"])
    return {"accuracy_after_first_error":
            (sum(after_first_err) / len(after_first_err)) if after_first_err else None,
            "turns_after_first_error": len(after_first_err),
            "right_when_forced_wrong_when_free": flipped}


def audit(name: str, recs: list[dict], n: int = 100) -> Path:
    wrong = [x for x in recs if not x["ignore"] and not x["ok"]]
    rng = random.Random(f"{SEED}:{name}")
    pick = sorted(rng.sample(wrong, min(n, len(wrong))), key=lambda x: (x["conv"], x["i"]))
    convs = {c["id"]: c for c in json.loads((DATA / f"{name}.json").read_text("utf-8"))}
    lines = [f"# Disagreement audit: {name}", "",
             f"{len(pick)} of {len(wrong)} teacher-forced disagreements, chosen at random "
             f"(seed {SEED}). For each: the gold parent, branchy's choice, and a verdict "
             "to fill in: `gold` (label right, router wrong), `router` (router's choice "
             "is as good or better), `both` (either is fine).", ""]
    for k, x in enumerate(pick, 1):
        conv = convs[x["conv"]]
        turns = {t["id"]: t for t in conv["turns"]}

        def show(tid):
            if tid == "NEW":
                return "NEW (no history)"
            t = turns.get(tid)
            return f"{tid}: {t['user'][:160]!r}" if t else tid
        lines += [f"## {k}. {x['conv']} / {x['turn']}", "",
                  f"- message: {x['user'][:300]!r}",
                  f"- gold: {x['gold_action']} -> {show(x['gold'])}",
                  f"- branchy: {x['pred_action']} -> {show(x['pred'])} "
                  f"({'TENTATIVE ' + str(x['uncertainty']) if x['tentative'] else 'FIRM'})",
                  f"- tags: {', '.join(x['tags']) or '-'}",
                  "- verdict: ", ""]
    path = RESULTS / "audit" / f"{name.replace('/', '-')}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), "utf-8")
    return path


def fmt(v):
    return "  n/a" if v is None else f"{100 * v:5.1f}%"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sets", default="", help="comma list like qrecc/chains (default: all)")
    ap.add_argument("--boot", type=int, default=1000, help="bootstrap resamples")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--llm", action="store_true", help="+ the LLM check on TENTATIVE turns")
    ap.add_argument("--concurrency", type=int, default=16, help="LLM calls at once (--llm)")
    args = ap.parse_args()
    names = ([s for s in args.sets.split(",") if s] or
             sorted(str(p.relative_to(DATA))[:-5] for p in DATA.glob("*/*.json")))
    if not names:
        raise SystemExit("no sets: run python tools/build_eval_datasets.py first")
    start = time.time()
    if args.llm:
        reviewer = LLMReviewer(args.concurrency)
        done = asyncio.run(run_all_llm(names, reviewer))
    else:
        jobs = [(n, m) for n in names for m in ("tf", "free")]
        with ProcessPoolExecutor(args.workers) as ex:
            done = {(n, m): r for n, m, r in ex.map(run_set, jobs)}
    route_s = time.time() - start
    results = {"seed": SEED, "bootstrap": args.boot,
               "mode": f"rules + LLM ({os.environ['LLM_MODEL']})" if args.llm else "rules only",
               "sets": {}}
    head = (f"{'set':<22}{'mode':<6}{'turns':>6}{'exact':>8}{'lost':>8}{'NEW P':>8}"
            f"{'NEW R':>8}{'FORK P':>8}{'FORK R':>8}{'SWITCH':>8}{'tent':>7}{'FIRMerr':>8}")
    print(head)
    print("-" * len(head))
    for n in names:
        entry = {}
        for mode in ("tf", "free"):
            recs = done[(n, mode)]
            m = metrics(recs)
            entry[mode] = {"metrics": m,
                           "ci": bootstrap(recs, args.boot if mode == "tf" else
                                           max(200, args.boot // 5), SEED),
                           "support": supports(recs), "confusion": confusion(recs),
                           "tags": by_tag(recs)}
            if args.llm:
                entry[mode]["llm"] = llm_metrics(recs)
            print(f"{n:<22}{mode:<6}{m['turns']:>6}{fmt(m['exact']):>8}"
                  f"{fmt(m['context_loss']):>8}{fmt(m['new_precision']):>8}"
                  f"{fmt(m['new_recall']):>8}{fmt(m['fork_precision']):>8}"
                  f"{fmt(m['fork_recall']):>8}{fmt(m['switch_accuracy']):>8}"
                  f"{fmt(m['tentative_share']):>7}{fmt(m['firm_error_rate']):>8}")
        entry["drift"] = drift(done[(n, "tf")], done[(n, "free")])
        if not args.llm:
            entry["audit"] = str(audit(n, done[(n, "tf")]).relative_to(ROOT))
        results["sets"][n] = entry
    results["seconds"] = round(time.time() - start, 1)
    results["route_seconds"] = round(route_s, 1)
    RESULTS.mkdir(parents=True, exist_ok=True)
    out = RESULTS / ("real-llm.json" if args.llm else "real.json")
    out.write_text(json.dumps(results, indent=1), "utf-8")
    print(f"wrote {out.relative_to(ROOT)} ({results['seconds']}s)")


if __name__ == "__main__":
    main()
