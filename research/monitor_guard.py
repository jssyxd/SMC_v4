#!/usr/bin/env python3
"""Rolling win-rate kill switch and monthly IS/OOS retraining gate.

Rules
-----
* Halt: last 30 closed rounds SL/loss rate >= 50% (equivalently win rate <= 50%)
  -> flatten & take the strategy offline. Boundary included.
* Retrain gate: after retraining, accept the new model only if
    IS  (day 1-15 of each month) win rate >= 55%
    OOS (day 16-end of each month) win rate >= 55%.
"""
from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

WINDOW = 30
HALT_AT_OR_BELOW = 0.50
RETRAIN_MIN = 0.55
MIN_TRADES = 20


@dataclass
class GuardState:
    window: int = WINDOW
    halt_at_or_below: float = HALT_AT_OR_BELOW
    wins: list | None = None

    def __post_init__(self):
        self.wins = list(self.wins or [])

    def update(self, pnl: float) -> dict:
        self.wins.append(1 if pnl > 0 else 0)
        if len(self.wins) > self.window:
            self.wins.pop(0)
        rate = sum(self.wins) / len(self.wins) if self.wins else None
        halt = bool(rate is not None and len(self.wins) >= self.window and rate <= self.halt_at_or_below)
        return {"n": len(self.wins), "win_rate": rate, "halt": halt}


def rolling_winrate(pnls, window: int = WINDOW):
    s = pd.Series([1 if p > 0 else 0 for p in pnls], dtype=float)
    return s.rolling(window, min_periods=window).mean()


def monthly_is_oos(df: pd.DataFrame, ts_col: str = "entry_ts") -> pd.DataFrame:
    d = df.copy()
    ts = pd.to_datetime(d[ts_col], utc=True)
    d["month"] = ts.dt.strftime("%Y-%m")
    d["is_oos"] = ["IS" if x <= 15 else "OOS" for x in ts.dt.day]
    d["win"] = (d["pnl"] > 0).astype(float)
    g = d.groupby(["month", "is_oos"]).agg(trades=("win", "size"), win_rate=("win", "mean"),
                                           net_pnl=("pnl", "sum")).reset_index()
    return g


def retrain_gate(is_trades: pd.DataFrame, oos_trades: pd.DataFrame,
                 min_win: float = RETRAIN_MIN, min_trades: int = MIN_TRADES) -> dict:
    is_win = float((is_trades["pnl"] > 0).mean()) if len(is_trades) else 0.0
    oos_win = float((oos_trades["pnl"] > 0).mean()) if len(oos_trades) else 0.0
    ok = (len(is_trades) >= min_trades and len(oos_trades) >= min_trades
          and is_win >= min_win and oos_win >= min_win)
    return {"is_trades": len(is_trades), "oos_trades": len(oos_trades),
            "is_win": round(is_win, 4), "oos_win": round(oos_win, 4),
            "pass": bool(ok), "min_win": min_win, "min_trades": min_trades}


def _roundtrips(df: pd.DataFrame) -> pd.DataFrame:
    g = df.groupby(["symbol", "entry_ts"], as_index=False).agg(
        symbol=("symbol", "first"), entry_ts=("entry_ts", "first"),
        exit_ts=("exit_ts", "max"), gross=("pnl", "sum"),
        entry_fee=("entry_fee", "first"), exit_fee=("exit_fee", "sum"))
    g["pnl"] = g["gross"] - g["entry_fee"] - g["exit_fee"]
    return g.sort_values("exit_ts").reset_index(drop=True)


def evaluate_trades(df: pd.DataFrame) -> dict:
    df = _roundtrips(df)
    rates = rolling_winrate(df["pnl"].tolist())
    last = rates.dropna()
    halt = bool(len(last) and last.iloc[-1] <= HALT_AT_OR_BELOW)
    ts = pd.to_datetime(df["entry_ts"], utc=True)
    is_df = df[ts.dt.day <= 15]
    oos_df = df[ts.dt.day >= 16]
    gate = retrain_gate(is_df, oos_df)
    return {
        "trades": len(df),
        "last30_win_rate": float(last.iloc[-1]) if len(last) else None,
        "halt_now": halt,
        "is_win": gate["is_win"], "oos_win": gate["oos_win"],
        "retrain_gate_pass": gate["pass"],
        "monthly": monthly_is_oos(df).to_dict("records"),
    }


def selftest():
    g = GuardState()
    for pnl in [1] * 15 + [-1] * 14:
        st = g.update(pnl)
    assert st["halt"] is False, st
    st = g.update(-1)  # 15 wins / 30 rounds = 50% win rate, 15 SL/loss -> halt
    assert st["halt"] is True and st["win_rate"] == 0.5, st
    g2 = GuardState()
    for pnl in [-1] * 30:
        st2 = g2.update(pnl)
    assert st2["halt"] is True, st2
    is_df = pd.DataFrame({"pnl": [1, 1, -1, 1, 1] * 10})
    oos_df = pd.DataFrame({"pnl": [1, 1, 1, -1, 1] * 10})
    assert retrain_gate(is_df, oos_df)["pass"] is True
    bad = pd.DataFrame({"pnl": [-1, 1, -1, -1, 1] * 10})
    assert retrain_gate(bad, bad)["pass"] is False
    print("selftest ok")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--trades", default="trades_long_binance.csv")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    p = Path(a.trades)
    df = pd.read_csv(p, parse_dates=["entry_ts", "exit_ts"])
    out = evaluate_trades(df)
    (p.parent / "monitor_status.json").write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({k: v for k, v in out.items() if k != "monthly"}, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
