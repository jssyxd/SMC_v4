#!/usr/bin/env python3
"""Normalize the SMC OKX demo log into signals / orders / round-trip trades."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
import os
from pathlib import Path

import pandas as pd

LOG = Path(os.environ.get("SMC_LOG", "logs/DEMO_TRADING_SINCE_20261002_UTC0125.log"))
OUT = Path(os.environ.get("DATABASE_ROOT", "W:/database")) / "05_backtests/smc_matrix_v2"
OUT.mkdir(parents=True, exist_ok=True)

ISO = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+)Z")
LOCAL = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),(\d{3})")


def parse_ts(line: str):
    m = ISO.match(line)
    if m:
        return pd.Timestamp(m.group(1), tz="UTC")
    m = LOCAL.match(line)
    if m:
        return pd.Timestamp(f"{m.group(1)}.{m.group(2)}", tz="UTC")
    return None


def main():
    signals, orders, entries, exits, restarts, hydrations, cancels, beats = [], [], [], [], [], [], [], []
    with LOG.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            ts = parse_ts(line)
            if ts is None:
                continue
            if "SIGNAL:" in line:
                m = re.search(r"\[([A-Z]+-USDT-SWAP)\] SIGNAL: (LONG|SHORT) \| Score=([\d.]+) \| "
                              r"Evidential u=([\d.]+), C=([\d.]+) \| Gate Passed: (\w+)", line)
                if m:
                    signals.append({
                        "ts": ts, "symbol": m.group(1), "direction": m.group(2),
                        "score": float(m.group(3)), "u": float(m.group(4)), "C": float(m.group(5)),
                        "passed": m.group(6) == "True",
                    })
            if "Submit LimitOrder(" in line or "Submit MarketOrder(" in line:
                m = re.search(r"Submit (LimitOrder|MarketOrder)\((\w+) ([\d.]+) ([A-Z]+-USDT-SWAP)\.OKX (?:LIMIT @ ([\d.]+)|@ MARKET) GTC", line)
                if m:
                    orders.append({
                        "ts": ts, "type": m.group(1), "side": m.group(2),
                        "qty": float(m.group(3)), "symbol": m.group(4),
                        "price": float(m.group(5)) if m.group(5) else None,
                    })
            if "ENTRY CONFIRMED" in line:
                m = re.search(r"\[([A-Z]+-USDT-SWAP)\] >>> ENTRY CONFIRMED.*Filled ([\d.]+) cts @ ([\d.]+) \| "
                              r"Real NetPos=(-?[\d.]+) \| SL=([\d.]+) \| TP1=([\d.]+) \| TP2=([\d.]+)", line)
                if m:
                    entries.append({
                        "ts": ts, "symbol": m.group(1), "qty": float(m.group(2)),
                        "px": float(m.group(3)), "netpos": float(m.group(4)),
                        "sl": float(m.group(5)), "tp1": float(m.group(6)), "tp2": float(m.group(7)),
                    })
            if "Submitting REDUCE_ONLY EXIT" in line:
                m = re.search(r"\[([A-Z]+-USDT-SWAP)\] Submitting REDUCE_ONLY EXIT order \((\w+)\)", line)
                if m:
                    exits.append({"ts": ts, "symbol": m.group(1), "reason": m.group(2), "px": None, "pnl": None})
            if "EXIT CONFIRMED" in line:
                m = re.search(r"\[([A-Z]+-USDT-SWAP)\] >>> EXIT CONFIRMED.*Closed at ([\d.]+) \| Trade PnL=(-?[\d.]+)", line)
                if m:
                    exits.append({"ts": ts, "symbol": m.group(1), "reason": None,
                                  "px": float(m.group(2)), "pnl": float(m.group(3))})
            if "RE-HYDRATED EXISTING POSITION" in line:
                m = re.search(r"\[([A-Z]+-USDT-SWAP)\] RE-HYDRATED EXISTING POSITION: Side=(\w+) Qty=([\d.]+) @ ([\d.]+)", line)
                if m:
                    hydrations.append({"ts": ts, "symbol": m.group(1), "side": m.group(2),
                                       "qty": float(m.group(3)), "px": float(m.group(4))})
            if "PRODUCTION STRATEGY ACTIVE" in line:
                m = re.search(r"\[([A-Z]+-USDT-SWAP)\.OKX\] \| ct_val=([\d.]+) \| prec=(\d+) \| min_score=([\d.]+)", line)
                if m:
                    restarts.append({"ts": ts, "symbol": m.group(1), "ct_val": float(m.group(2)),
                                     "prec": int(m.group(3)), "min_score": float(m.group(4))})
            if "[HEARTBEAT]" in line:
                m = re.search(r"\[HEARTBEAT\] ([A-Z]+-USDT-SWAP)\s*\| Px=\s*([\d.]+) \| InPos=(\w+) \| NetPos=(-?[\d.]+) \| PendingEntry=(\w+) \| Trades=(\d+)", line)
                if m:
                    beats.append({"ts": ts, "symbol": m.group(1), "px": float(m.group(2)),
                                  "in_pos": m.group(3) == "True", "netpos": float(m.group(4)),
                                  "pending": m.group(5) == "True", "trades": int(m.group(6))})
            if "unfilled after" in line:
                m = re.search(r"\[([A-Z]+-USDT-SWAP)\] Limit entry order (\w+) unfilled after (\d+) bars", line)
                if m:
                    cancels.append({"ts": ts, "symbol": m.group(1), "order_id": m.group(2)})

    sig = pd.DataFrame(signals)
    ent = pd.DataFrame(entries)
    exi = pd.DataFrame(exits)

    # merge the "Submitting ... (REASON)" row with the following "EXIT CONFIRMED" row
    rows = []
    pending_reason = {}
    for r in exits:
        if r["reason"] is not None:
            pending_reason[r["symbol"]] = r
            continue
        p = pending_reason.pop(r["symbol"], None)
        rows.append({
            "exit_ts": r["ts"], "symbol": r["symbol"], "exit_px": r["px"], "pnl": r["pnl"],
            "reason": p["reason"] if p else None,
            "exit_submit_ts": p["ts"] if p else None,
        })
    xdf = pd.DataFrame(rows)

    # pair each entry with the first later exit for that symbol
    trades = []
    for sym, g in ent.groupby("symbol"):
        xg = xdf[xdf["symbol"] == sym].sort_values("exit_ts")
        used = set()
        for _, e in g.sort_values("ts").iterrows():
            cand = xg[(xg["exit_ts"] > e["ts"]) & (~xg.index.isin(used))]
            if cand.empty:
                trades.append({**e.to_dict(), "exit_ts": None, "exit_px": None, "pnl": None,
                               "reason": None, "exit_submit_ts": None})
                continue
            x = cand.iloc[0]
            used.add(x.name)
            trades.append({**e.to_dict(), "exit_ts": x["exit_ts"], "exit_px": x["exit_px"],
                           "pnl": x["pnl"], "reason": x["reason"], "exit_submit_ts": x["exit_submit_ts"]})
    tr = pd.DataFrame(trades).sort_values("ts").reset_index(drop=True)
    tr["side"] = tr["netpos"].apply(lambda v: "LONG" if v > 0 else "SHORT")
    tr["r_multiple"] = None

    sig.to_csv(OUT / "live_signals.csv", index=False)
    pd.DataFrame(orders).to_csv(OUT / "live_orders.csv", index=False)
    pd.DataFrame(restarts).to_csv(OUT / "live_restarts.csv", index=False)
    pd.DataFrame(hydrations).to_csv(OUT / "live_hydrations.csv", index=False)
    pd.DataFrame(cancels).to_csv(OUT / "live_cancels.csv", index=False)
    pd.DataFrame(beats).to_csv(OUT / "live_heartbeats.csv", index=False)
    tr.to_csv(OUT / "live_trades.csv", index=False)

    summary = {
        "log_lines_signals": len(sig),
        "signals_passed": int(sig["passed"].sum()),
        "signals_blocked": int((~sig["passed"]).sum()),
        "signals_by_symbol": sig.groupby("symbol").size().to_dict(),
        "entries": len(ent),
        "exits": len(xdf),
        "round_trips": int(tr["exit_ts"].notna().sum()),
        "open_at_end": int(tr["exit_ts"].isna().sum()),
        "realized_pnl_sum": float(tr["pnl"].fillna(0).sum()),
        "pnl_by_symbol": tr.groupby("symbol")["pnl"].sum().round(2).to_dict(),
        "restarts": [{k: (str(v) if k == "ts" else v) for k, v in r.items()} for r in restarts],
        "hydrations": [{k: (str(v) if k == "ts" else v) for k, v in r.items()} for r in hydrations],
        "ts_min": str(sig["ts"].min()),
        "ts_max": str(sig["ts"].max()),
    }
    (OUT / "live_log_summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
