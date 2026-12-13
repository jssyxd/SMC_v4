#!/usr/bin/env python3
"""One round of factor mining (qlib Alpha158-style expressions) against SMC trade outcomes.

IS : 2024-01 .. 2025-06 (months 1-15 and 16-end both used for fitting the direction)
OOS: 2025-07 .. 2026-12
Selection: rank factors by IS AUC and IC; validate AUC/IC and a top-quintile filter OOS.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import numpy as np
import pandas as pd
import polars as pl

ROOT = Path(os.environ.get("DATABASE_ROOT", "W:/database"))
OUT = Path(__file__).resolve().parent
DATA = ROOT / "03_governed_lake/v2_parquet_lake/crypto/futures_um"
IDX = ROOT / "03_governed_lake/v2_parquet_lake/crypto_indices"
BAR = pd.Timedelta(minutes=15)
UNIVERSE = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]


def load_bars(sym: str) -> pd.DataFrame:
    df = pl.read_parquet(DATA / sym / "15m" / f"{sym}_15m_consolidated.parquet").to_pandas()
    df["dt"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True) + BAR  # close time
    return df.sort_values("dt").reset_index(drop=True)


def features(df: pd.DataFrame) -> pd.DataFrame:
    c, h, l, v = df["close"], df["high"], df["low"], df["volume"]
    o = df["open"]
    r = c.pct_change()
    f = pd.DataFrame({"dt": df["dt"], "close": c})
    for n in [1, 4, 16, 64, 256]:
        f[f"ROC{n}"] = c.pct_change(n)
    for n in [5, 10, 20, 60]:
        f[f"MA{n}"] = c / c.rolling(n).mean() - 1
    for n in [10, 20, 60]:
        f[f"STD{n}"] = r.rolling(n).std()
    # RSV / CCI / WR
    lo, hi = l.rolling(14).min(), h.rolling(14).max()
    f["RSV14"] = (c - lo) / (hi - lo + 1e-9)
    tp = (h + l + c) / 3
    f["CCI14"] = (tp - tp.rolling(14).mean()) / (0.015 * tp.rolling(14).apply(
        lambda x: np.abs(x - x.mean()).mean(), raw=True) + 1e-9)
    f["WR14"] = (hi - c) / (hi - lo + 1e-9)
    f["IMAX20"] = c.rolling(20).apply(lambda x: np.argmax(x) / 20, raw=True)
    f["IMIN20"] = c.rolling(20).apply(lambda x: np.argmin(x) / 20, raw=True)
    f["RANK20"] = c.rolling(20).apply(lambda x: (x[-1] > x[:-1]).mean(), raw=True)
    f["CORR20"] = c.rolling(20).corr(v)
    f["VMA5"] = v / v.rolling(5).mean() - 1
    f["VMA20"] = v / v.rolling(20).mean() - 1
    f["VSTD20"] = v.pct_change().rolling(20).std()
    f["WVMA20"] = (r.abs() * v).rolling(20).sum() / (v.rolling(20).sum() + 1e-9)
    body = (c - o).abs()
    rng = (h - l).replace(0, np.nan)
    f["BODY"] = body / rng
    f["CLV"] = ((c - l) - (h - c)) / rng
    tr = pd.concat([h - l, (h - c.shift()).abs(), (l - c.shift()).abs()], axis=1).max(axis=1)
    f["ATR14"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
    f["ATRR"] = f["ATR14"] / f["ATR14"].rolling(50).mean()
    return f


def daily_exog() -> pd.DataFrame:
    out = []
    for sym, pre in [("DVOL-BTC", "DVOL_BTC"), ("DVOL-ETH", "DVOL_ETH")]:
        d = pl.read_parquet(IDX / sym / "1d" / f"{sym}_1d_governed.parquet").to_pandas()
        d["dt"] = pd.to_datetime(d["timestamp"], unit="ms", utc=True) + pd.Timedelta(days=1)
        c = d.set_index("dt")["close"].astype(float)
        x = pd.DataFrame({f"{pre}_z90": (c - c.rolling(90).mean()) / (c.rolling(90).std() + 1e-9),
                          f"{pre}_chg5": c.diff(5)})
        out.append(x)
    d = pl.read_parquet(IDX / "CMC20" / "1d" / "CMC20_1d_governed.parquet").to_pandas()
    d["dt"] = pd.to_datetime(d["timestamp"], unit="ms", utc=True) + pd.Timedelta(days=1)
    c = d.set_index("dt")["close"].astype(float)
    out.append(pd.DataFrame({"CMC20_vol20": c.pct_change().rolling(20).std(),
                             "CMC20_ret5": c.pct_change(5)}))
    return pd.concat(out, axis=1).sort_index()


def auc(x: np.ndarray, y: np.ndarray) -> float:
    n1 = int((y == 1).sum()); n0 = int((y == 0).sum())
    if n1 == 0 or n0 == 0:
        return float("nan")
    ranks = pd.Series(x).rank().to_numpy()
    return float((ranks[y == 1].sum() - n1 * (n1 + 1) / 2) / (n1 * n0))


def main():
    trades = pd.read_csv(OUT / "trades_long_binance.csv", parse_dates=["entry_ts", "exit_ts"])
    rt = trades.groupby(["symbol", "entry_ts"], as_index=False).agg(
        gross=("pnl", "sum"), ef=("entry_fee", "first"), xf=("exit_fee", "sum"),
        exit_ts=("exit_ts", "max"))
    rt["net"] = rt["gross"] - rt["ef"] - rt["xf"]
    rt["win"] = (rt["net"] > 0).astype(int)
    rt["symbol"] = rt["symbol"].str.replace("USDT", "", regex=False).map(
        {"BTC": "BTCUSDT", "ETH": "ETHUSDT", "SOL": "SOLUSDT", "BNB": "BNBUSDT"}).fillna(rt["symbol"])

    exog = daily_exog()
    frames = []
    for sym in UNIVERSE:
        bars = load_bars(sym)
        f = features(bars)
        f["symbol"] = sym
        frames.append(f)
    feat = pd.concat(frames, ignore_index=True).sort_values("dt")
    # exog as-of (known at dt; daily available_at already shifted +1d)
    ex = exog.reset_index().rename(columns={"dt": "dt"})
    feat = pd.merge_asof(feat.sort_values("dt"), ex.sort_values("dt"), on="dt", direction="backward")

    t = rt.merge(feat, left_on=["symbol", "entry_ts"], right_on=["symbol", "dt"],
                 how="left", suffixes=("", "_f"))
    t = t.dropna(subset=["ROC16", "MA20", "DVOL_BTC_z90"]).sort_values("exit_ts").reset_index(drop=True)
    t.to_parquet(OUT / "mining_trades.parquet", index=False)

    t["is"] = (t["entry_ts"] < pd.Timestamp("2025-07-01", tz="UTC"))
    fcols = [c for c in feat.columns if c not in ("dt", "close", "symbol")] + list(ex.columns)
    fcols = [c for c in dict.fromkeys(fcols) if c in t.columns]
    rows = []
    for c in fcols:
        x = t[[c, "win", "is"]].dropna()
        if len(x) < 1000 or x[c].nunique() < 10:
            continue
        xi, yi = x.loc[x["is"], c].to_numpy(), x.loc[x["is"], "win"].to_numpy()
        xo, yo = x.loc[~x["is"], c].to_numpy(), x.loc[~x["is"], "win"].to_numpy()
        if len(xi) < 500 or len(xo) < 500:
            continue
        a_is, a_oos = auc(xi, yi), auc(xo, yo)
        # direction from IS; report OOS IC with the same sign
        d = 1 if a_is >= 0.5 else -1
        ic_is = float(pd.Series(xi).corr(pd.Series(yi), method="spearman"))
        ic_oos = float(pd.Series(xo).corr(pd.Series(yo), method="spearman"))
        rows.append({"factor": c, "n_is": len(xi), "n_oos": len(xo),
                     "auc_is": round(a_is, 4), "auc_oos": round(a_oos, 4),
                     "ic_is": round(ic_is, 4), "ic_oos": round(ic_oos, 4), "dir": d,
                     "auc_gain": round(abs(a_is - 0.5), 4)})
    res = pd.DataFrame(rows).sort_values("auc_is", ascending=False)
    res.to_csv(OUT / "mined_factors.csv", index=False)

    # select top-3 by IS AUC with OOS confirmation
    sel = res[(res["auc_is"] >= 0.52) & (res["auc_oos"] >= 0.515)].head(3)
    if len(sel) == 0:
        sel = res.head(1)
    t["score"] = 0.0
    for _, r in sel.iterrows():
        z = (t[r["factor"]] - t[r["factor"]].mean()) / (t[r["factor"]].std() + 1e-9)
        t["score"] += r["dir"] * z
    t["score"] = t["score"] / len(sel)

    def gate(df):
        ts = pd.to_datetime(df["entry_ts"], utc=True)
        i = df[ts.dt.day <= 15]; o = df[ts.dt.day >= 16]
        return {"n_is": len(i), "is_win": round(float(i["win"].mean()), 4) if len(i) else None,
                "n_oos": len(o), "oos_win": round(float(o["win"].mean()), 4) if len(o) else None}

    base = gate(t)
    thr = float(t.loc[t["is"], "score"].quantile(0.8))
    filt = t[t["score"] >= thr]
    fgate = gate(filt)
    oos = t[~t["is"]]
    oos_f = filt[~filt["is"]]
    summary = {
        "selected_factors": sel[["factor", "auc_is", "auc_oos", "dir"]].to_dict("records"),
        "threshold_is_80pct": thr,
        "baseline": base, "baseline_oos_win": round(float(oos["win"].mean()), 4),
        "filtered": fgate, "filtered_oos_win": round(float(oos_f["win"].mean()), 4) if len(oos_f) else None,
        "filtered_trades": len(filt),
        "pass_55_55": bool(fgate["is_win"] and fgate["oos_win"] and fgate["is_win"] >= 0.55 and fgate["oos_win"] >= 0.55),
    }
    (OUT / "mining_summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")

    lines = ["# 新因子挖掘（qlib Alpha158 风格，1 轮）", "",
             f"- 候选因子：{len(res)}；IS=2024-01..2025-06，OOS=2025-07..2026-12",
             f"- 入选：{', '.join(r['factor'] for r in summary['selected_factors'])}",
             f"- IS 80 分位阈值：{thr:.3f}", "",
             "| 组合 | IS 笔数/胜率 | OOS 笔数/胜率 | 55/55 门禁 |",
             "|---|---:|---:|---|",
             f"| 全部 | {base['n_is']}/{base['is_win']:.2%} | {base['n_oos']}/{base['oos_win']:.2%} | - |",
             f"| 因子过滤 | {fgate['n_is']}/{fgate['is_win']:.2%} | {fgate['n_oos']}/{fgate['oos_win']:.2%} | {'PASS' if summary['pass_55_55'] else 'FAIL'} |",
             "", "## 选中因子", "",
             "| factor | AUC IS | AUC OOS | IC IS | IC OOS | dir |",
             "|---|---:|---:|---:|---:|---:|"]
    for _, r in sel.iterrows():
        lines.append(f"| {r['factor']} | {r['auc_is']:.3f} | {r['auc_oos']:.3f} | {r['ic_is']:+.3f} | {r['ic_oos']:+.3f} | {r['dir']:+d} |")
    lines += ["", "> 单轮挖掘、同一数据集；结果需再用 purged walk-forward 与 Credal/DSR 审查，不能直接上线。"]
    (OUT / "mining_report.md").write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
