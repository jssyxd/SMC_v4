#!/usr/bin/env python3
"""Align a repro backtest run against the live SMC log: signals + round trips."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import numpy as np
import pandas as pd

OUT = Path(os.environ.get("DATABASE_ROOT", "W:/database")) / "05_backtests/smc_matrix_v2"
BAR = pd.Timedelta(minutes=15)


def sec(ts):
    return pd.to_datetime(ts, utc=True).dt.floor("s")


def load(suffix: str):
    live_sig = pd.read_csv(OUT / "live_signals.csv", parse_dates=["ts"])
    live_tr = pd.read_csv(OUT / "live_trades.csv", parse_dates=["ts", "exit_ts", "exit_submit_ts"])
    bt_sig = pd.read_csv(OUT / f"signals_{suffix}.csv", parse_dates=["ts"])
    bt_pos = pd.read_csv(OUT / f"trades_{suffix}.csv", parse_dates=["entry_ts", "exit_ts"])
    live_sig["ts"] = sec(live_sig["ts"]); bt_sig["ts"] = sec(bt_sig["ts"])
    return live_sig, live_tr, bt_sig, bt_pos


def align_signals(live_sig, bt_sig):
    l = live_sig.copy(); b = bt_sig.copy()
    l["key"] = l["symbol"] + "|" + l["ts"].astype(str)
    b["key"] = b["symbol"] + "|" + b["ts"].astype(str)
    m = l.merge(b, on="key", how="outer", suffixes=("_live", "_bt"), indicator=True)
    both = m[m["_merge"] == "both"]
    only_l = m[m["_merge"] == "left_only"]
    only_b = m[m["_merge"] == "right_only"]
    dir_match = (both["direction_live"] == both["direction_bt"]).sum()
    gate_match = (both["passed_live"] == both["passed_bt"]).sum()
    score_match = (both["score_live"] == both["score_bt"]).sum()
    det = {
        "live_signals": int(len(l)),
        "bt_signals": int(len(b)),
        "matched_signal_events": int(len(both)),
        "only_live": int(len(only_l)),
        "only_bt": int(len(only_b)),
        "direction_match": int(dir_match),
        "score_match": int(score_match),
        "gate_match": int(gate_match),
        "direction_parity_pct": round(100 * dir_match / max(len(both), 1), 2),
        "score_parity_pct": round(100 * score_match / max(len(both), 1), 2),
        "gate_parity_pct": round(100 * gate_match / max(len(both), 1), 2),
        "only_live_rows": only_l[["key", "direction_live", "score_live", "u_live", "C_live", "passed_live"]].head(20).astype(str).to_dict("records"),
        "only_bt_rows": only_b[["key", "direction_bt", "score_bt", "u_bt", "C_bt", "passed_bt"]].head(20).astype(str).to_dict("records"),
    }
    both["score_diff"] = both["score_bt"] - both["score_live"]
    both["u_diff"] = both["u_bt"] - both["u_live"]
    both["C_diff"] = both["C_bt"] - both["C_live"]
    return det, m


def align_trades(live_tr, bt_pos):
    l = live_tr[live_tr["ts"] >= pd.Timestamp("2026-10-02 04:45:00", tz="UTC")].copy()
    b = bt_pos.copy()
    l["ts"] = sec(l["ts"]); b["entry_ts"] = sec(b["entry_ts"])
    l = l.sort_values("ts"); b = b.sort_values("entry_ts")
    used = set()
    rows = []
    for _, e in l.iterrows():
        cand = b[(b["symbol"] == e["symbol"]) & (~b.index.isin(used))].copy()
        if cand.empty:
            rows.append({"symbol": e["symbol"], "live_entry_ts": e["ts"], "matched": False})
            continue
        cand["dt"] = (cand["entry_ts"] - e["ts"]).abs()
        best = cand.sort_values("dt").iloc[0]
        if best["dt"] > BAR:
            rows.append({"symbol": e["symbol"], "live_entry_ts": e["ts"], "matched": False,
                         "nearest_bt_entry": best["entry_ts"], "dt_min": best["dt"].total_seconds() / 60})
            continue
        used.add(best.name)
        expir = e.get("exit_ts")
        bt_exit = best.get("exit_ts")
        rows.append({
            "symbol": e["symbol"], "matched": True,
            "live_entry_ts": e["ts"], "bt_entry_ts": best["entry_ts"],
            "entry_dt_min": best["dt"].total_seconds() / 60,
            "live_entry_px": e["px"], "bt_entry_px": best["entry_px"],
            "entry_px_bps": float((best["entry_px"] - e["px"]) / e["px"] * 1e4),
            "live_side": e["side"], "bt_side": best["side"],
            "live_exit_ts": expir, "bt_exit_ts": bt_exit,
            "live_exit_px": e.get("exit_px"), "bt_exit_px": best.get("exit_px"),
            "live_pnl": e.get("pnl"), "bt_pnl": best.get("pnl"),
            "bt_qty": best.get("qty"),
            "live_exit_reason": e.get("reason"), "bt_exit_reason": best.get("reason"),
        })
    df = pd.DataFrame(rows)
    bt_extra = b[~b.index.isin(used)]
    matched = df[df["matched"] == True]
    det = {
        "live_trades_considered": int(len(l)),
        "bt_positions": int(len(b)),
        "matched_entries": int(len(matched)),
        "unmatched_live": int((df["matched"] == False).sum()),
        "extra_bt_positions": int(len(bt_extra)),
        "entry_time_within_1bar_pct": round(100 * len(matched) / max(len(l), 1), 2),
        "side_match_pct": round(100 * (matched["live_side"] == matched["bt_side"]).mean(), 2) if len(matched) else 0,
        "median_entry_px_bps": round(float(matched["entry_px_bps"].median()), 3) if len(matched) else None,
        "mean_abs_entry_px_bps": round(float(matched["entry_px_bps"].abs().mean()), 3) if len(matched) else None,
        "live_pnl_sum_matched": round(float(matched["live_pnl"].fillna(0).sum()), 2) if len(matched) else 0,
        "bt_pnl_sum_matched": round(float(matched["bt_pnl"].fillna(0).sum()), 2) if len(matched) else 0,
        "extra_bt_rows": bt_extra[["symbol", "entry_ts", "side", "qty", "pnl"]].head(20).astype(str).to_dict("records"),
        "unmatched_live_rows": df[df["matched"] == False].head(20).astype(str).to_dict("records"),
    }
    return det, df


def metrics(suffix: str):
    pos = pd.read_csv(OUT / f"trades_{suffix}.csv", parse_dates=["entry_ts", "exit_ts"])
    fills = pd.read_csv(OUT / f"fills_{suffix}.csv", parse_dates=["ts_last"])
    closed = pos[pos["exit_ts"].notna()].sort_values("exit_ts")
    pnl = closed["pnl"].astype(float)
    equity = 94348.44352920 + pnl.cumsum()
    peak = equity.cummax()
    dd = (equity - peak).min() if len(equity) else 0.0
    summary_path = OUT / f"summary_{suffix}.json"
    summ = json.loads(summary_path.read_text()) if summary_path.exists() else {}
    return {
        "scenario": suffix,
        "closed_positions": int(len(closed)),
        "open_positions": 0,
        "gross_pnl": round(float(pnl.sum()), 2),
        "win_rate_pct": round(100 * float((pnl > 0).mean()), 2) if len(pnl) else 0,
        "avg_pnl": round(float(pnl.mean()), 2) if len(pnl) else 0,
        "max_drawdown_usdt": round(float(dd), 2),
        "final_balance_reported": summ.get("final_balance"),
        "net_pnl_reported": summ.get("net_pnl"),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--suffix", default="base")
    a = ap.parse_args()
    live_sig, live_tr, bt_sig, bt_pos = load(a.suffix)
    sig_det, sig_merge = align_signals(live_sig, bt_sig)
    tr_det, tr_df = align_trades(live_tr, bt_pos)
    met = metrics(a.suffix)
    report = {"suffix": a.suffix, "signals": sig_det, "trades": tr_det, "metrics": met}
    (OUT / f"align_{a.suffix}.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    sig_merge.to_csv(OUT / f"signal_alignment_{a.suffix}.csv", index=False)
    tr_df.to_csv(OUT / f"trade_alignment_{a.suffix}.csv", index=False)
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
