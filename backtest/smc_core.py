#!/usr/bin/env python3
"""Causal replica of the SMC V2 live feature/scoring/evidential stack (log run)."""
from __future__ import annotations

import os
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import pandas as pd
import polars as pl

_ROOT = Path(os.environ.get("DATABASE_ROOT", "W:/database"))
GOV = _ROOT / "03_governed_lake/v2_parquet_lake/crypto/futures_swap"
RAW = _ROOT / "01_raw_lake/cryptohftdata/okx_futures"

SYMBOLS = ["BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP", "BNB-USDT-SWAP"]
BAR_MS = 15 * 60 * 1000


class SMCFeatures:
    def __init__(self, atr_fast=14, atr_slow=50, ema_fast=20, ema_slow=50,
                 vol_sma=20, ema_trend=96, atr_ratio_min=0.45, atr_ratio_max=2.00,
                 pullback_mult=0.5):
        self.atr_fast = atr_fast
        self.atr_slow = atr_slow
        self.ema_fast = ema_fast
        self.ema_slow = ema_slow
        self.vol_sma = vol_sma
        self.ema_trend = ema_trend
        self.atr_ratio_min = atr_ratio_min
        self.atr_ratio_max = atr_ratio_max
        self.pullback_mult = pullback_mult
        maxlen = max(atr_slow, ema_slow, vol_sma, ema_trend) + 25
        self.opens = deque(maxlen=maxlen)
        self.highs = deque(maxlen=maxlen)
        self.lows = deque(maxlen=maxlen)
        self.closes = deque(maxlen=maxlen)
        self.volumes = deque(maxlen=maxlen)
        self._atr_fast_val = None
        self._atr_slow_val = None
        self._ema_fast_val = None
        self._ema_slow_val = None
        self._ema_trend_val = None

    def update(self, o, h, l, c, v):
        self.opens.append(o); self.highs.append(h); self.lows.append(l)
        self.closes.append(c); self.volumes.append(v)
        af = 2.0 / (self.ema_fast + 1.0)
        as_ = 2.0 / (self.ema_slow + 1.0)
        at = 2.0 / (self.ema_trend + 1.0)
        if self._ema_fast_val is None:
            self._ema_fast_val = c; self._ema_slow_val = c; self._ema_trend_val = c
        else:
            self._ema_fast_val = af * c + (1 - af) * self._ema_fast_val
            self._ema_slow_val = as_ * c + (1 - as_) * self._ema_slow_val
            self._ema_trend_val = at * c + (1 - at) * self._ema_trend_val
        if len(self.closes) >= 2:
            prev_c = self.closes[-2]
            tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
            a_f = 1.0 / self.atr_fast
            a_s = 1.0 / self.atr_slow
            if self._atr_fast_val is None:
                self._atr_fast_val = tr; self._atr_slow_val = tr
            else:
                self._atr_fast_val = a_f * tr + (1 - a_f) * self._atr_fast_val
                self._atr_slow_val = a_s * tr + (1 - a_s) * self._atr_slow_val

    @property
    def ready(self):
        return len(self.closes) >= max(self.atr_slow, self.ema_slow, self.vol_sma) + 5

    def compute(self):
        closes = list(self.closes); highs = list(self.highs); lows = list(self.lows)
        volumes = list(self.volumes)
        c = closes[-1]; h = highs[-1]; l = lows[-1]; v = volumes[-1]
        atr_f = self._atr_fast_val or (c * 0.005)
        atr_s = self._atr_slow_val or atr_f
        ema_f = self._ema_fast_val or c
        ema_s = self._ema_slow_val or c
        ema_t = self._ema_trend_val or c
        vol_window = volumes[-self.vol_sma:]
        vol_avg = sum(vol_window) / float(len(vol_window)) if vol_window else v
        vol_ratio = v / (vol_avg + 1e-9)
        vol_spike = vol_ratio > 1.30
        body = abs(c - self.opens[-1])
        rng = max(h - l, 1e-9)
        clv = ((c - l) - (h - c)) / rng
        is_bull = c > self.opens[-1]
        score_long = 0.0; score_short = 0.0
        if c > ema_f > ema_s and c > ema_t:
            score_long += 30.0
        elif c < ema_f < ema_s and c < ema_t:
            score_short += 30.0
        if vol_spike:
            if is_bull and body > 0.30 * rng:
                score_long += 25.0
            elif (not is_bull) and body > 0.30 * rng:
                score_short += 25.0
        if clv > 0.35:
            score_long += 15.0
        elif clv < -0.35:
            score_short += 15.0
        atr_ratio = atr_f / (atr_s + 1e-9)
        if self.atr_ratio_min <= atr_ratio <= self.atr_ratio_max:
            score_long += 15.0; score_short += 15.0
        if is_bull and abs(l - ema_f) / (atr_f + 1e-9) < self.pullback_mult:
            score_long += 15.0
        elif (not is_bull) and abs(h - ema_f) / (atr_f + 1e-9) < self.pullback_mult:
            score_short += 15.0
        return {
            "close": c, "high": h, "low": l, "atr": atr_f, "atr_ratio": atr_ratio,
            "ema_fast": ema_f, "ema_slow": ema_s, "ema_trend": ema_t,
            "vol_ratio": vol_ratio, "clv": clv,
            "score_long": score_long, "score_short": score_short,
        }


