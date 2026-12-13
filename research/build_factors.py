#!/usr/bin/env python3
"""Build daily volatility / index factors from the governed index lake."""
from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pandas as pd
import polars as pl

ROOT = Path(os.environ.get("DATABASE_ROOT", "W:/database"))
IDX = ROOT / "03_governed_lake/v2_parquet_lake/crypto_indices"
OUT = Path(__file__).resolve().parent


def load_1d(symbol: str) -> pd.DataFrame:
    p = IDX / symbol / "1d" / f"{symbol}_1d_governed.parquet"
    df = pl.read_parquet(p).to_pandas()
    df["dt"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
    return df.set_index("dt")[["open", "high", "low", "close"]].sort_index()


def load_cmc_daily() -> pd.DataFrame:
    p = IDX / "CMC20" / "1d" / "CMC20_1d_governed.parquet"
    df = pl.read_parquet(p).to_pandas()
    df["dt"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
    return df.set_index("dt")[["open", "high", "low", "close"]].sort_index()


def add_common(df: pd.DataFrame, prefix: str) -> pd.DataFrame:
    c = df["close"].astype(float)
    out = pd.DataFrame(index=df.index)
    out[f"{prefix}_close"] = c
    out[f"{prefix}_ret_1d"] = c.pct_change()
    out[f"{prefix}_ret_7d"] = c.pct_change(7)
    out[f"{prefix}_ret_30d"] = c.pct_change(30)
    out[f"{prefix}_z_90"] = (c - c.rolling(90).mean()) / (c.rolling(90).std() + 1e-9)
    out[f"{prefix}_pct_252"] = c.rolling(252).apply(lambda x: (x[-1] > x).mean(), raw=True)
    out[f"{prefix}_ma_ratio_20"] = c / (c.rolling(20).mean() + 1e-9)
    out[f"{prefix}_vol_20"] = c.pct_change().rolling(20).std()
    out[f"{prefix}_dd_60"] = c / (c.rolling(60).max() + 1e-9) - 1
    if prefix.startswith("DVOL"):
        out[f"{prefix}_chg_1d"] = c.diff()
        out[f"{prefix}_chg_5d"] = c.diff(5)
        out[f"{prefix}_vol_of_vol_20"] = c.diff().rolling(20).std()
    return out


def main():
    dvol_btc = load_1d("DVOL-BTC")
    dvol_eth = load_1d("DVOL-ETH")
    cmc = load_cmc_daily()

    parts = [add_common(dvol_btc, "DVOL_BTC"), add_common(dvol_eth, "DVOL_ETH"),
             add_common(cmc, "CMC20")]
    f = pd.concat(parts, axis=1).sort_index()
    f.index = f.index.tz_convert("UTC").normalize()
    f = f[~f.index.duplicated(keep="last")]
    # A daily bar is only knowable at the next UTC midnight
    f["available_at"] = f.index + pd.Timedelta(days=1)
    f.index.name = "date"
    f = f.reset_index()
    f.to_parquet(OUT / "factors_daily.parquet", index=False)
    print(f"factors_daily rows={len(f)} range={f['date'].min()} -> {f['date'].max()} cols={len(f.columns)}")
    print([c for c in f.columns if c.endswith(("z_90", "vol_20", "ret_7d"))])


if __name__ == "__main__":
    main()
