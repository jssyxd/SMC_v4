#!/usr/bin/env python3
"""Feature/signal parity: replay SMCFeatures over lake bars and compare to log SIGNAL lines."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import pandas as pd

from smc_core import EvidentialFilter, SYMBOLS, load_bars
from smc_backtest import MATRIX, RESTARTS, START_NS, WARMUP, build_warmups

OUT = Path(os.environ.get("DATABASE_ROOT", "W:/database")) / "05_backtests/smc_matrix_v2"


def replay(symbol: str, pullback_mult: float = 0.5):
    df = load_bars(symbol)
    t0 = pd.Timestamp(START_NS, unit="ns", tz="UTC")
    f = None
    seg = 0
    next_restart = 0
    # initial warmup
    from smc_core import SMCFeatures
    f = SMCFeatures(pullback_mult=pullback_mult)
    for r in WARMUP[(symbol, 0)]:
        f.update(r["open"], r["high"], r["low"], r["close"], r["volume"])
    filt = EvidentialFilter(0.35, 0.40)
    rows = []
    for r in df[df["close_time"] > t0].itertuples():
        ts_ns = int(r.close_time.timestamp() * 1e9)
        while next_restart < len(RESTARTS) and ts_ns > RESTARTS[next_restart]:
            idx = next_restart + 1
            f = SMCFeatures(pullback_mult=pullback_mult)
            for w in WARMUP[(symbol, idx)]:
                f.update(w["open"], w["high"], w["low"], w["close"], w["volume"])
            next_restart = idx
            seg = idx
        f.update(r.open, r.high, r.low, r.close, r.volume)
        ft = f.compute()
        sl, ss = ft["score_long"], ft["score_short"]
        d, sc = 0, 0.0
        if sl >= MATRIX[symbol]["min_score"] and sl > ss:
            d, sc = 1, sl
        elif ss >= MATRIX[symbol]["min_score"] and ss > sl:
            d, sc = -1, ss
        g = filt.evaluate(sl / 10.0, ss / 10.0)
        rows.append({
            "symbol": symbol, "ts": r.close_time, "seg": seg,
            "close": ft["close"], "ema20": ft["ema_fast"], "ema50": ft["ema_slow"],
            "atr": ft["atr"], "atr_ratio": ft["atr_ratio"], "vol_ratio": ft["vol_ratio"],
            "clv": ft["clv"], "score_long": sl, "score_short": ss,
            "direction": "LONG" if d == 1 else ("SHORT" if d == -1 else ""),
            "score": sc, "u": round(g["u"], 3), "C": round(g["C"], 3), "passed": g["passed"],
        })
    return pd.DataFrame(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pullback", type=float, default=0.5)
    a = ap.parse_args()
    for s in SYMBOLS:
        build_warmups(s)
    bars = pd.concat([replay(s, a.pullback) for s in SYMBOLS], ignore_index=True)
    bars["bar"] = bars["ts"].dt.floor("15min")
    bars.to_parquet(OUT / f"feature_replay_pb{a.pullback:.2f}.parquet", index=False)

    live = pd.read_csv(OUT / "live_signals.csv", parse_dates=["ts"])
    live["bar"] = live["ts"].dt.floor("15min")
    beats = pd.read_csv(OUT / "live_heartbeats.csv", parse_dates=["ts"])
    beats["bar"] = beats["ts"].dt.floor("15min")
    beats = beats.sort_values("ts")

    m = live.merge(bars, left_on=["symbol", "bar"], right_on=["symbol", "bar"],
                   how="left", suffixes=("_live", "_bt"))
    live_bars = m["direction_bt"].notna()
    strict = (
        live_bars
        & (m["direction_live"] == m["direction_bt"])
        & (m["score_live"] == m["score_bt"])
        & (m["passed_live"] == m["passed_bt"])
    )
    dir_ok = live_bars & (m["direction_live"] == m["direction_bt"])
    gate_ok = live_bars & (m["passed_live"] == m["passed_bt"])
    det = {
        "live_signal_events": int(len(live)),
        "reproduced_bar_available": int(live_bars.sum()),
        "strict_signal_match": int(strict.sum()),
        "direction_match": int(dir_ok.sum()),
        "gate_match": int(gate_ok.sum()),
        "missing_in_replay": int((~live_bars).sum()),
        "strict_pct": round(100 * strict.sum() / max(live_bars.sum(), 1), 2),
        "direction_pct": round(100 * dir_ok.sum() / max(live_bars.sum(), 1), 2),
        "score_abs_diff_median": float((m.loc[live_bars, "score_bt"] - m.loc[live_bars, "score_live"]).abs().median()),
        "u_abs_diff_median": float((m.loc[live_bars, "u_bt"] - m.loc[live_bars, "u_live"]).abs().median()),
        "C_abs_diff_median": float((m.loc[live_bars, "C_bt"] - m.loc[live_bars, "C_live"]).abs().median()),
    }

    # extra signals: bars where the log had no signal and the live strategy was flat
    flat = beats[~beats["in_pos"] & ~beats["pending"]][["symbol", "bar"]].drop_duplicates()
    flat["live_flat"] = True
    bt_sig = bars[bars["direction"] != ""][["symbol", "bar", "direction", "score", "passed"]]
    excl = bt_sig.merge(live[["symbol", "bar"]], on=["symbol", "bar"], how="inner")
    extra = bt_sig.merge(excl, on=["symbol", "bar", "direction", "score", "passed"], how="left", indicator=True)
    extra = extra[extra["_merge"] == "left_only"]
    extra = extra.merge(flat, on=["symbol", "bar"], how="inner")
    det["extra_signals_while_live_flat"] = int(len(extra))
    det["extra_rows"] = extra.head(25).astype(str).to_dict("records")

    m_out = m.copy()
    m_out["strict_match"] = strict
    m_out.to_csv(OUT / "signal_parity_detail.csv", index=False)
    det["pullback_mult"] = a.pullback
    (OUT / f"signal_parity_pb{a.pullback:.2f}.json").write_text(json.dumps(det, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({k: v for k, v in det.items() if k != "extra_rows"}, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
