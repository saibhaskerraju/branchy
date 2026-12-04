"""One-table routing accuracy summary over every eval set (dev-time).

    python eval/summary.py           # rules only, offline
    python eval/summary.py --llm     # + LLM review of TENTATIVE (needs LLM_MODEL, LLM_API_KEY)
    python eval/summary.py --write-baseline eval/baseline.json   # record the counts
    python eval/summary.py --check-baseline eval/baseline.json   # gate on them

Runs eval/run.py's teacher-forced evaluation on each set separately and
prints one row per set. TopiOCQA sets are included when they have been built
(python tools/build_topiocqa_eval.py).

Without a baseline flag it only reports (exit code 0). With --check-baseline
it compares the bundled sets' rules-only counts (exact, loss, tent) with the
file and exits 1 on any difference. The baseline covers the bundled sets
only: the TopiOCQA sets are git-ignored and absent in CI.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "eval"))

from run import cached_judge, load, run  # noqa: E402

from branchy import ThreadRouter  # noqa: E402

SETS = [
    ("project set", ["handwritten.json", "live.json", "reference-and-rare-term.json"]),
    ("short answers", ["affirmation.json"]),
]
TOPIOCQA = [
    ("TopiOCQA chains", "chains.json"),
    ("TopiOCQA interleaved", "interleaved.json"),
]


def pct(a: int, b: int) -> str:
    return f"{100 * a / b:5.1f}%" if b else "  n/a"


BASELINE_KEYS = ("exact", "loss", "tent")


def check_baseline(path: Path, counts: dict) -> int:
    """Compare counts with the baseline file; print differences; 0 = same."""
    expected = json.loads(path.read_text("utf-8"))
    diffs = []
    for name in sorted(set(expected) | set(counts)):
        want, got = expected.get(name), counts.get(name)
        if want != got:
            diffs.append(f"  {name}: baseline {want}, now {got}")
    if diffs:
        print(f"routing counts differ from {path}:")
        print("\n".join(diffs))
        return 1
    print(f"routing counts match {path}")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--llm", action="store_true", help="review TENTATIVE with an LLM")
    ap.add_argument("--write-baseline", type=Path, metavar="PATH",
                    help="write the bundled sets' rules-only counts to PATH")
    ap.add_argument("--check-baseline", type=Path, metavar="PATH",
                    help="exit 1 if the bundled sets' rules-only counts differ from PATH")
    args = ap.parse_args()
    if args.llm and (args.write_baseline or args.check_baseline):
        ap.error("the baseline is rules only; do not combine it with --llm")

    scen = ROOT / "eval" / "scenarios"
    topi = ROOT / "eval" / "scenarios-topiocqa"
    sets = [(name, [scen / f for f in files]) for name, files in SETS]
    missing = []
    for name, f in TOPIOCQA:
        (sets.append((name, [topi / f])) if (topi / f).exists() else missing.append(name))

    router = ThreadRouter()
    judge, acomplete, save = (cached_judge(["band", "reference", "margin"]) if args.llm
                              else (None, None, None))
    head = (f"{'set':<22}{'turns':>7}{'correct':>9}{'lost':>8}{'NEW prec':>10}"
            f"{'NEW rec':>9}{'forks ok':>10}{'tent':>7}{'FIRM err':>10}")
    print(head)
    print("-" * len(head))
    start = time.time()
    bundled = {name for name, _ in SETS}
    counts: dict[str, dict[str, int]] = {}
    try:
        for name, files in sets:
            s = asyncio.run(run(load(files), router, verbose=False, judge=judge,
                                acomplete=acomplete))
            if name in bundled:
                counts[name] = {k: s[k] for k in BASELINE_KEYS}
            attach = s["turns"] - s["new_tp"] - s["new_fn"]
            print(f"{name:<22}{s['turns']:>7}{pct(s['exact'], s['turns']):>9}"
                  f"{pct(s['loss'], attach):>8}"
                  f"{pct(s['new_tp'], s['new_tp'] + s['new_fp']):>10}"
                  f"{pct(s['new_tp'], s['new_tp'] + s['new_fn']):>9}"
                  f"{pct(s['fork_ok'], s['fork_pred']):>10}"
                  f"{pct(s['tent'], s['turns']):>7}{s['err_firm']:>10}")
            if judge is not None:
                print(f"{'':<22}llm reviewed {s['llm']}, fixed {s['llm_fixed']}, "
                      f"broke {s['llm_broke']}, failed {s['llm_failed']}")
    finally:
        if save:
            save()
    print("-" * len(head))
    print(f"correct = chosen parent is the labelled one; lost = the needed parent was not "
          f"in the history sent;\ntent = share of TENTATIVE placements; FIRM err = errors the "
          f"LLM review never sees. {time.time() - start:.0f}s"
          + (" (rules only)" if judge is None else " (rules + LLM review)"))
    for name in missing:
        print(f"skipped {name}: run `make topiocqa` first")

    if args.write_baseline:
        args.write_baseline.write_text(json.dumps(counts, indent=2) + "\n", "utf-8")
        print(f"wrote {args.write_baseline}")
    if args.check_baseline:
        sys.exit(check_baseline(args.check_baseline, counts))


if __name__ == "__main__":
    main()
