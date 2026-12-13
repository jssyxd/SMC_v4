#!/usr/bin/env python3
"""Export faithful per-leg / per-round-trip trade ledgers for every scenario and
compare them with the live log trade-by-trade, time-by-time, symbol-by-symbol."""
from __future__ import annotations

import json
import os
from pathlib import Path

import numpy as np
import pandas as pd

OUT = Path(os.environ.get("DATABASE_ROOT", "W:/database")) / "05_backtests/smc_matrix_v2"
BAR = pd.Timedelta(minutes=15)
CT = {"BTC-USDT-SWAP": 0.01, "ETH-USDT-SWAP": 0.10, "SOL-USDT-SWAP": 1.0, "BNB-USDT-SWAP": 0.01}
SCENARIOS = ["base", "tp1_full", "tp1_partial", "no_cooldown", "cal", "final"]


def load_live() -> pd.DataFrame:
    t = pd.read_csv(OUT / "live_trades.csv", parse_dates=["ts", "exit_ts"])
    t = t.rename(columns={"ts": "entry_ts", "px": "entry_px", "qty": "qty"})
    t["scenario"] = "live"
    t["entry_ts_ms"] = (t["entry_ts"].astype("int64") // 1_000_000)
    t["exit_ts_ms"] = (t["exit_ts"].astype("int64") // 1_000_000)
    t["entry_bar"] = t["entry_ts"].dt.floor("15min")
    t["exit_bar"] = t["exit_ts"].dt.floor("15min")
    t["live_id"] = np.arange(1, len(t) + 1)
    t["source"] = "live_log"
    return t


def load_scenario(suffix: str) -> pd.DataFrame:
    p = OUT / f"trades_{suffix}.csv"
    if not p.exists():
        return pd.DataFrame()
    t = pd.read_csv(p, parse_dates=["entry_ts", "exit_ts"])
    t["scenario"] = suffix
    t["ct_val"] = t["symbol"].map(CT)
    t["entry_ts_ms"] = (t["entry_ts"].astype("int64") // 1_000_000)
    t["exit_ts_ms"] = (t["exit_ts"].astype("int64") // 1_000_000)
    t["entry_bar"] = (t["entry_ts"] - BAR).dt.floor("15min")
    t["exit_bar"] = (t["exit_ts"] - BAR).dt.floor("15min")
    t["gross_pnl"] = t["pnl"].astype(float)
    t["net_pnl"] = t["gross_pnl"] - t["entry_commission"].fillna(0) - t["exit_commission"].fillna(0)
    t["bars_held"] = ((t["exit_ts"] - t["entry_ts"]).dt.total_seconds() / 900).round(3)
    t["notional_usdt"] = t["entry_px"].astype(float) * t["qty"].astype(float) * t["ct_val"]
    t["position_id"] = t["symbol"].astype(str) + "|" + t["entry_ts"].astype(str)
    t["leg_index"] = t.groupby("position_id").cumcount() + 1
    t["legs"] = t.groupby("position_id")["position_id"].transform("size")
    t = t.sort_values(["entry_ts", "symbol"]).reset_index(drop=True)
    t["trade_id"] = np.arange(1, len(t) + 1)
    return t


def export_legs(df: pd.DataFrame, suffix: str) -> pd.DataFrame:
    cols = ["trade_id", "scenario", "symbol", "side", "entry_ts", "entry_ts_ms", "entry_px",
            "qty", "notional_usdt", "sl", "tp1", "tp2", "exit_ts", "exit_ts_ms", "exit_px",
            "exit_qty", "reason", "bars_held", "leg_index", "legs", "gross_pnl",
            "entry_commission", "exit_commission", "net_pnl", "position_id"]
    out = df[cols].copy()
    out = out.rename(columns={"entry_ts": "entry_time_utc", "exit_ts": "exit_time_utc",
                              "reason": "exit_reason", "gross_pnl": "gross_pnl_usdt",
                              "entry_commission": "entry_fee_usdt",
                              "exit_commission": "exit_fee_usdt", "net_pnl": "net_pnl_usdt"})
    out["entry_time_utc"] = out["entry_time_utc"].dt.strftime("%Y-%m-%d %H:%M:%S")
    out["exit_time_utc"] = out["exit_time_utc"].dt.strftime("%Y-%m-%d %H:%M:%S")
    out.to_csv(OUT / f"trades_detail_{suffix}.csv", index=False)
    return out


def roundtrips(df: pd.DataFrame) -> pd.DataFrame:
    g = df.groupby("position_id", as_index=False).agg(
        scenario=("scenario", "first"), symbol=("symbol", "first"), side=("side", "first"),
        entry_time_utc=("entry_ts", "first"), entry_px=("entry_px", "first"),
        qty=("qty", "max"), entry_notional=("notional_usdt", "first"),
        sl=("sl", "first"), tp1=("tp1", "first"), tp2=("tp2", "first"),
        exit_time_utc=("exit_ts", "last"), exit_px=("exit_px", "last"),
        exit_qty=("exit_qty", "sum"), legs=("legs", "max"),
        exit_reason=("reason", lambda s: "+".join(str(x) for x in s)),
        gross_pnl=("gross_pnl", "sum"), entry_fee=("entry_commission", "first"),
        exit_fee=("exit_commission", "sum"), net_pnl=("net_pnl", "sum"),
        bars_held=("bars_held", "max"),
    )
    g["entry_bar"] = (g["entry_time_utc"] - BAR).dt.floor("15min")
    g["exit_bar"] = (g["exit_time_utc"] - BAR).dt.floor("15min")
    g["entry_ts_ms"] = (g["entry_time_utc"].astype("int64") // 1_000_000)
    g["exit_ts_ms"] = (g["exit_time_utc"].astype("int64") // 1_000_000)
    return g.sort_values("entry_time_utc").reset_index(drop=True)


def compare(live: pd.DataFrame, bt: pd.DataFrame, suffix: str, tol_bars: int = 1):
    rows = []
    used = set()
    bt = bt.sort_values("entry_time_utc")
    for _, l in live.iterrows():
        cand = bt[(bt["symbol"] == l["symbol"]) & (~bt.index.isin(used))].copy()
        if cand.empty:
            rows.append({"live_id": l["live_id"], "scenario": suffix, "symbol": l["symbol"], "matched": False})
            continue
        cand["dbar"] = (cand["entry_bar"] - l["entry_bar"]).dt.total_seconds() / 900
        best = cand[cand["dbar"].abs() <= tol_bars].sort_values("dbar", key=np.abs).head(1)
        if best.empty:
            rows.append({"live_id": l["live_id"], "symbol": l["symbol"], "matched": False,
                         "nearest_entry_bar": str(cand.sort_values("dbar", key=np.abs).iloc[0]["entry_bar"])})
            continue
        b = best.iloc[0]
        used.add(b.name)
        rows.append({
            "live_id": l["live_id"], "scenario": suffix, "symbol": l["symbol"], "matched": True,
            "live_side": l["side"], "bt_side": b["side"],
            "live_entry_time": l["entry_ts"], "bt_entry_time": b["entry_time_utc"],
            "entry_bar": l["entry_bar"], "bt_entry_bar": b["entry_bar"],
            "entry_dbar": (b["entry_bar"] - l["entry_bar"]).total_seconds() / 900,
            "entry_dmin": (b["entry_ts_ms"] - l["entry_ts_ms"]) / 60000,
            "live_entry_px": l["entry_px"], "bt_entry_px": b["entry_px"],
            "entry_px_bps": (b["entry_px"] - l["entry_px"]) / l["entry_px"] * 1e4,
            "live_qty": l["qty"], "bt_qty": b["qty"],
            "live_exit_time": l["exit_ts"], "bt_exit_time": b["exit_time_utc"],
            "exit_bar": l["exit_bar"], "bt_exit_bar": b["exit_bar"],
            "exit_dbar": (b["exit_bar"] - l["exit_bar"]).total_seconds() / 900,
            "exit_dmin": (b["exit_ts_ms"] - l["exit_ts_ms"]) / 60000 if pd.notna(l["exit_ts_ms"]) else np.nan,
            "live_exit_px": l["exit_px"], "bt_exit_px": b["exit_px"],
            "exit_px_bps": ((b["exit_px"] - l["exit_px"]) / l["exit_px"] * 1e4) if pd.notna(l["exit_px"]) and l["exit_px"] else np.nan,
            "live_exit_reason": l["reason"], "bt_exit_reason": b["exit_reason"],
            "reason_match": (str(l["reason"]).split("_")[0] in str(b["exit_reason"])),
            "live_pnl": l["pnl"], "bt_pnl": b["net_pnl"],
            "pnl_diff": (b["net_pnl"] - (l["pnl"] if pd.notna(l["pnl"]) else 0)),
        })
    cmp = pd.DataFrame(rows)
    if cmp.empty:
        return cmp, {}
    cmp.to_csv(OUT / f"compare_{suffix}.csv", index=False)
    m = cmp[cmp["matched"] == True]
    det = {
        "scenario": suffix,
        "live_trades": int(len(live)),
        "bt_roundtrips": int(len(bt)),
        "matched_entries_1bar": int(len(m)),
        "matched_pct": round(100 * len(m) / max(len(live), 1), 2),
        "side_match_pct": round(100 * float((m["live_side"] == m["bt_side"]).mean()), 2) if len(m) else 0,
        "exit_reason_match_pct": round(100 * float(m["reason_match"].mean()), 2) if len(m) else 0,
        "median_entry_dbar": float(m["entry_dbar"].median()) if len(m) else None,
        "median_entry_bps": round(float(m["entry_px_bps"].median()), 3) if len(m) else None,
        "mean_abs_entry_bps": round(float(m["entry_px_bps"].abs().mean()), 3) if len(m) else None,
        "median_exit_dbar": float(m["exit_dbar"].median()) if len(m) else None,
        "median_exit_bps": round(float(m["exit_px_bps"].median()), 3) if len(m) else None,
        "live_pnl_matched": round(float(m["live_pnl"].fillna(0).sum()), 2) if len(m) else 0,
        "bt_pnl_matched": round(float(m["bt_pnl"].sum()), 2) if len(m) else 0,
        "bt_total_net_pnl": round(float(bt["net_pnl"].sum()), 2),
        "extra_bt_roundtrips": int(len(bt) - len(m)),
    }
    return cmp, det


def main():
    live = load_live()
    live_out = live[["live_id", "symbol", "side", "entry_ts", "entry_px", "qty",
                     "exit_ts", "exit_px", "pnl", "reason"]].copy()
    live_out["entry_ts"] = live_out["entry_ts"].dt.strftime("%Y-%m-%d %H:%M:%S")
    live_out["exit_ts"] = live_out["exit_ts"].dt.strftime("%Y-%m-%d %H:%M:%S")
    live_out.to_csv(OUT / "live_trades_ledger.csv", index=False)

    summaries = []
    all_legs = []
    all_rt = []
    for s in SCENARIOS:
        df = load_scenario(s)
        if df.empty:
            continue
        legs = export_legs(df, s)
        all_legs.append(legs)
        rt = roundtrips(df)
        rt.to_csv(OUT / f"roundtrips_{s}.csv", index=False)
        all_rt.append(rt)
        _, det = compare(live, rt, s)
        summaries.append(det)
        print(json.dumps(det, ensure_ascii=False))
    if all_legs:
        pd.concat(all_legs, ignore_index=True).to_csv(OUT / "trades_detail_all.csv", index=False)
    if all_rt:
        pd.concat(all_rt, ignore_index=True).to_csv(OUT / "roundtrips_all.csv", index=False)
    if summaries:
        pd.DataFrame(summaries).to_csv(OUT / "compare_summary.csv", index=False)
        (OUT / "compare_summary.json").write_text(json.dumps(summaries, indent=2, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
