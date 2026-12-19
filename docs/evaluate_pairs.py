"""Analyze two evaluator JSON outputs run on identical seeds, sides and opponent order.

Only stdlib; do not pool games across opponents/seeds. Win = 1, draw/loss = 0 for this paired
binary comparison, with exact two-sided McNemar p-values and no multiple-comparison claim.
"""
import argparse
import json
import math
from pathlib import Path


def compare(first, second, allowed):
    def index(result):
        return {(r["opponent"], r["seed"], r["side"]): r for r in result["games_records"]}
    a, b = index(first), index(second)
    if set(a) != set(b):
        raise ValueError("evaluator runs do not cover exactly the same opponents, seeds and sides")
    for d in (first, second):
        if d["games"] != len(a) or d["illegal_action_count"] != 0 or d["truncated"] != 0:
            raise ValueError("only complete, protocol-clean evaluation runs can be compared")
    if first["deck_config"] != second["deck_config"]:
        raise ValueError("deck or swap configuration differs")
    report = {}
    for opponent in allowed:
        keys = sorted(k for k in a if k[0] == opponent)
        if not keys:
            continue
        wb, wt = (sum(int(a[k]["win"]) for k in keys), sum(int(b[k]["win"]) for k in keys))
        baseline_only, candidate_only = (sum(a[k]["win"] and not b[k]["win"] for k in keys),
                                         sum(b[k]["win"] and not a[k]["win"] for k in keys))
        n = baseline_only + candidate_only
        p = min(1.0, 2 * sum(math.comb(n, j) for j in range(min(baseline_only, candidate_only) + 1)) / 2**n)
        report[opponent] = {"paired_games": len(keys), "baseline_wins": wb, "candidate_wins": wt,
                            "baseline_only_wins": baseline_only, "candidate_only_wins": candidate_only,
                            "two_sided_exact_mcnemar_p": p}
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--opponent", nargs="+", default=["random", "initial:42", "rule"],
                        help="fixed opponent set; checkpoint: paths are normally different policies and should be examined separately")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    first, second = (json.loads(p.read_text(encoding="utf-8")) for p in (args.baseline, args.candidate))
    report = compare(first, second, args.opponent)
    text = json.dumps(report, indent=2)
    print(text)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
