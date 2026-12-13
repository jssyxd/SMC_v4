#!/usr/bin/env python3
"""Read-only OKX demo account snapshot: balances, positions, pending orders."""

import base64
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone


def sign(secret: str, ts: str, method: str, path: str, body: str = "") -> str:
    msg = f"{ts}{method}{path}{body}".encode()
    mac = hmac.new(secret.encode(), msg, hashlib.sha256).digest()
    return base64.b64encode(mac).decode()


def get(path: str):
    key = os.environ["OKX_API_KEY"]
    secret = os.environ["OKX_API_SECRET"]
    passphrase = os.environ["OKX_API_PASSPHRASE"]
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    headers = {
        "OK-ACCESS-KEY": key,
        "OK-ACCESS-SIGN": sign(secret, ts, "GET", path),
        "OK-ACCESS-TIMESTAMP": ts,
        "OK-ACCESS-PASSPHRASE": passphrase,
        "Content-Type": "application/json",
        "x-simulated-trading": "1",
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json",
    }
    req = urllib.request.Request("https://www.okx.com" + path, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        print("HTTP", exc.code, exc.read().decode(errors="ignore"))
        raise


def main():
    balance = get("/api/v5/account/balance")
    positions = get("/api/v5/account/positions?instType=SWAP")
    orders = get("/api/v5/trade/orders-pending?instType=SWAP")

    data = balance.get("data", [{}])[0] if balance.get("data") else {}
    usdt = next((b for b in data.get("details", []) if b.get("ccy") == "USDT"), {})
    pos_rows = []
    for p in positions.get("data", []):
        pos_rows.append({
            "instId": p.get("instId"),
            "posSide": p.get("posSide"),
            "pos": p.get("pos"),
            "avgPx": p.get("avgPx"),
            "upl": p.get("upl"),
            "uplRatio": p.get("uplRatio"),
            "lever": p.get("lever"),
            "mgnMode": p.get("mgnMode"),
        })
    order_rows = []
    for o in orders.get("data", []):
        order_rows.append({
            "instId": o.get("instId"),
            "side": o.get("side"),
            "posSide": o.get("posSide"),
            "px": o.get("px"),
            "sz": o.get("sz"),
            "ordType": o.get("ordType"),
            "state": o.get("state"),
            "cTime": o.get("cTime"),
        })

    snapshot = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "balance": {
            "equity": data.get("totalEq"),
            "usdt_equity": usdt.get("eq"),
            "usdt_avail": usdt.get("availBal"),
            "usdt_frozen": usdt.get("frozenBal"),
        },
        "positions": pos_rows,
        "pending_orders": order_rows,
        "counts": {"positions": len(pos_rows), "pending_orders": len(order_rows)},
    }
    print(json.dumps(snapshot, indent=2))


if __name__ == "__main__":
    main()
