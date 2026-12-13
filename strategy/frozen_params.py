"""Frozen live parameters for SMC v4.

These values are part of the deployed strategy contract. Do not edit them in
place. Any change requires a new FROZEN_VERSION, a fresh IS/OOS validation, and
a new deployment artifact.
"""

from __future__ import annotations

FROZEN_VERSION = "v4.1.0-dirichlet-pretrained-0.30"

# Feature windows
ATR_FAST = 14
ATR_SLOW = 50
ATR_RATIO_MIN = 0.45
ATR_RATIO_MAX = 2.00
EMA_FAST = 20
EMA_SLOW = 50
EMA_TREND = 96
VOL_SMA = 20
PULLBACK_MULT = 0.50
W_TREND = 30.0
W_VOL = 25.0
W_CLV = 15.0
W_ATR = 15.0
W_PULLBACK = 15.0

# Entry and exit geometry
ENTRY_OFFSET_ATR = 0.20
SL_ATR_MULT = 1.5
SL_FLOOR_PCT = 0.005
TP1_R = 1.5
TP2_R = 2.0
TP1_PARTIAL = 0.50
BREAKEVEN_AFTER_TP1 = True

# Dirichlet gate, pretrained on IS 2026-01-01..2026-10-10
U_MAX = 0.30
C_MAX = 0.30
MAX_BELIEF_MIN = 0.50
K = 3.0
BASE_NEUTRAL = 1.0

# Risk and portfolio
RISK_PCT = 0.01
MAX_CONCURRENT_POSITIONS = 4
MAX_LOSS_STREAK = 3
COOLDOWN_BARS = 48
MAX_PENDING_BARS = 3

MIN_SCORE = {
    "BTC-USDT-SWAP": 60.0,
    "ETH-USDT-SWAP": 60.0,
    "SOL-USDT-SWAP": 58.0,
    "BNB-USDT-SWAP": 60.0,
}

CT_VAL = {
    "BTC-USDT-SWAP": 0.01,
    "ETH-USDT-SWAP": 0.10,
    "SOL-USDT-SWAP": 1.00,
    "BNB-USDT-SWAP": 0.01,
}

PRICE_PRECISION = {
    "BTC-USDT-SWAP": 1,
    "ETH-USDT-SWAP": 2,
    "SOL-USDT-SWAP": 2,
    "BNB-USDT-SWAP": 1,
}

FROZEN_PARAMS = {
    "version": FROZEN_VERSION,
    "atr_fast": ATR_FAST,
    "atr_slow": ATR_SLOW,
    "atr_ratio_min": ATR_RATIO_MIN,
    "atr_ratio_max": ATR_RATIO_MAX,
    "ema_fast": EMA_FAST,
    "ema_slow": EMA_SLOW,
    "ema_trend": EMA_TREND,
    "vol_sma": VOL_SMA,
    "pullback_mult": PULLBACK_MULT,
    "w_trend": W_TREND,
    "w_vol": W_VOL,
    "w_clv": W_CLV,
    "w_atr": W_ATR,
    "w_pullback": W_PULLBACK,
    "entry_offset_atr": ENTRY_OFFSET_ATR,
    "sl_atr_mult": SL_ATR_MULT,
    "sl_floor_pct": SL_FLOOR_PCT,
    "tp1_r": TP1_R,
    "tp2_r": TP2_R,
    "tp1_partial": TP1_PARTIAL,
    "breakeven_after_tp1": BREAKEVEN_AFTER_TP1,
    "u_max": U_MAX,
    "c_max": C_MAX,
    "max_belief_min": MAX_BELIEF_MIN,
    "risk_pct": RISK_PCT,
    "max_concurrent_positions": MAX_CONCURRENT_POSITIONS,
    "max_loss_streak": MAX_LOSS_STREAK,
    "cooldown_bars": COOLDOWN_BARS,
    "max_pending_bars": MAX_PENDING_BARS,
    "min_score": MIN_SCORE,
    "ct_val": CT_VAL,
    "price_precision": PRICE_PRECISION,
}


def validate() -> None:
    assert FROZEN_VERSION.startswith("v4.1.0")
    assert ATR_FAST == 14 and ATR_SLOW == 50
    assert (ATR_RATIO_MIN, ATR_RATIO_MAX) == (0.45, 2.0)
    assert (EMA_FAST, EMA_SLOW, EMA_TREND) == (20, 50, 96)
    assert VOL_SMA == 20 and PULLBACK_MULT == 0.5
    assert (W_TREND, W_VOL, W_CLV, W_ATR, W_PULLBACK) == (30.0, 25.0, 15.0, 15.0, 15.0)
    assert ENTRY_OFFSET_ATR == 0.20
    assert SL_ATR_MULT == 1.5 and SL_FLOOR_PCT == 0.005
    assert (TP1_R, TP2_R, TP1_PARTIAL) == (1.5, 2.0, 0.5)
    assert (U_MAX, C_MAX, MAX_BELIEF_MIN) == (0.30, 0.30, 0.50)
    assert RISK_PCT == 0.01 and MAX_CONCURRENT_POSITIONS == 4
    assert (MAX_LOSS_STREAK, COOLDOWN_BARS, MAX_PENDING_BARS) == (3, 48, 3)
    assert MIN_SCORE["SOL-USDT-SWAP"] == 58.0
    assert CT_VAL["BTC-USDT-SWAP"] == 0.01


validate()
