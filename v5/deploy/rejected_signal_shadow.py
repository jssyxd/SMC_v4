#!/usr/bin/env python3
"""Shadow-outcome logger for gate-rejected SMC v5 signals on the VPS.

Reads the strategy container log for `SIGNAL: ... Gate Passed: False` lines,
reconstructs the signal bar and v5 target-price exit path from OKX official
15m candles, and writes one JSON record per rejected signal to:

  /opt/nautilus/logs/rejected_signals_shadow.jsonl
  /opt/nautilus/logs/rejected_signals_shadow_summary.json

Run modes:
  python3 rejected_signal_shadow.py --once
  python3 rejected_signal_shadow.py --loop --interval 60
  python3 rejected_signal_shadow.py --self-test

Shadow model (bar-level approximation, explicitly documented in each record):
  * entry: limit at signal close -/+ 0.20*ATR14, valid next 3 bars
  * R = max(1.5*ATR14, 0.5% * signal close)
  * TP1 = 1.5R (30% partial), TP2 = 2.0R (remaining 70%), SL = 1.0R
  * bar priority is deliberately conservative: SL wins if SL and TP2/TP1 are
    both touched in the same bar; unresolved signals stay OPEN and are
    re-evaluated on every run.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests

CONTAINER = "nautilus-okx-demo"
LOG_DIR = Path("/opt/nautilus/logs")
SHADOW_PATH = LOG_DIR / "rejected_signals_shadow.jsonl"
SUMMARY_PATH = LOG_DIR / "rejected_signals_shadow_summary.json"


def configure(container_name: str, log_dir: str) -> None:
    global CONTAINER, LOG_DIR, SHADOW_PATH, SUMMARY_PATH
    CONTAINER = container_name
    LOG_DIR = Path(log_dir)
    SHADOW_PATH = LOG_DIR / "rejected_signals_shadow.jsonl"
    SUMMARY_PATH = LOG_DIR / "rejected_signals_shadow_summary.json"
BAR_MS = 15 * 60 * 1000
MAX_HOLD_BARS = 96
ENTRY_WAIT_BARS = 3
ENTRY_OFFSET_ATR = 0.20
SL_ATR_MULT = 1.5
SL_FLOOR_PCT = 0.005
TP1_R = 1.5
TP2_R = 2.0
TP1_FRACTION = 0.30
TP2_FRACTION = 0.70

OKX_CANDLES = "https://www.okx.com/api/v5/market/candles"
OKX_HISTORY = "https://www.okx.com/api/v5/market/history-candles"
_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": "smc-rejected-shadow/1.0"})

_TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)")
_SIGNAL_RE = re.compile(
    r"\[(?P<symbol>[A-Z0-9-]+-USDT-SWAP)\]\s+SIGNAL:\s+(?P<direction>LONG|SHORT)\s*\|\s*"
    r"Score=(?P<score>[0-9.]+)\s*\|\s*Evidential\s+u=(?P<u>[0-9.]+),\s*C=(?P<C>[0-9.]+)\s*\|"
    r"\s*Gate Passed:\s*(?P<passed>True|False)"
)

_price_precision = {
    "BTC-USDT-SWAP": 1,
    "ETH-USDT-SWAP": 2,
    "SOL-USDT-SWAP": 2,
    "BNB-USDT-SWAP": 1,
}


def _iso(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).isoformat()


def _parse_log_ts(line: str) -> Optional[datetime]:
    m = _TS_RE.search(line)
    if not m:
        return None
    raw = m.group(1).replace("Z", "+00:00")
    # Python 3.9 fromisoformat handles at most microseconds; strategy logs carry ns.
    raw = re.sub(r"(\.\d{6})\d+", r"\1", raw)
    try:
        return datetime.fromisoformat(raw).astimezone(timezone.utc)
    except ValueError:
        return None


def fetch_docker_logs(since: str = "6h") -> str:
    try:
        out = subprocess.run(
            ["docker", "logs", CONTAINER, "--since", since],
            capture_output=True, text=True, timeout=30,
        )
        return (out.stdout or "") + (out.stderr or "")
    except Exception as exc:
        return f"__DOCKER_LOG_ERROR__ {exc}\n"


def parse_rejected_signals(text: str) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    for line in text.splitlines():
        if "SIGNAL:" not in line or "Gate Passed: False" not in line:
            continue
        ts = _parse_log_ts(line)
        if ts is None:
            continue
        m = _SIGNAL_RE.search(line)
        if not m:
            continue
        if m.group("passed") != "False":
            continue
        ts_ms = int(ts.timestamp() * 1000)
        bar_close_ms = (ts_ms // BAR_MS) * BAR_MS
        bar_open_ms = bar_close_ms - BAR_MS
        symbol = m.group("symbol")
        direction = m.group("direction")
        key = f"{symbol}|{bar_open_ms}|{direction}"
        found.append({
            "key": key,
            "signal_ts_utc": ts.isoformat(),
            "signal_bar_open_utc": _iso(bar_open_ms),
            "signal_bar_open_ms": bar_open_ms,
            "symbol": symbol,
            "direction": direction,
            "side": 1 if direction == "LONG" else -1,
            "score": float(m.group("score")),
            "u": float(m.group("u")),
            "C": float(m.group("C")),
            "gate_passed": False,
            "rejected_reason": "evidential_gate_failed",
            "log_line_sha1": hashlib.sha1(line.encode("utf-8")).hexdigest()[:16],
        })
    # dedupe by key; keep last occurrence (e.g. container restart log replay)
    by_key = {r["key"]: r for r in found}
    return sorted(by_key.values(), key=lambda r: (r["signal_bar_open_ms"], r["symbol"], r["direction"]))


def _fetch_okx_candles(inst_id: str, limit: int = 300) -> List[List[Any]]:
    for endpoint, params in (
        (OKX_CANDLES, {"instId": inst_id, "bar": "15m", "limit": str(limit)}),
        (OKX_HISTORY, {"instId": inst_id, "bar": "15m", "limit": str(limit)}),
    ):
        for attempt in range(4):
            try:
                r = _SESSION.get(endpoint, params=params, timeout=15)
                data = r.json()
                if data.get("code") == "50011":
                    time.sleep(1.2 * (attempt + 1))
                    continue
                if data.get("code") == "0":
                    rows = data.get("data", [])
                    if rows:
                        break
                time.sleep(0.5)
            except Exception:
                time.sleep(0.8)
        else:
            rows = []
        if rows:
            break
    else:
        return []
    rows = [x for x in rows if len(x) >= 9 and str(x[8]) == "1"]
    rows.sort(key=lambda x: int(x[0]))
    return rows


def _bars_to_dicts(rows: List[List[Any]]) -> List[Dict[str, Any]]:
    out = []
    for x in rows:
        out.append({
            "ts": int(x[0]),
            "open": float(x[1]),
            "high": float(x[2]),
            "low": float(x[3]),
            "close": float(x[4]),
            "volume": float(x[5]),
        })
    return out


def _atr14(bars: List[Dict[str, Any]]) -> Optional[float]:
    if len(bars) < 15:
        return None
    trs = []
    for i in range(1, len(bars)):
        h, l, pc = bars[i]["high"], bars[i]["low"], bars[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    if len(trs) < 14:
        return None
    atr = sum(trs[:14]) / 14.0
    for tr in trs[14:]:
        atr = (atr * 13.0 + tr) / 14.0
    return atr


def evaluate_shadow(record: Dict[str, Any], bars: List[Dict[str, Any]], now_ms: Optional[int] = None) -> Dict[str, Any]:
    """Evaluate one rejected signal with bar-level v5 target-price rules."""
    now_ms = now_ms or int(datetime.now(timezone.utc).timestamp() * 1000)
    out = dict(record)
    out["model"] = "v5_target_price_bar_approx_sl_priority"
    out["entry_model"] = "limit_at_signal_close_+/-0.20*ATR14_valid_3_bars"
    out["exit_model"] = "TP1_30%_1.5R_TP2_70%_2.0R_SL_1.0R_bar_priority_SL"
    out["atr14"] = None
    out["entry_limit_price"] = None
    out["sl_price"] = None
    out["tp1_price"] = None
    out["tp2_price"] = None
    out["status"] = "NO_CANDLES"
    out["shadow_r"] = None
    out["resolved_at_utc"] = None
    out["bars_held"] = 0
    out["notes"] = ""

    sig_ts = int(record["signal_bar_open_ms"])
    by_ts = {b["ts"]: b for b in bars}
    sig_bar = by_ts.get(sig_ts)
    if sig_bar is None:
        # tolerate one-bar mismatch caused by log/bar timestamp alignment
        cand = [b for b in bars if abs(b["ts"] - sig_ts) <= BAR_MS]
        if cand:
            sig_bar = min(cand, key=lambda b: abs(b["ts"] - sig_ts))
            out["notes"] = f"signal_bar_aligned_from_{_iso(sig_ts)}_to_{_iso(sig_bar['ts'])}"
        else:
            out["notes"] = "signal bar not found in OKX candles window"
            return out

    prior = [b for b in bars if b["ts"] < sig_bar["ts"]][-120:]
    atr = _atr14(prior + [sig_bar])
    if atr is None or atr <= 0:
        out["status"] = "NO_ATR"
        return out
    out["atr14"] = round(float(atr), 6)

    close = float(sig_bar["close"])
    side = int(record["side"])
    prec = _price_precision.get(record["symbol"], 2)
    sl_dist = max(SL_ATR_MULT * atr, SL_FLOOR_PCT * close)
    offset = ENTRY_OFFSET_ATR * atr
    entry_limit = round(close - offset if side == 1 else close + offset, prec)
    sl = round(entry_limit - sl_dist if side == 1 else entry_limit + sl_dist, prec)
    tp1 = round(entry_limit + TP1_R * sl_dist if side == 1 else entry_limit - TP1_R * sl_dist, prec)
    tp2 = round(entry_limit + TP2_R * sl_dist if side == 1 else entry_limit - TP2_R * sl_dist, prec)
    out.update({
        "signal_bar_close": round(close, prec),
        "entry_limit_price": entry_limit,
        "sl_price": sl,
        "tp1_price": tp1,
        "tp2_price": tp2,
        "r_distance": round(sl_dist, prec),
    })

    after = [b for b in bars if b["ts"] > sig_bar["ts"]]
    if not after:
        out["status"] = "WAITING_FIRST_BAR"
        return out

    # 1) entry fill window: next 3 bars
    fill_bar = None
    fill_idx = None
    for idx, b in enumerate(after[:ENTRY_WAIT_BARS]):
        touched = (b["low"] <= entry_limit) if side == 1 else (b["high"] >= entry_limit)
        if touched:
            fill_bar = b
            fill_idx = idx
            break
    if fill_bar is None:
        # if we have already observed >= 3 completed next bars, expiry is final
        if len(after) >= ENTRY_WAIT_BARS:
            out["status"] = "NO_FILL"
            out["shadow_r"] = 0.0
            out["resolved_at_utc"] = _iso(after[ENTRY_WAIT_BARS - 1]["ts"] + BAR_MS)
            return out
        out["status"] = "WAITING_ENTRY"
        return out

    out["shadow_entry_fill_utc"] = _iso(fill_bar["ts"])
    hold_bars = after[fill_idx:]
    stage = "PRE_TP1"
    tp1_hit = False
    arm_after_tp1 = False
    last_close = fill_bar["close"]

    for i, b in enumerate(hold_bars):
        allowed = (b["ts"] + BAR_MS) <= now_ms
        if not allowed:
            out["status"] = "OPEN"
            out["bars_held"] = i
            return out
        high, low = b["high"], b["low"]
        last_close = b["close"]
        # Conservative same-bar ambiguity priority: SL first.
        if side == 1:
            sl_hit = low <= sl
            tp1_hit_bar = high >= tp1
            tp2_hit_bar = high >= tp2
        else:
            sl_hit = high >= sl
            tp1_hit_bar = low <= tp1
            tp2_hit_bar = low <= tp2
        if stage == "PRE_TP1":
            if sl_hit and (tp1_hit_bar or tp2_hit_bar):
                out["status"] = "SL"
                out["shadow_r"] = -1.0
                out["resolved_at_utc"] = _iso(b["ts"] + BAR_MS)
                out["bars_held"] = i + 1
                out["notes"] = (out["notes"] + "; same_bar_SL_and_TP_conservative_SL").strip("; ")
                return out
            if sl_hit:
                out["status"] = "SL"
                out["shadow_r"] = -1.0
                out["resolved_at_utc"] = _iso(b["ts"] + BAR_MS)
                out["bars_held"] = i + 1
                return out
            if tp2_hit_bar:
                out["status"] = "TP2"
                out["shadow_r"] = round(TP1_FRACTION * TP1_R + TP2_FRACTION * TP2_R, 4)
                out["resolved_at_utc"] = _iso(b["ts"] + BAR_MS)
                out["bars_held"] = i + 1
                return out
            if tp1_hit_bar:
                stage = "POST_TP1"
                tp1_hit = True
                out["tp1_hit_utc"] = _iso(b["ts"] + BAR_MS)
                # a bar high above tp1 arms fallback for a later return
                arm_after_tp1 = (high > tp1) if side == 1 else (low < tp1)
        else:
            if side == 1:
                beyond = high > tp1
                retrace = low <= tp1
            else:
                beyond = low < tp1
                retrace = high >= tp1
            if beyond:
                arm_after_tp1 = True
            if sl_hit and tp2_hit_bar:
                out["status"] = "TP1_THEN_SL"
                out["shadow_r"] = round(TP1_FRACTION * TP1_R - TP2_FRACTION * 1.0, 4)
                out["resolved_at_utc"] = _iso(b["ts"] + BAR_MS)
                out["bars_held"] = i + 1
                out["notes"] = (out["notes"] + "; same_bar_SL_and_TP2_conservative_SL").strip("; ")
                return out
            if tp2_hit_bar:
                out["status"] = "TP2_AFTER_TP1"
                out["shadow_r"] = round(TP1_FRACTION * TP1_R + TP2_FRACTION * TP2_R, 4)
                out["resolved_at_utc"] = _iso(b["ts"] + BAR_MS)
                out["bars_held"] = i + 1
                return out
            if retrace and arm_after_tp1:
                out["status"] = "TP1_FALLBACK"
                out["shadow_r"] = round(TP1_R, 4)
                out["resolved_at_utc"] = _iso(b["ts"] + BAR_MS)
                out["bars_held"] = i + 1
                return out
            if sl_hit:
                out["status"] = "TP1_THEN_SL"
                out["shadow_r"] = round(TP1_FRACTION * TP1_R - TP2_FRACTION * 1.0, 4)
                out["resolved_at_utc"] = _iso(b["ts"] + BAR_MS)
                out["bars_held"] = i + 1
                return out

    if len(hold_bars) >= MAX_HOLD_BARS:
        r_move = (last_close - entry_limit) / sl_dist if side == 1 else (entry_limit - last_close) / sl_dist
        if tp1_hit:
            out["status"] = "TIMEOUT_POST_TP1"
            out["shadow_r"] = round(TP1_FRACTION * TP1_R + TP2_FRACTION * r_move, 4)
        else:
            out["status"] = "TIMEOUT_PRE_TP1"
            out["shadow_r"] = round(r_move, 4)
        out["resolved_at_utc"] = _iso(hold_bars[-1]["ts"] + BAR_MS)
        out["bars_held"] = len(hold_bars)
        return out

    out["status"] = "OPEN"
    out["bars_held"] = len(hold_bars)
    return out


def load_records(path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    p = path or SHADOW_PATH
    out: Dict[str, Dict[str, Any]] = {}
    if not p.exists():
        return out
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            if "key" in rec:
                out[rec["key"]] = rec
    except Exception:
        return out
    return out


def save_records(records: Dict[str, Dict[str, Any]], summary_path: Optional[Path] = None) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    ordered = sorted(records.values(), key=lambda r: (int(r.get("signal_bar_open_ms", 0)), r.get("symbol", "")))
    tmp = SHADOW_PATH.with_suffix(".jsonl.tmp")
    with tmp.open("w", encoding="utf-8") as f:
        for rec in ordered:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    tmp.replace(SHADOW_PATH)
    summary = summarize(ordered)
    (summary_path or SUMMARY_PATH).write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")


def summarize(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    counts: Dict[str, int] = {}
    for r in records:
        st = str(r.get("status", "UNKNOWN"))
        counts[st] = counts.get(st, 0) + 1
    closed = [r for r in records if r.get("shadow_r") is not None and not str(r.get("status", "")).startswith(("OPEN", "WAITING"))]
    by_symbol: Dict[str, Dict[str, Any]] = {}
    for r in records:
        s = r.get("symbol", "?")
        d = by_symbol.setdefault(s, {"total": 0, "closed": 0, "sum_r": 0.0, "statuses": {}})
        d["total"] += 1
        st = str(r.get("status", "UNKNOWN"))
        d["statuses"][st] = d["statuses"].get(st, 0) + 1
        if r.get("shadow_r") is not None:
            d["closed"] += 1
            d["sum_r"] = round(d["sum_r"] + float(r["shadow_r"]), 4)
    return {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "log_file": str(SHADOW_PATH),
        "total_rejected_signals": len(records),
        "closed_outcomes": len(closed),
        "mean_shadow_r": round(sum(float(r["shadow_r"]) for r in closed) / len(closed), 4) if closed else None,
        "sum_shadow_r": round(sum(float(r["shadow_r"]) for r in closed), 4) if closed else None,
        "status_counts": counts,
        "by_symbol": by_symbol,
        "script": str(Path(__file__).resolve()),
    }


def run_once(log_since: str = "6h") -> Dict[str, Any]:
    records = load_records()
    text = fetch_docker_logs(log_since)
    new_signals = parse_rejected_signals(text)
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    by_symbol: Dict[str, List[List[Any]]] = {}
    for sig in new_signals:
        records.setdefault(sig["key"], sig)
        records[sig["key"]].update({k: v for k, v in sig.items() if k not in ("shadow_r", "status")})
    # refresh all records, not only new, so OPEN/WAITING resolve later
    for key, rec in list(records.items()):
        sym = rec["symbol"]
        if sym not in by_symbol:
            rows = _fetch_okx_candles(sym, 300)
            by_symbol[sym] = _bars_to_dicts(rows)
        if not by_symbol[sym]:
            rec["status"] = "NO_CANDLES"
            continue
        # once resolved, keep final result; refresh only open/pending/error states
        final_states = {"NO_FILL", "SL", "TP2", "TP2_AFTER_TP1", "TP1_FALLBACK", "TP1_THEN_SL", "TIMEOUT_PRE_TP1", "TIMEOUT_POST_TP1"}
        if str(rec.get("status", "")) in final_states and rec.get("shadow_r") is not None:
            continue
        evaluated = evaluate_shadow(rec, by_symbol[sym], now_ms=now_ms)
        records[key] = evaluated
    save_records(records)
    return summarize(sorted(records.values(), key=lambda r: int(r.get("signal_bar_open_ms", 0))))


def self_test() -> int:
    sample = (
        "2026-12-14T14:30:00.123Z [INFO] SMC-MATRIX-001.SMC-BTC-001: [BTC-USDT-SWAP] "
        "SIGNAL: SHORT | Score=60.0 | Evidential u=0.261, C=0.400 | Gate Passed: False\n"
        "2026-12-14T14:30:00.124Z [INFO] SMC-MATRIX-001.SMC-ETH-001-002: [ETH-USDT-SWAP] "
        "SIGNAL: SHORT | Score=60.0 | Evidential u=0.261, C=0.400 | Gate Passed: False\n"
        "2026-12-14T14:30:00.125Z [INFO] SMC-MATRIX-001.SMC-BTC-001: [BTC-USDT-SWAP] "
        "SIGNAL: LONG | Score=45.0 | Evidential u=0.300, C=0.200 | Gate Passed: True\n"
    )
    parsed = parse_rejected_signals(sample)
    assert len(parsed) == 2, parsed
    assert parsed[0]["symbol"] == "BTC-USDT-SWAP" and parsed[0]["direction"] == "SHORT", parsed
    assert parsed[0]["u"] == 0.261 and parsed[0]["C"] == 0.4
    # synthetic bar series: signal bar 14:15 (close 83100), next bar fills limit and drops to SL
    sig_ts = int(datetime(2026, 12, 14, 14, 15, tzinfo=timezone.utc).timestamp() * 1000)
    bars = []
    base = sig_ts - 100 * BAR_MS
    for i in range(106):
        ts = base + i * BAR_MS
        px = 83000.0 + (i % 5) * 10.0
        bars.append({"ts": ts, "open": px, "high": px + 80, "low": px - 80, "close": px + 20, "volume": 1000.0})
    sig_bar_idx = next(i for i, b in enumerate(bars) if b["ts"] == sig_ts)
    bars[sig_bar_idx].update({"open": 83000, "high": 83200, "low": 82850, "close": 83100})
    # SHORT limit = close + 0.2*atr; make next bar spike above and reverse to SL
    next_bar = bars[sig_bar_idx + 1]
    next_bar.update({"open": 83100, "high": 85000, "low": 82500, "close": 84000})
    rec = evaluate_shadow(parsed[0], bars, now_ms=sig_ts + 2 * BAR_MS)
    assert rec["status"] in ("SL", "TP1_THEN_SL", "TP1_FALLBACK"), rec
    assert rec["entry_limit_price"] > 83100
    print("self_test ok", {k: rec.get(k) for k in ("status", "entry_limit_price", "sl_price", "tp1_price", "tp2_price", "shadow_r")})
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--interval", type=int, default=60)
    ap.add_argument("--log-since", default="6h")
    ap.add_argument("--container", default="nautilus-okx-demo")
    ap.add_argument("--log-dir", default="/opt/nautilus/logs")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        return self_test()
    configure(a.container, a.log_dir)
    if a.loop:
        while True:
            try:
                run_once(a.log_since)
            except Exception as exc:
                print(f"[{datetime.now(timezone.utc).isoformat()}] shadow loop error: {exc}", flush=True)
            time.sleep(max(10, a.interval))
    summary = run_once(a.log_since)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
