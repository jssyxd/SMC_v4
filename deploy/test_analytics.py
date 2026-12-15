#!/usr/bin/env python3
"""Self-test for the /analytics endpoint against captured OKX fixtures.

Run from the repo root:
    python deploy/test_analytics.py
It rebuilds attributed positions from the captured payloads and checks the
analytics invariants: totals.trades matches the position count, strategy
totalPnl sums to totals.totalPnl, trades are sorted by close time desc, the
overall monthly PnL sums to totalPnl, and the cumulative curve ends on totalPnl.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from snapshot_server import _attribute_pnl, _build_analytics  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _approx(a, b, eps=1e-6) -> bool:
    return abs(a - b) < eps


def main() -> int:
    fills = json.loads((FIXTURES / "fills.json").read_text(encoding="utf-8"))
    positions = json.loads((FIXTURES / "positions_history.json").read_text(encoding="utf-8"))
    funding = json.loads((FIXTURES / "funding_bills.json").read_text(encoding="utf-8"))

    attributed = _attribute_pnl(fills, positions, funding)
    analytics = _build_analytics(attributed["positions"])

    failures = []

    # totals.trades == number of positions rows
    if analytics["totals"]["trades"] != len(attributed["positions"]):
        failures.append(
            f"totals.trades={analytics['totals']['trades']} != "
            f"positions={len(attributed['positions'])}"
        )

    # sum of strategy totalPnl == totals.totalPnl
    strat_sum = sum(s["totalPnl"] for s in analytics["strategies"])
    if not _approx(strat_sum, analytics["totals"]["totalPnl"]):
        failures.append(
            f"sum(strategy.totalPnl)={strat_sum} != "
            f"totals.totalPnl={analytics['totals']['totalPnl']}"
        )

    # trades sorted closeTime desc
    close_times = [t["closeTime"] for t in analytics["trades"]]
    if close_times != sorted(close_times, reverse=True):
        failures.append("trades not sorted by closeTime desc")

    # overall monthly sums equal totalPnl
    monthly_sum = sum(m["pnl"] for m in analytics["monthly"])
    if not _approx(monthly_sum, analytics["totals"]["totalPnl"]):
        failures.append(
            f"sum(monthly.pnl)={monthly_sum} != totalPnl={analytics['totals']['totalPnl']}"
        )

    # curve last value equals totalPnl (each strategy's cumulative curve ends on its totalPnl)
    for s in analytics["strategies"]:
        if s["curve"] and not _approx(s["curve"][-1]["v"], s["totalPnl"]):
            failures.append(f"strategy {s['id']} curve[-1] != totalPnl")

    print(f"positions: {len(attributed['positions'])}")
    print(f"totals.trades: {analytics['totals']['trades']}")
    print(f"totals.totalPnl: {analytics['totals']['totalPnl']}")
    print(f"strategies: {[s['id'] for s in analytics['strategies']]}")
    print(f"monthly: {analytics['monthly']}")
    print(f"trade count: {len(analytics['trades'])}")

    if failures:
        print("\nFAILURES:")
        for f in failures:
            print("  -", f)
        return 1

    print("\nall analytics invariants hold")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
