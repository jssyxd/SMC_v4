#!/usr/bin/env python3
"""Cost-aware, compounded performance: fees + slippage, monthly IS/OOS, natural years, Monte Carlo."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

OUT = Path(__file__).resolve().parent
CT = {"BTCUSDT": 0.01, "ETHUSDT": 0.10, "SOLUSDT": 1.0, "BNBUSDT": 0.01}
INIT = 100_000.0
SLIP_BPS = 2.0
MC_PATHS = 10_000
SEED = 7


def roundtrips(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["ct_val"] = df["symbol"].map(CT)
    df["exit_notional"] = df["exit_px"] * df["exit_qty"] * df["ct_val"]
    g = df.groupby(["symbol", "entry_ts"], as_index=False).agg(
        symbol=("symbol", "first"), entry_ts=("entry_ts", "first"), exit_ts=("exit_ts", "max"),
        side=("side", "first"), qty=("qty", "max"), entry_px=("entry_px", "first"),
        exit_px=("exit_px", "last"), exit_qty=("exit_qty", "sum"),
        gross_pnl=("pnl", "sum"), entry_fee=("entry_fee", "first"),
        exit_fee=("exit_fee", "sum"), reason=("reason", lambda s: "+".join(map(str, s))),
        ct_val=("ct_val", "first"), exit_notional=("exit_notional", "sum"),
    )
    g["entry_notional"] = g["entry_px"] * g["qty"] * g["ct_val"]
    g["fees"] = g["entry_fee"] + g["exit_fee"]
    g["notional"] = g["entry_notional"] + g["exit_notional"]
    g["slip"] = g["notional"] * SLIP_BPS / 1e4
    g["net_pnl"] = g["gross_pnl"] - g["fees"] - g["slip"]
    # quantity-weighted exit price across partial legs
    w = df.groupby(["symbol", "entry_ts"]).apply(
        lambda x: (x["exit_px"] * x["exit_qty"]).sum() / x["exit_qty"].sum(), include_groups=False)
    g = g.merge(w.rename("exit_px_wavg").reset_index(), on=["symbol", "entry_ts"], how="left")
    g["exit_px"] = g["exit_px_wavg"]
    return g.sort_values("exit_ts").reset_index(drop=True)


def compound(df: pd.DataFrame) -> pd.DataFrame:
    eq = INIT
    rows = []
    for _, r in df.iterrows():
        before = max(eq, 0.0)
        pct = (r["net_pnl"] / before) if before > 0 else -1.0
        eq = max(0.0, before * (1 + pct))
        rows.append({**r.to_dict(), "equity_before": before, "return_pct": pct, "equity_after": eq})
    return pd.DataFrame(rows)


def monthly(df: pd.DataFrame) -> pd.DataFrame:
    d = df.copy()
    ts = pd.to_datetime(d["entry_ts"], utc=True)
    d["month"] = ts.dt.strftime("%Y-%m")
    d["bucket"] = np.where(ts.dt.day <= 15, "IS", "OOS")
    d["win"] = d["net_pnl"] > 0
    return d.groupby(["month", "bucket"]).agg(
        trades=("win", "size"), win_rate=("win", "mean"), net_pnl=("net_pnl", "sum")).reset_index()


def yearly(df: pd.DataFrame) -> pd.DataFrame:
    d = df.copy()
    d["year"] = pd.to_datetime(d["entry_ts"], utc=True).dt.year
    d["win"] = d["net_pnl"] > 0
    return d.groupby("year").agg(trades=("win", "size"), win_rate=("win", "mean"),
                                 net_pnl=("net_pnl", "sum")).reset_index()


def monte_carlo(df: pd.DataFrame, n_paths=MC_PATHS, seed=SEED):
    rng = np.random.default_rng(seed)
    r = df["return_pct"].to_numpy()
    n = len(r)
    idx = rng.integers(0, n, size=(n_paths, n))
    paths = r[idx]
    eq = INIT * np.cumprod(1 + paths, axis=1)
    eq = np.maximum(eq, 0.0)
    peak = np.maximum.accumulate(eq, axis=1)
    dd = (eq - peak) / peak
    final = eq[:, -1]
    return {
        "paths": n_paths, "trades_per_path": n,
        "final_p5": float(np.percentile(final, 5)),
        "final_p50": float(np.percentile(final, 50)),
        "final_p95": float(np.percentile(final, 95)),
        "max_dd_p50": float(np.percentile(dd.min(axis=1), 50)),
        "max_dd_p5": float(np.percentile(dd.min(axis=1), 5)),
        "prob_ruin_below_50pct": float((final < INIT * 0.5).mean()),
        "prob_loss": float((final < INIT).mean()),
    }


def main():
    raw = pd.read_csv(OUT / "trades_long_binance.csv", parse_dates=["entry_ts", "exit_ts"])
    rt = roundtrips(raw)
    eq = compound(rt)
    m = monthly(eq)
    y = yearly(eq)
    mc = monte_carlo(eq)
    out = {
        "trades": int(len(rt)), "initial_equity": INIT, "slippage_bps_per_side": SLIP_BPS,
        "gross_pnl": round(float(rt["gross_pnl"].sum()), 2),
        "fees": round(float(rt["fees"].sum()), 2),
        "slippage_cost": round(float(rt["slip"].sum()), 2),
        "net_pnl": round(float(rt["net_pnl"].sum()), 2),
        "net_pnl_compounded": round(float(eq["equity_after"].iloc[-1] - INIT), 2),
        "final_equity": round(float(eq["equity_after"].iloc[-1]), 2),
        "win_rate": round(float((rt["net_pnl"] > 0).mean()), 4),
        "max_drawdown_compounded": round(float((pd.concat([pd.Series([INIT]), eq["equity_after"]]) /
                                                  pd.concat([pd.Series([INIT]), eq["equity_after"]]).cummax() - 1).min()), 4),
        "monthly": m.to_dict("records"),
        "yearly": y.to_dict("records"),
        "monte_carlo": mc,
    }
    (OUT / "enhanced_metrics.json").write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    eq.to_csv(OUT / "equity_compounded.csv", index=False)
    m.to_csv(OUT / "monthly_is_oos.csv", index=False)
    y.to_csv(OUT / "yearly.csv", index=False)

    lines = [
        "# 成本 / 复利 / 样本内外 / 蒙特卡洛",
        "",
        f"- 回合数：{out['trades']}；滑点假设：{SLIP_BPS} bps/边",
        f"- 毛 PnL {out['gross_pnl']:,.2f}；手续费 {out['fees']:,.2f}；滑点 {out['slippage_cost']:,.2f}；净 {out['net_pnl']:,.2f}",
        f"- 复利终值 {out['final_equity']:,.2f}（净 {out['net_pnl_compounded']:,.2f}），胜率 {out['win_rate']:.2%}，复利最大回撤 {out['max_drawdown_compounded']:.2%}",
        "",
        "## 自然年",
        "",
        "| 年 | 交易 | 胜率 | 净 PnL |",
        "|---|---:|---:|---:|",
    ]
    for _, r in y.iterrows():
        lines.append(f"| {int(r['year'])} | {int(r['trades'])} | {r['win_rate']:.2%} | {r['net_pnl']:,.2f} |")
    lines += ["", "## 月度 IS（1–15）/ OOS（16–月末）", "", "| 月 | 段 | 交易 | 胜率 | 净 PnL |", "|---|---|---:|---:|---:|"]
    for _, r in m.iterrows():
        lines.append(f"| {r['month']} | {r['bucket']} | {int(r['trades'])} | {r['win_rate']:.2%} | {r['net_pnl']:,.2f} |")
    lines += ["", "## 蒙特卡洛（bootstrap，10k 路径）", "",
              f"- 终值 P5/P50/P95：{mc['final_p5']:,.0f} / {mc['final_p50']:,.0f} / {mc['final_p95']:,.0f}",
              f"- 最大回撤 P50/P5：{mc['max_dd_p50']:.2%} / {mc['max_dd_p5']:.2%}",
              f"- 亏损概率：{mc['prob_loss']:.2%}；腰斩概率：{mc['prob_ruin_below_50pct']:.2%}"]
    (OUT / "enhanced_metrics.md").write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({k: v for k, v in out.items() if k not in ("monthly", "yearly")}, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
