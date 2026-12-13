#!/usr/bin/env python3
"""
OKX USDT-SWAP 15m OHLCV supplement for the SMC live-log replay window.

Source : CryptoHFTData hourly trade tapes (okx_futures) via REST v1
Raw    : 01_raw_lake/cryptohftdata/okx_futures/{date}/{HH}/{symbol}_trades.parquet
Governed: 03_governed_lake/v2_parquet_lake/crypto/futures_swap/{symbol}/15m/
          {symbol}_15m_consolidated.parquet
Contract: v2 lake mandatory columns, left-open ms index, zstd-7, row_group 100k,
          mathematical invariants + defects.json (no forward fill).

Usage:
  python scripts/ingest_okx_trades_15m.py --download [--workers 8]
  python scripts/ingest_okx_trades_15m.py --build
  python scripts/ingest_okx_trades_15m.py --verify-okx
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

import polars as pl
import requests

API_KEY = os.environ.get("CRYPTOHFTDATA_API_KEY", "")  # see .env.example
BASE_URL = "https://api.cryptohftdata.com/v1/download"
ROOT = Path(os.environ.get("DATABASE_ROOT", "W:/database"))
RAW_DIR = ROOT / "01_raw_lake/cryptohftdata/okx_futures"
GOV_DIR = ROOT / "03_governed_lake/v2_parquet_lake/crypto/futures_swap"
MANIFEST_DIR = ROOT / "03_governed_lake/v2_parquet_lake/manifest"

SYMBOLS = ["BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP", "BNB-USDT-SWAP"]
START = datetime(2026, 9, 30, 0, 0, tzinfo=timezone.utc)
END = datetime(2026, 10, 15, 12, 0, tzinfo=timezone.utc)
BAR_MS = 15 * 60 * 1000

SESSION = requests.Session()
SESSION.headers.update({"X-API-Key": API_KEY, "User-Agent": "database-lake-okx15m/1.0"})


def hour_grid():
    t = START
    while t < END:
        yield t
        t += timedelta(hours=1)


def raw_path(ts: datetime, symbol: str) -> Path:
    return RAW_DIR / ts.strftime("%Y-%m-%d") / ts.strftime("%H") / f"{symbol}_trades.parquet"


def is_valid_parquet(p: Path) -> bool:
    try:
        if p.stat().st_size < 100:
            return False
        with open(p, "rb") as f:
            return f.read(4) == b"PAR1"
    except OSError:
        return False


def download_one(ts: datetime, symbol: str) -> tuple[str, str, int]:
    p = raw_path(ts, symbol)
    if is_valid_parquet(p):
        return ("skip", str(p), p.stat().st_size)
    rel = f"okx_futures/{ts.strftime('%Y-%m-%d')}/{ts.strftime('%H')}/{symbol}_trades.parquet"
    p.parent.mkdir(parents=True, exist_ok=True)
    last_err = ""
    for attempt in range(5):
        try:
            r = SESSION.get(BASE_URL, params={"file": rel}, timeout=180)
            if r.status_code == 429:
                wait = float(r.headers.get("Retry-After", "2"))
                time.sleep(wait)
                continue
            if r.status_code == 404:
                return ("missing", rel, 0)
            r.raise_for_status()
            tmp = p.with_suffix(".part")
            tmp.write_bytes(r.content)
            if tmp.stat().st_size < 100 or tmp.read_bytes()[:4] != b"PAR1":
                tmp.unlink(missing_ok=True)
                last_err = f"bad body {len(r.content)}B"
                time.sleep(1 + attempt)
                continue
            os.replace(tmp, p)
            return ("ok", rel, p.stat().st_size)
        except Exception as e:  # noqa: BLE001
            last_err = f"{type(e).__name__}: {e}"
            time.sleep(min(30, 2 ** attempt))
    return ("fail", f"{rel} :: {last_err}", 0)


def cmd_download(workers: int):
    jobs = [(t, s) for t in hour_grid() for s in SYMBOLS]
    print(f"download jobs={len(jobs)} workers={workers} range={START}..{END}", flush=True)
    counts = {"ok": 0, "skip": 0, "missing": 0, "fail": 0}
    fails = []
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = [ex.submit(download_one, t, s) for t, s in jobs]
        for i, fut in enumerate(as_completed(futures), 1):
            status, detail, size = fut.result()
            counts[status] = counts.get(status, 0) + 1
            if status == "fail":
                fails.append(detail)
            if i % 50 == 0 or i == len(jobs):
                el = time.time() - t0
                print(
                    f"[{i}/{len(jobs)}] ok={counts['ok']} skip={counts['skip']} "
                    f"missing={counts['missing']} fail={counts['fail']} {el:.0f}s",
                    flush=True,
                )
    print("download complete", counts, flush=True)
    if fails:
        print("FAILURES:", *fails[:20], sep="\n  ", flush=True)
        return 1
    return 0


def symbol_files(symbol: str):
    files = []
    for t in hour_grid():
        p = raw_path(t, symbol)
        if is_valid_parquet(p):
            files.append(str(p))
    return files


def build_symbol(symbol: str) -> dict:
    files = symbol_files(symbol)
    if not files:
        return {"symbol": symbol, "status": "NO_RAW_FILES"}
    scan = (
        pl.scan_parquet(files)
        .select(
            pl.col("trade_time").cast(pl.Int64),
            pl.col("price").cast(pl.Float64),
            pl.col("quantity").cast(pl.Float64),
            pl.col("is_buyer_maker").cast(pl.Boolean),
        )
        .with_columns(
            ((pl.col("trade_time") // BAR_MS) * BAR_MS).alias("bar_ts"),
            (pl.col("price") * pl.col("quantity")).alias("notional"),
        )
    )
    bars = (
        scan.sort("trade_time")
        .group_by("bar_ts", maintain_order=True)
        .agg(
            pl.col("price").first().alias("open"),
            pl.col("price").max().alias("high"),
            pl.col("price").min().alias("low"),
            pl.col("price").last().alias("close"),
            pl.col("quantity").sum().alias("volume"),
            pl.col("notional").sum().alias("quote_volume"),
            pl.col("quantity")
            .filter(~pl.col("is_buyer_maker"))
            .sum()
            .alias("taker_buy_volume"),
            pl.len().alias("trade_count"),
        )
        .filter(
            (pl.col("bar_ts") >= int(START.timestamp() * 1000))
            & (pl.col("bar_ts") < int(END.timestamp() * 1000))
        )
        .sort("bar_ts")
    ).collect(engine="streaming")

    bars = bars.with_columns(
        pl.from_epoch("bar_ts", time_unit="ms")
        .dt.strftime("%Y-%m-%d %H:%M:%S")
        .alias("datetime")
    ).select(
        pl.col("bar_ts").alias("timestamp"),
        "datetime",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "quote_volume",
        "taker_buy_volume",
        "trade_count",
    )

    # ---- invariants ----
    ts = bars["timestamp"].to_numpy()
    expected = list(range(int(START.timestamp() * 1000), int(END.timestamp() * 1000), BAR_MS))
    present = set(ts.tolist())
    missing = [t for t in expected if t not in present]
    inv = {
        "monotonic_increasing": bool((ts[1:] > ts[:-1]).all()),
        "no_duplicates": bool(len(present) == len(ts)),
        "ohlc_geometry_valid": bool(
            ((bars["high"] >= bars["open"]) & (bars["high"] >= bars["close"])).all()
            and ((bars["low"] <= bars["open"]) & (bars["low"] <= bars["close"])).all()
        ),
        "positive_prices": bool(
            ((bars.select(pl.min_horizontal("open", "high", "low", "close")) > 0).to_series()).all()
        ),
        "non_negative_volume": bool((bars["volume"] >= 0).all()),
    }
    out_dir = GOV_DIR / symbol / "15m"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{symbol}_15m_consolidated.parquet"
    bars.write_parquet(out_path, compression="zstd", compression_level=7, row_group_size=100_000)

    audit = {
        "symbol": symbol,
        "source": "CryptoHFTData okx_futures trades -> 15m aggregation",
        "raw_files": len(files),
        "source_rows": int(bars["trade_count"].sum()),
        "rows": bars.height,
        "expected_bars": len(expected),
        "missing_bars_total": len(missing),
        "first_missing": missing[:10],
        "start_utc": str(START),
        "end_utc": str(END),
        "alignment_rule": "left_open_time",
        "time_index_definition": "UTC Unix ms, left-aligned bar open",
        "timeframe": "15m",
        "volume_unit": "OKX contracts (matches OKX candle vol field)",
        "invariants": inv,
        "governance_status": "PASS" if all(inv.values()) and not missing else "WARN",
        "out_file": str(out_path),
    }
    (out_dir / f"{symbol}_15m_audit.json").write_text(
        json.dumps(audit, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"{symbol}: rows={bars.height} missing={len(missing)} {inv}", flush=True)
    return audit


def cmd_build():
    audits = []
    for s in SYMBOLS:
        print(f"building {s} ...", flush=True)
        audits.append(build_symbol(s))
    manifest = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "dataset_id": "cryptohft_okx_futures_swap_15m_smcwindow",
        "governance_standard": "MATHEMATICAL_INVARIANTS_V2",
        "storage": {"format": "parquet", "compression": "zstd", "level": 7, "row_group": 100_000},
        "governance_contract": {
            "time_index_definition": "UTC Unix Timestamp int64 milliseconds (Left-aligned Bar Open Time)",
            "alignment_rule": "left_open_time",
            "lookahead_bias_guarantee": True,
            "forward_fill_policy": "never",
        },
        "window": {"start": str(START), "end": str(END)},
        "symbols": {a["symbol"]: a for a in audits},
    }
    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    mpath = MANIFEST_DIR / "cryptohft_okx_futures_swap_15m_manifest.json"
    mpath.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    print("manifest ->", mpath, flush=True)
    return 0


def cmd_verify_okx():
    """Compare governed bars against exchange-authoritative OKX history-candles."""
    import pandas as pd

    report = {}
    for s in SYMBOLS:
        p = GOV_DIR / s / "15m" / f"{s}_15m_consolidated.parquet"
        df = pl.read_parquet(p).to_pandas()
        df["dt"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
        got = df.set_index("dt")
        rows = []
        after = int(END.timestamp() * 1000)
        while True:
            data = []
            for attempt in range(6):
                try:
                    r = requests.get(
                        "https://www.okx.com/api/v5/market/history-candles",
                        params={"instId": s, "bar": "15m", "after": str(after), "limit": "100"},
                        timeout=20,
                    ).json()
                    data = r.get("data", [])
                    break
                except Exception:
                    time.sleep(1.5 + attempt)
            if not data:
                break
            for row in data:
                rows.append(row)
            after = int(data[-1][0])
            if after <= int(START.timestamp() * 1000):
                break
            time.sleep(0.15)
        okx = pd.DataFrame(rows, columns=["ts", "o", "h", "l", "c", "vol", "volCcy", "volCcyQuote", "confirm"])
        okx["dt"] = pd.to_datetime(okx["ts"].astype("int64"), unit="ms", utc=True)
        okx = okx.set_index("dt").sort_index()
        for col, src in [("open", "o"), ("high", "h"), ("low", "l"), ("close", "c"), ("volume", "vol")]:
            okx[src] = okx[src].astype(float)
        common = got.index.intersection(okx.index)
        diffs = {
            col: float((got.loc[common, col] - okx.loc[common, src]).abs().max())
            for col, src in [("open", "o"), ("high", "h"), ("low", "l"), ("close", "c"), ("volume", "vol")]
        }
        exact = {
            col: int((got.loc[common, col] - okx.loc[common, src]).abs().le(1e-9).sum())
            for col, src in [("open", "o"), ("high", "h"), ("low", "l"), ("close", "c"), ("volume", "vol")]
        }
        report[s] = {
            "compared_bars": int(len(common)),
            "max_abs_diff": diffs,
            "exact_match_counts": exact,
            "okx_rows": int(len(okx)),
        }
        print(s, report[s], flush=True)
    out = MANIFEST_DIR / "cryptohft_okx_futures_swap_15m_okx_parity.json"
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print("parity ->", out, flush=True)
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--download", action="store_true")
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--verify-okx", action="store_true")
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()
    if a.download:
        return cmd_download(a.workers)
    if a.build:
        return cmd_build()
    if a.verify_okx:
        return cmd_verify_okx()
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
