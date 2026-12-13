#!/usr/bin/env python3
"""Full-sample validation: CMC20 prior trend vs trade win rate / rolling win rate.

Inputs (defaults match the local data lake):
  --trades   per-trade backtest CSV (entry_ts, exit_ts, symbol, pnl, entry_fee, exit_fee)
  --cmc20    governed CMC20 15m parquet (timestamp ms, close)
  --outdir   where to write the joined CSV (default: this directory)

Outputs: fullsample_cmc20_joined.csv plus printed statistics.

Method notes:
  - CMC20 features are read from the last COMPLETED 15m bar at or before the event
    (merge_asof backward); trades past the CMC20 end are dropped, not forward-filled.
  - r1d = close/close[-96]-1, r35 = close/close[-336]-1 (15m bars).
  - Standard errors are clustered by entry day (multiple trades/day, overlapping holds).
  - Rolling win-rate overlap is handled by reporting non-overlapping subsamples too.
"""

import argparse
import numpy as np
import pandas as pd
from scipy import stats


def load_trades(path):
    t = pd.read_csv(path, parse_dates=["entry_ts", "exit_ts"])
    t["net"] = t["pnl"] - t["entry_fee"].fillna(0) - t["exit_fee"].fillna(0)
    t["win"] = (t["pnl"] > 0).astype(int)
    return t


def load_cmc20(path):
    cm = pd.read_parquet(path)
    cm["ts"] = pd.to_datetime(cm["timestamp"], unit="ms", utc=True)
    cm = cm.sort_values("ts").reset_index(drop=True)
    cm["bar_close"] = cm["ts"] + pd.Timedelta("15min")
    cm["r15"] = cm["close"].pct_change()
    cm["r1d"] = cm["close"].pct_change(96)
    cm["r35d"] = cm["close"].pct_change(336)
    cm["vol1d"] = cm["r15"].rolling(96).std()
    return cm[["bar_close", "close", "r15", "r1d", "r35d", "vol1d"]].dropna(subset=["r35d"])


def join_at(trades, feats, col):
    s = trades.copy()
    s["t"] = s[col]
    s = s.dropna(subset=["t"]).sort_values("t")
    out = pd.merge_asof(
        s, feats.sort_values("bar_close"), left_on="t", right_on="bar_close",
        direction="backward",
    )
    return out.sort_values("entry_ts").reset_index(drop=True)


def logit_cluster(df, xs, y="win"):
    X = [np.ones(len(df))]
    names = ["const"]
    for c in xs + ("t_yr",):
        X.append(df[c].values)
        names.append(c)
    for cat in sorted(df["symbol"].unique())[1:]:
        X.append((df["symbol"] == cat).astype(float).values)
        names.append("sym=" + cat)
    X = np.column_stack(X)
    yv = df[y].values.astype(float)
    b = np.zeros(X.shape[1])
    for _ in range(60):
        p = 1 / (1 + np.exp(-(X @ b)))
        W = p * (1 - p)
        step = np.linalg.solve(X.T @ (X * W[:, None]) + 1e-8 * np.eye(len(b)), X.T @ (yv - p))
        b += step
        if np.max(np.abs(step)) < 1e-9:
            break
    p = 1 / (1 + np.exp(-(X @ b)))
    W = p * (1 - p)
    u = yv - p
    Hinv = np.linalg.inv((X.T * W) @ X)
    groups = df["date"].astype("int64").values
    meat = np.zeros_like(Hinv)
    for g in np.unique(groups):
        i = groups == g
        s = X[i].T @ u[i]
        meat += np.outer(s, s)
    cov = Hinv @ meat @ Hinv
    se = np.sqrt(np.diag(cov))
    z = b / se
    return pd.DataFrame(
        {"coef": b, "se": se, "z": z, "p": 2 * (1 - stats.norm.cdf(np.abs(z)))},
        index=names,
    )


def new_ols(y, X, lag):
    X = np.asarray(X, float)
    y = np.asarray(y, float)
    n, k = X.shape
    b = np.linalg.lstsq(X, y, rcond=None)[0]
    e = y - X @ b
    inv = np.linalg.inv(X.T @ X)
    S = (X * e[:, None]).T @ (X * e[:, None])
    for lag_i in range(1, lag + 1):
        w = 1 - lag_i / (lag + 1)
        G = (X[lag_i:] * e[lag_i:, None]).T @ (X[:-lag_i] * e[:-lag_i, None])
        S += w * (G + G.T)
    cov = inv @ S @ inv
    se = np.sqrt(np.diag(cov))
    return b, se, 2 * (1 - stats.t.cdf(np.abs(b / se), n - k)), n


