#!/usr/bin/env python3
"""Read-only OKX demo snapshot API for the Vercel dashboard.

The OKX key is IP-whitelisted to this host, so Vercel cannot call OKX directly.
This service runs on the host, signs the OKX requests, and exposes one GET
endpoint behind a bearer token. It never accepts trading actions.
"""

import base64
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = os.environ.get("SNAPSHOT_TOKEN", "")
PORT = int(os.environ.get("SNAPSHOT_PORT", "8787"))
OKX = "https://www.okx.com"
CACHE_TTL = 2.0
_CACHE = {"ts": 0.0, "body": None}

PATHS = {
    "balance": "/api/v5/account/balance",
    "positions": "/api/v5/account/positions?instType=SWAP",
    "orders": "/api/v5/trade/orders-pending?instType=SWAP",
    "fills": "/api/v5/trade/fills-history?instType=SWAP&limit=20",
}


def _sign(secret: str, ts: str, method: str, path: str, body: str = "") -> str:
    msg = f"{ts}{method}{path}{body}".encode()
    return base64.b64encode(hmac.new(secret.encode(), msg, hashlib.sha256).digest()).decode()


def _get(path: str):
    key = os.environ["OKX_API_KEY"]
    secret = os.environ["OKX_API_SECRET"]
    passphrase = os.environ["OKX_API_PASSPHRASE"]
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    headers = {
        "OK-ACCESS-KEY": key,
        "OK-ACCESS-SIGN": _sign(secret, ts, "GET", path),
        "OK-ACCESS-TIMESTAMP": ts,
        "OK-ACCESS-PASSPHRASE": passphrase,
        "Content-Type": "application/json",
        "x-simulated-trading": "1",
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json",
    }
    req = urllib.request.Request(OKX + path, headers=headers)
    with urllib.request.urlopen(req, timeout=12) as resp:
        return json.loads(resp.read().decode())


def _snapshot() -> dict:
    balance = _get(PATHS["balance"])
    positions = _get(PATHS["positions"])
    orders = _get(PATHS["orders"])
    fills = _get(PATHS["fills"])

    data = balance.get("data", [{}])[0] if balance.get("data") else {}
    usdt = next((b for b in data.get("details", []) if b.get("ccy") == "USDT"), {})
    pos_rows = [
        {
            "instId": p.get("instId"),
            "posSide": p.get("posSide"),
            "pos": p.get("pos"),
            "avgPx": p.get("avgPx"),
            "markPx": p.get("markPx"),
            "upl": p.get("upl"),
            "uplRatio": p.get("uplRatio"),
            "lever": p.get("lever"),
            "mgnMode": p.get("mgnMode"),
            "liqPx": p.get("liqPx"),
            "margin": p.get("margin"),
            "imr": p.get("imr"),
            "notionalUsd": p.get("notionalUsd"),
        }
        for p in positions.get("data", [])
    ]
    order_rows = [
        {
            "instId": o.get("instId"),
            "side": o.get("side"),
            "posSide": o.get("posSide"),
            "px": o.get("px"),
            "sz": o.get("sz"),
            "ordType": o.get("ordType"),
            "state": o.get("state"),
            "cTime": o.get("cTime"),
        }
        for o in orders.get("data", [])
    ]
    fill_rows = [
        {
            "instId": f.get("instId"),
            "side": f.get("side"),
            "posSide": f.get("posSide"),
            "fillPx": f.get("fillPx"),
            "fillSz": f.get("fillSz"),
            "fillTime": f.get("fillTime"),
            "fee": f.get("fee"),
            "feeCcy": f.get("feeCcy"),
        }
        for f in fills.get("data", [])
    ]
    upl = sum(float(p.get("upl") or 0) for p in pos_rows)
    return {
        "ts": datetime.now(timezone.utc).isoformat(),
        "balance": {
            "total_eq": data.get("totalEq"),
            "usdt_eq": usdt.get("eq"),
            "usdt_avail": usdt.get("availBal"),
            "usdt_frozen": usdt.get("frozenBal"),
            "upl": round(upl, 4),
        },
        "positions": pos_rows,
        "pending_orders": order_rows,
        "fills": fill_rows,
        "counts": {
            "positions": len(pos_rows),
            "pending_orders": len(order_rows),
            "fills": len(fill_rows),
        },
    }


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: bytes, content_type: str = "application/json"):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self._send(200, b'{"ok":true}')
            return
        if self.path != "/status":
            self._send(404, b'{"error":"not found"}')
            return
        auth = self.headers.get("Authorization", "")
        if not TOKEN or not hmac.compare_digest(auth, f"Bearer {TOKEN}"):
            self._send(401, b'{"error":"unauthorized"}')
            return
        if _CACHE["body"] is not None and time.time() - _CACHE["ts"] < CACHE_TTL:
            self._send(200, _CACHE["body"])
            return
        try:
            body = json.dumps(_snapshot(), ensure_ascii=False).encode()
            _CACHE.update(ts=time.time(), body=body)
            self._send(200, body)
        except urllib.error.HTTPError as exc:
            self._send(502, json.dumps({"error": f"okx {exc.code}", "body": exc.read().decode(errors="ignore")}).encode())
        except Exception as exc:
            self._send(502, json.dumps({"error": str(exc)}).encode())

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