class EvidentialFilter:
    def __init__(self, u_max=0.35, c_max=0.40):
        self.u_max = u_max; self.c_max = c_max

    def evaluate(self, bull_ev, bear_ev, base_neutral=1.0):
        ab = max(bull_ev, 0.0) + 1.0
        ae = max(bear_ev, 0.0) + 1.0
        an = base_neutral + 1.0
        S = ab + ae + an
        K = 3.0
        b_bull = (ab - 1.0) / S
        b_bear = (ae - 1.0) / S
        b_neutral = (an - 1.0) / S
        u = K / S
        tot = b_bull + b_bear
        C = (2.0 * min(b_bull, b_bear) / tot) if tot > 1e-6 else 0.0
        passed = (u <= self.u_max) and (C < self.c_max) and (max(b_bull, b_bear) >= 0.50)
        return {"b_bull": b_bull, "b_bear": b_bear, "b_neutral": b_neutral,
                "u": u, "C": C, "passed": passed}


def load_bars(symbol: str) -> pd.DataFrame:
    p = GOV / symbol / "15m" / f"{symbol}_15m_consolidated.parquet"
    df = pl.read_parquet(p).to_pandas()
    df["open_time"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
    df["close_time"] = df["open_time"] + pd.Timedelta(minutes=15)
    return df.sort_values("open_time").reset_index(drop=True)


def partial_bar(symbol: str, start: pd.Timestamp, end: pd.Timestamp):
    """Aggregate raw trades in [start, end) into one partial OHLCV bar."""
    day = start.strftime("%Y-%m-%d")
    files = []
    for d in pd.date_range(start.normalize() - pd.Timedelta(days=1), end.normalize()):
        base = RAW / d.strftime("%Y-%m-%d")
        if not base.exists():
            continue
        for hp in base.iterdir():
            f = hp / f"{symbol}_trades.parquet"
            if f.exists():
                files.append(str(f))
    if not files:
        return None
    start_ms = int(start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)
    df = (
        pl.scan_parquet(files)
        .select(
            pl.col("trade_time").cast(pl.Int64),
            pl.col("price").cast(pl.Float64),
            pl.col("quantity").cast(pl.Float64),
        )
        .filter((pl.col("trade_time") >= start_ms) & (pl.col("trade_time") < end_ms))
        .sort("trade_time")
        .collect()
    )
    if df.height == 0:
        return None
    return {
        "open": float(df["price"][0]),
        "high": float(df["price"].max()),
        "low": float(df["price"].min()),
        "close": float(df["price"][-1]),
        "volume": float(df["quantity"].sum()),
    }


def warmup_bars(symbol: str, t: pd.Timestamp, include_partial=True):
    """Replicate OKX REST candles?bar=15m&limit=60 called at time t."""
    df = load_bars(symbol)
    forming = t.floor("15min")
    closed = df[df["open_time"] < forming].tail(59)
    rows = closed[["open", "high", "low", "close", "volume"]].to_dict("records")
    if include_partial:
        pb = partial_bar(symbol, forming, t)
        if pb is not None:
            rows.append(pb)
    return rows
