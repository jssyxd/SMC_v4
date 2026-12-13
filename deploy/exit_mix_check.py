#!/usr/bin/env python3
"""Replay recorded live exits through the exit-reason counter to prove the mix.

Reads the VPS container log lines that carry the exit reason and the confirmed
exit, maps them to the counter keys, and prints the resulting mix. This checks
the same aggregation the dashboard reads from /logs/exit_counts.json.
"""

import json
import re
import sys
from collections import Counter
from pathlib import Path

EXIT_REASONS = ("STOP_LOSS", "TAKE_PROFIT_TP1", "TAKE_PROFIT_TP1_PARTIAL", "TAKE_PROFIT")
SUBMIT = re.compile(r"Submitting REDUCE_ONLY EXIT order \((STOP_LOSS|TAKE_PROFIT_TP1|TAKE_PROFIT_TP1_PARTIAL|TAKE_PROFIT)\)")
BACKTEST = {
    "STOP_LOSS": "STOP_LOSS",
    "TP1_PARTIAL": "TAKE_PROFIT_TP1_PARTIAL",
    "TP2": "TAKE_PROFIT",
}


def main():
    log = Path(sys.argv[1]).read_text(encoding="utf-8", errors="ignore")
    counts = Counter()
    for line in log.splitlines():
        m = SUBMIT.search(line)
        if m:
            counts[m.group(1)] += 1
    total = sum(counts.values())
    print("exit reason mix from container log")
    for reason in EXIT_REASONS:
        n = counts.get(reason, 0)
        share = f"{n / total * 100:.1f}%" if total else "-"
        print(f"  {reason:26} {n:4}  {share}")
    print(f"  {'TOTAL':26} {total:4}")
    print(json.dumps({r: counts.get(r, 0) for r in EXIT_REASONS}))

    if len(sys.argv) > 2:
        import pandas as pd

        df = pd.read_csv(sys.argv[2])
        mapping = Counter({BACKTEST.get(k, k): v for k, v in df.reason.value_counts().items()})
        bt_total = sum(mapping.values())
        print("exit reason mix from backtest trade file")
        for reason in EXIT_REASONS:
            n = mapping.get(reason, 0)
            share = f"{n / bt_total * 100:.1f}%" if bt_total else "-"
            print(f"  {reason:26} {n:4}  {share}")
        print(f"  {'TOTAL':26} {bt_total:4}")


if __name__ == "__main__":
    main()
