#!/usr/bin/env python3
"""Build a tiny qlib binary dataset (daily, 4 crypto symbols) for RD-Agent fin_factor."""
from __future__ import annotations

import os
import struct
from pathlib import Path

import pandas as pd
import polars as pl

ROOT = Path(os.environ.get("DATABASE_ROOT", "W:/database"))
DATA = ROOT / "03_governed_lake/v2_parquet_lake/crypto/futures_um"
TARGET = Path("C:/Users/da/.qlib/qlib_data/crypto4")
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]


def daily(sym: str) -> pd.DataFrame:
    df = pl.read_parquet(DATA / sym / "15m" / f"{sym}_15m_consolidated.parquet").to_pandas()
    df["dt"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True) + pd.Timedelta(minutes=15)
    df = df.set_index("dt").sort_index()
    d = df.resample("1D").agg(open=("open", "first"), high=("high", "max"),
                              low=("low", "min"), close=("close", "last"),
                              volume=("volume", "sum")).dropna()
    d = d[(d.index >= "2024-01-01") & (d.index <= "2026-12-12")]
    return d


def write_bin(path: Path, series: pd.Series, calendar: pd.DatetimeIndex):
    s = series.reindex(calendar)
    valid = s.first_valid_index()
    if valid is None:
        start = len(calendar)
        arr = []
    else:
        start = calendar.get_loc(valid)
        arr = s.iloc[start:].to_numpy(dtype="<f4")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as f:
        f.write(struct.pack("<f", float(start)))
        f.write(arr.tobytes())


def main():
    frames = {}
    cal = None
    for s in SYMBOLS:
        d = daily(s)
        frames[s] = d
        cal = d.index if cal is None else cal.union(d.index)
    cal = pd.DatetimeIndex(sorted(cal))
    (TARGET / "calendars").mkdir(parents=True, exist_ok=True)
    (TARGET / "calendars/day.txt").write_text("\n".join(d.strftime("%Y-%m-%d") for d in cal), encoding="utf-8")
    inst = []
    for s, d in frames.items():
        for field in ["open", "high", "low", "close", "volume"]:
            write_bin(TARGET / "features" / s / f"{field}.day.bin", d[field], cal)
        write_bin(TARGET / "features" / s / "factor.day.bin", pd.Series(1.0, index=d.index), cal)
        inst.append(f"{s}\t{d.index.min():%Y-%m-%d}\t{d.index.max():%Y-%m-%d}")
    (TARGET / "instruments").mkdir(parents=True, exist_ok=True)
    (TARGET / "instruments/crypto4.txt").write_text("\n".join(inst) + "\n", encoding="utf-8")
    (TARGET / "instruments/all.txt").write_text("\n".join(inst) + "\n", encoding="utf-8")
    print("qlib data ->", TARGET, "days", len(cal), "symbols", len(frames))


if __name__ == "__main__":
    main()
