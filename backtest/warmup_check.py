#!/usr/bin/env python3
"""Validate the causal feature replica against the live WARMUP COMPLETE log lines."""
from __future__ import annotations

import json
import pandas as pd

from smc_core import SMCFeatures, SYMBOLS, warmup_bars

TARGETS = {
    ("2026-10-06 10:00:09", "BTC-USDT-SWAP"): dict(px=85937.30, ema20=85710.54, ema50=85662.31, sl=45, ss=15, ar=1.26),
    ("2026-10-06 10:00:09", "ETH-USDT-SWAP"): dict(px=2708.80, ema20=2705.48, ema50=2705.61, sl=15, ss=30, ar=1.45),
    ("2026-10-06 10:00:09", "SOL-USDT-SWAP"): dict(px=119.48, ema20=119.89, ema50=120.08, sl=30, ss=45, ar=1.33),
    ("2026-10-06 10:00:09", "BNB-USDT-SWAP"): dict(px=782.80, ema20=781.43, ema50=782.38, sl=15, ss=15, ar=1.18),
    ("2026-10-07 04:31:20", "BTC-USDT-SWAP"): dict(px=84062.20, ema20=84455.95, ema50=85028.23, sl=15, ss=60, ar=0.93),
    ("2026-10-07 04:31:20", "ETH-USDT-SWAP"): dict(px=2605.46, ema20=2636.37, ema50=2665.76, sl=15, ss=60, ar=1.10),
    ("2026-10-07 04:31:20", "SOL-USDT-SWAP"): dict(px=118.09, ema20=118.86, ema50=119.72, sl=15, ss=60, ar=0.95),
    ("2026-10-07 04:31:20", "BNB-USDT-SWAP"): dict(px=765.90, ema20=769.79, ema50=774.78, sl=15, ss=60, ar=1.05),
}


def run(include_partial: bool):
    print(f"\n===== include_partial={include_partial} =====")
    out = []
    ok = 0
    for (tstr, sym), tgt in TARGETS.items():
        t = pd.Timestamp(tstr, tz="UTC")
        rows = warmup_bars(sym, t, include_partial=include_partial)
        f = SMCFeatures()
        for r in rows:
            f.update(r["open"], r["high"], r["low"], r["close"], r["volume"])
        c = f.compute()
        match = (
            abs(c["close"] - tgt["px"]) < 0.02
            and abs(c["ema_fast"] - tgt["ema20"]) < 0.06
            and abs(c["ema_slow"] - tgt["ema50"]) < 0.06
            and c["score_long"] == tgt["sl"] and c["score_short"] == tgt["ss"]
            and round(c["atr_ratio"], 2) == tgt["ar"]
        )
        ok += match
        out.append({"time": tstr, "symbol": sym, "match": bool(match),
                    "px": [round(c["close"], 2), tgt["px"]],
                    "ema20": [round(c["ema_fast"], 2), tgt["ema20"]],
                    "ema50": [round(c["ema_slow"], 2), tgt["ema50"]],
                    "score": [int(c["score_long"]), int(c["score_short"]), tgt["sl"], tgt["ss"]],
                    "atr_ratio": [round(c["atr_ratio"], 3), tgt["ar"]]})
        print(
            f"{tstr} {sym:15s} bars={len(rows)} px={c['close']:.2f}/{tgt['px']:.2f} "
            f"ema20={c['ema_fast']:.2f}/{tgt['ema20']:.2f} ema50={c['ema_slow']:.2f}/{tgt['ema50']:.2f} "
            f"score={c['score_long']:.0f}/{tgt['sl']}-{c['score_short']:.0f}/{tgt['ss']} "
            f"ar={c['atr_ratio']:.3f}/{tgt['ar']} {'OK' if match else 'DIFF'}"
        )
    print(f"matched {ok}/{len(TARGETS)}")
    return out


if __name__ == "__main__":
    a = run(True)
    b = run(False)
    from pathlib import Path
    Path("warmup_parity.json").write_text(json.dumps({"with_partial": a, "without_partial": b}, indent=2), encoding="utf-8")
