#!/usr/bin/env python3
"""Correlate daily volatility/index factors with the strategy's rolling trade win rate.

Trades are aggregated to round trips, net of entry+exit fees. Rolling windows follow
realisation order (exit_ts). Factor values are only used after their daily close is
available (available_at = date + 1 day), merged with a 1-day tolerance.
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

OUT = Path(__file__).resolve().parent
WINDOW = 20


def roundtrips(raw: pd.DataFrame) -> pd.DataFrame:
    g = raw.groupby(["symbol", "entry_ts"], as_index=False).agg(
        symbol=("symbol", "first"), entry_ts=("entry_ts", "first"),
        exit_ts=("exit_ts", "max"), qty=("qty", "max"),
        entry_px=("entry_px", "first"),
        gross_pnl=("pnl", "sum"),
        entry_fee=("entry_fee", "first"),
        exit_fee=("exit_fee", "sum"),
    )
    g["net_pnl"] = g["gross_pnl"] - g["entry_fee"] - g["exit_fee"]
    g["win"] = (g["net_pnl"] > 0).astype(float)
    return g.sort_values("exit_ts").reset_index(drop=True)


def main():
    raw = pd.read_csv(OUT / "trades_long_binance.csv", parse_dates=["entry_ts", "exit_ts"])
    t = roundtrips(raw)
    t["roll_prev20"] = t["win"].rolling(WINDOW, min_periods=WINDOW).mean()
    fwd = t["win"][::-1].rolling(WINDOW, min_periods=WINDOW).mean()[::-1]
    t["roll_next20"] = fwd.shift(-1)  # i+1 .. i+20

    f = pd.read_parquet(OUT / "factors_daily.parquet")
    f["available_at"] = pd.to_datetime(f["available_at"], utc=True)
    f = f.sort_values("available_at")
    m = pd.merge_asof(t.sort_values("entry_ts"), f.drop(columns=["date"]),
                      left_on="entry_ts", right_on="available_at",
                      direction="backward", tolerance=pd.Timedelta("1D"),
                      allow_exact_matches=False)
    m.to_csv(OUT / "factor_winrate_trades.csv", index=False)

    factor_cols = [c for c in f.columns if c not in ("date", "available_at")]
    rows = []
    for c in factor_cols:
        x = m[[c, "roll_prev20", "roll_next20"]].dropna()
        if len(x) < 60 or x[c].nunique() < 5:
            continue
        rows.append({
            "factor": c, "n": len(x), "n_eff": round(len(x) / WINDOW, 1),
            "pearson_prev20": round(float(x[c].corr(x["roll_prev20"], method="pearson")), 4),
            "spearman_prev20": round(float(x[c].corr(x["roll_prev20"], method="spearman")), 4),
            "spearman_next20": round(float(x[c].corr(x["roll_next20"], method="spearman")), 4),
        })
    if rows:
        ic = pd.DataFrame(rows).sort_values("spearman_next20")
    else:
        ic = pd.DataFrame(columns=["factor", "n", "n_eff", "pearson_prev20",
                                   "spearman_prev20", "spearman_next20"])
    ic.to_csv(OUT / "factor_ic.csv", index=False)

    qrows = []
    for c in ic["factor"].tolist():
        x = m[[c, "roll_next20"]].dropna()
        if len(x) < 100:
            continue
        try:
            x["q"] = pd.qcut(x[c], 5, labels=False, duplicates="drop")
        except ValueError:
            continue
        for q, g in x.groupby("q"):
            qrows.append({"factor": c, "quintile": int(q) + 1, "n": len(g),
                          "mean_next20_win": round(float(g["roll_next20"].mean()), 4),
                          "mean_factor": round(float(g[c].mean()), 4)})
    pd.DataFrame(qrows).to_csv(OUT / "factor_quintiles.csv", index=False)

    base_win = float(t["win"].mean())
    prev_win = float(t["roll_prev20"].mean())
    lines = [
        "# 波动率/指数因子 × 策略滚动胜率",
        "",
        f"- 回合样本：{len(t)}（Binance 2024-01 → 2026-12，IF-1b + 冷却，净手续费）",
        f"- 全样本胜率：{base_win:.2%}；20 笔滚动胜率均值：{prev_win:.2%}",
        f"- 因子覆盖：{int(m[factor_cols].notna().any(axis=1).sum())} 笔交易匹配到至少一个日频因子",
        f"- 重叠窗口有效样本约 n/20；下表按未来 20 笔（i+1..i+20）计算 IC。",
        "",
        "| factor | n | n_eff | Spearman(prev20) | Spearman(next20) |",
        "|---|---:|---:|---:|---:|",
    ]
    for _, r in ic.iterrows():
        lines.append(f"| {r['factor']} | {int(r['n'])} | {r['n_eff']} | "
                     f"{r['spearman_prev20']:+.3f} | {r['spearman_next20']:+.3f} |")
    lines += ["", "## 解读", ""]
    if not ic.empty:
        top = ic.reindex(ic["spearman_next20"].abs().sort_values(ascending=False).index).head(8)
        for _, r in top.iterrows():
            lines.append(f"- `{r['factor']}`：与未来 20 笔胜率 "
                         f"{'正' if r['spearman_next20'] > 0 else '负'}相关（{r['spearman_next20']:+.3f}）。")
    lines.append("- 相关性是统计伴随，不是因果；重叠窗口与单一市场周期会使显著性被高估。")
    (OUT / "factor_winrate_report.md").write_text("\n".join(lines), encoding="utf-8")
    (OUT / "factor_winrate_summary.json").write_text(json.dumps({
        "roundtrips": len(t), "base_win": base_win, "rolling_win_mean": prev_win,
        "top_factors": (top[["factor", "spearman_next20"]].to_dict("records") if not ic.empty else []),
    }, indent=2, ensure_ascii=False), encoding="utf-8")
    print("\n".join(lines[:24]))


if __name__ == "__main__":
    main()
