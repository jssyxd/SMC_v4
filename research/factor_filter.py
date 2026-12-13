#!/usr/bin/env python3
"""Apply volatility factors as trade filters (in-sample ranking + 2024 -> 2025+ holdout)."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

OUT = Path(__file__).resolve().parent
NEG = ["CMC20_vol_20", "DVOL_ETH_close", "DVOL_ETH_pct_252"]  # higher -> lower future win rate
POS = ["DVOL_BTC_chg_5d"]


def stats(df: pd.DataFrame) -> dict:
    if len(df) == 0:
        return {"trades": 0, "win_rate": None, "net_pnl": 0.0}
    return {"trades": int(len(df)), "win_rate": round(float((df["net_pnl"] > 0).mean()), 4),
            "net_pnl": round(float(df["net_pnl"].sum()), 2)}


def main():
    m = pd.read_csv(OUT / "factor_winrate_trades.csv", parse_dates=["entry_ts", "exit_ts"])
    m = m[m["entry_ts"] < pd.Timestamp("2026-12-13", tz="UTC")].copy()
    m["year"] = m["entry_ts"].dt.year
    base = stats(m)
    rows = [{"filter": "all", **base}]

    for f in NEG + POS:
        x = m[[f, "net_pnl", "entry_ts"]].dropna()
        if len(x) < 500:
            continue
        x["q"] = pd.qcut(x[f], 5, labels=False, duplicates="drop")
        for q in [0, 4]:
            sub = x[x["q"] == q]
            rows.append({"filter": f"{f}_Q{q+1}", **stats(sub)})

    # composite: lower vol/level is better
    z = pd.DataFrame(index=m.index)
    for f in NEG:
        if f in m:
            z[f] = -(m[f] - m[f].mean()) / (m[f].std() + 1e-9)
    for f in POS:
        if f in m:
            z[f] = (m[f] - m[f].mean()) / (m[f].std() + 1e-9)
    m["composite"] = z.mean(axis=1, skipna=True)

    # 2024 IS selection: threshold = 60th percentile of composite
    is_mask = m["year"] == 2024
    thr = float(m.loc[is_mask, "composite"].quantile(0.60))
    m["filtered"] = m["composite"] >= thr
    rows.append({"filter": "composite_top40_IS_threshold", **stats(m[m["filtered"]])})
    rows.append({"filter": "composite_bottom40", **stats(m[~m["filtered"]])})

    # holdout 2025-2026 using the 2024 threshold
    oos = m[m["year"] >= 2025]
    rows.append({"filter": "OOS2025+ all", **stats(oos)})
    rows.append({"filter": "OOS2025+ filtered", **stats(oos[oos["filtered"]])})
    res = pd.DataFrame(rows)
    res.to_csv(OUT / "factor_filter_results.csv", index=False)

    def gate(df):
        ts = pd.to_datetime(df["entry_ts"], utc=True)
        is_d = df[ts.dt.day <= 15]
        oos_d = df[ts.dt.day >= 16]
        return {
            "is_trades": len(is_d), "is_win": round(float((is_d["net_pnl"] > 0).mean()), 4) if len(is_d) else None,
            "oos_trades": len(oos_d), "oos_win": round(float((oos_d["net_pnl"] > 0).mean()), 4) if len(oos_d) else None,
        }

    out = {"baseline": base, "composite_threshold_2024": thr,
           "filtered_all": stats(m[m["filtered"]]),
           "filtered_oos_2025": stats(oos[oos["filtered"]]),
           "gate_baseline": gate(m), "gate_filtered": gate(m[m["filtered"]])}
    (OUT / "factor_filter_summary.json").write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")

    lines = ["# 因子过滤推演（波动率/指数）", "",
             f"- 基准：{base['trades']} 回合，胜率 {base['win_rate']:.2%}，净 {base['net_pnl']:,.2f}",
             f"- 复合因子：`-z(CMC20_vol_20) - z(DVOL_ETH_close) - z(DVOL_ETH_pct_252) + z(DVOL_BTC_chg_5d)`",
             f"- 2024 样本内阈值（60 分位）：{thr:.3f}", "",
             "| 过滤 | 交易 | 胜率 | 净 PnL |", "|---|---:|---:|---:|"]
    for _, r in res.iterrows():
        wr = f"{r['win_rate']:.2%}" if pd.notna(r["win_rate"]) else "-"
        lines.append(f"| {r['filter']} | {int(r['trades'])} | {wr} | {r['net_pnl']:,.2f} |")
    lines += ["", "## 结论", "",
              f"- 2025-2026 样本外：过滤后 {out['filtered_oos_2025']['trades']} 笔，"
              f"胜率 {out['filtered_oos_2025']['win_rate']:.2%}，净 {out['filtered_oos_2025']['net_pnl']:,.2f}；"
              f"未过滤 {stats(oos)['win_rate']:.2%}。",
              "- 该过滤只使用 2024 数据选阈值，2025+ 为真实样本外。"]
    (OUT / "factor_filter_report.md").write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps(out, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