def wilson(k, n, z=1.96):
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * np.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return 100 * (c - h), 100 * (c + h)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--trades", default="W:/database/05_backtests/factor_lab/trades_long_binance.csv")
    ap.add_argument("--cmc20", default="W:/database/03_governed_lake/v2_parquet_lake/crypto_indices/CMC20/15m/CMC20_15m_governed.parquet")
    ap.add_argument("--outdir", default=".")
    args = ap.parse_args()

    t = load_trades(args.trades)
    cm = load_cmc20(args.cmc20)
    m = join_at(t, cm, "entry_ts")
    m = m.dropna(subset=["r15", "r1d", "r35d", "vol1d"])
    m = m[m["t"] <= cm["bar_close"].max()].reset_index(drop=True)
    m["date"] = m["entry_ts"].dt.floor("D")
    m["t_yr"] = (m["entry_ts"] - m["entry_ts"].min()).dt.total_seconds() / (365.25 * 86400)
    m["r1d_pct"] = m["r1d"] * 100
    m["r35_pct"] = m["r35d"] * 100
    m["vol_pct"] = m["vol1d"] * 100
    keep = [
        "symbol", "entry_ts", "exit_ts", "pnl", "entry_fee", "exit_fee", "net", "win",
        "t", "bar_close", "close", "r15", "r1d", "r35d", "vol1d",
        "date", "t_yr", "r1d_pct", "r35_pct", "vol_pct",
    ]
    m[keep].to_csv(f"{args.outdir}/fullsample_cmc20_joined.csv", index=False)

    print(f"n={len(m)}  {m.entry_ts.min().date()} -> {m.entry_ts.max().date()}  win={100*m.win.mean():.2f}%  net={m.net.sum():.0f}")
    for col in ("r1d_pct", "r35_pct"):
        r = stats.pearsonr(m[col], m.win)
        print(f"win~{col}: r={r.statistic:+.4f} p={r.pvalue:.3f}")
    for w in (20, 100):
        wr = m.win.rolling(w).mean() * 100
        for step in (1, w):
            idx = np.arange(w - 1, len(m), step)
            d = pd.DataFrame({"x": m.r1d_pct.values[idx], "y": wr.values[idx]}).dropna()
            r = stats.pearsonr(d.x, d.y)
            print(f"WR{w} step={step}: r={r.statistic:+.3f} p={r.pvalue:.1e} n={len(d)}")

    for xs in [("r1d_pct",), ("r35_pct",), ("r1d_pct", "r35_pct", "vol_pct")]:
        print("\nlogit", xs)
        print(logit_cluster(m, xs).loc[list(xs)].round(5).to_string())

    day = m.groupby("date").agg(n=("win", "size"), wr=("win", "mean"), x=("r1d_pct", "mean"))
    day = day[day.n >= 3]
    b, se, p, n = new_ols(day.wr.values * 100, np.column_stack([np.ones(len(day)), day.x.values]), 5)
    print(f"\ndaily WR~trend NW(5): slope={b[1]:.3f}pp/1pp se={se[1]:.3f} p={p[1]:.3f} days={n}")

    pos = m[m.r1d_pct > 0]
    neg = m[m.r1d_pct <= 0]
    print(f"filter up: n={len(pos)} wr={100*pos.win.mean():.2f}% net/trade={pos.net.mean():.1f}")
    print(f"filter down: n={len(neg)} wr={100*neg.win.mean():.2f}% net/trade={neg.net.mean():.1f}")

    for q in range(5):
        g = m[pd.qcut(m.r1d_pct, 5, labels=False) == q]
        lo, hi = wilson(int(g.win.sum()), len(g))
        print(f"Q{q+1} r1d n={len(g)} wr={100*g.win.mean():.2f}% CI=[{lo:.1f},{hi:.1f}] net={g.net.sum():.0f}")


if __name__ == "__main__":
    main()
