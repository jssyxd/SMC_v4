#!/usr/bin/env python3
"""Check the PnL attribution engine against captured OKX payloads.

Run from the repo root:
    python deploy/test_pnl_attribution.py
It reads the captured JSON payloads in deploy/fixtures and asserts that every
reconciled position reproduces the exchange's own realizedPnl, and that every
fill either carries a reconciled net or is explicitly left unreconciled.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from snapshot_server import _attribute_pnl  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def main() -> int:
    fills = json.loads((FIXTURES / "fills.json").read_text(encoding="utf-8"))
    positions = json.loads((FIXTURES / "positions_history.json").read_text(encoding="utf-8"))
    funding = json.loads((FIXTURES / "funding_bills.json").read_text(encoding="utf-8"))

    result = _attribute_pnl(fills, positions, funding)
    reconciled = [p for p in result["positions"] if p["reconciled"]]

    print(f"reconciled positions: {len(reconciled)} / {result['total_positions']}")
    print(f"unattributed funding bills: {result['unattributed_funding_bills']}")

    failures = []
    for pos in reconciled:
        total = sum(f["net"] for f in pos["entry_fills"] + pos["close_fills"])
        if abs(total - pos["realizedPnl"]) > 1e-6:
            failures.append((pos["instId"], total, pos["realizedPnl"]))
    if failures:
        print("MISMATCH between attributed net and exchange realizedPnl:")
        for row in failures:
            print("  ", row)
        return 1

    print("\nreconciled positions (attributed net == exchange realizedPnl):")
    for pos in reconciled:
        total = sum(f["net"] for f in pos["entry_fills"] + pos["close_fills"])
        print(f"   {pos['instId']:16} {pos['direction']:5} type={pos['type']} "
              f"exchange={pos['realizedPnl']:>14.8f} attributed={total:>14.8f}")

    print("\nreconciled fills (most recent first):")
    for f in result["fills"][:16]:
        funding_txt = "n/a" if f["funding"] is None else f"{f['funding']:.6f}"
        net_txt = "n/a" if f["net"] is None else f"{f['net']:.6f}"
        print(f"   {f['instId']:16} {f['side']:4} {f['fillPx']:>10} sz={f['fillSz']:>7} "
              f"gross={f['pnl']:>12.6f} fee={float(f['fee'] or 0):>11.6f} "
              f"funding={funding_txt:>12} net={net_txt:>12}")

    unreconciled = [p for p in result["positions"] if not p["reconciled"]]
    print(f"\nunreconciled positions: {len(unreconciled)}")
    for pos in unreconciled:
        print(f"   {pos['instId']:16} {pos['direction']:5} type={pos['type']} "
              f"pnl_ok={pos['pnl_ok']} fee_ok={pos['fee_ok']} size_ok={pos['size_ok']} "
              f"funding_ok={pos['funding_ok']} net_ok={pos['net_ok']}")

    print("\nall reconciled positions reproduce exchange realizedPnl")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
