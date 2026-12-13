#!/usr/bin/env python3
"""Read-only OKX demo snapshot API for the Vercel dashboard.

The OKX key is IP-whitelisted to this host, so Vercel cannot call OKX directly.
This service runs on the host, signs the OKX requests, and exposes read-only
endpoints behind a bearer token. It never accepts trading actions.

Endpoints:
  GET /health    liveness, no auth
  GET /status    current balances, positions, pending orders, fills
  GET /history   sampled equity series and drawdown
  GET /daily     realized daily PnL from account bills
"""

import base64
import hashlib
import hmac
import json
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TOKEN = os.environ.get("SNAPSHOT_TOKEN", "")
PORT = int(os.environ.get("SNAPSHOT_PORT", "8787"))
OKX = "https://www.okx.com"
CACHE_TTL = 2.0
HISTORY_PATH = Path("/opt/nautilus/equity_history.jsonl")
DASHBOARD_DIR = Path("/opt/dashboard")
RUNTIME_PATH = Path("/opt/nautilus/logs/runtime_state.json")
SAMPLE_SECONDS = 60

_CACHE = {"ts": 0.0, "body": None}
_HIST_LOCK = threading.Lock()
_LAST_APPEND = 0.0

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


def _append_history(point: dict) -> None:
    global _LAST_APPEND
    now = time.time()
    with _HIST_LOCK:
        if now - _LAST_APPEND < SAMPLE_SECONDS - 1:
            return
        _LAST_APPEND = now
        try:
            HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
            with HISTORY_PATH.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(point) + "\n")
        except Exception:
            pass


def _load_last_append() -> float:
    try:
        if HISTORY_PATH.exists():
            last = HISTORY_PATH.read_text(encoding="utf-8").strip().splitlines()[-1]
            return datetime.fromisoformat(json.loads(last)["ts"]).timestamp()
    except Exception:
        pass
    return 0.0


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
    snap = {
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
    _append_history({
        "ts": snap["ts"],
        "eq": float(snap["balance"]["usdt_eq"] or 0),
        "upl": snap["balance"]["upl"],
        "total_eq": float(snap["balance"]["total_eq"] or 0),
    })
    return snap


def _history() -> dict:
    points = []
    try:
        if HISTORY_PATH.exists():
            for line in HISTORY_PATH.read_text(encoding="utf-8").splitlines():
                try:
                    points.append(json.loads(line))
                except Exception:
                    continue
    except Exception:
        pass
    points = points[-2000:]
    peak = None
    max_dd = 0.0
    for p in points:
        eq = float(p.get("eq") or 0)
        peak = eq if peak is None else max(peak, eq)
        if peak:
            max_dd = min(max_dd, eq / peak - 1)
    initial = float(points[0]["eq"]) if points else None
    current = float(points[-1]["eq"]) if points else None
    return {
        "points": points,
        "initial": initial,
        "current": current,
        "max_drawdown": max_dd,
        "total_return": (current / initial - 1) if initial else None,
    }


def _daily() -> dict:
    """Daily PnL from the sampled equity curve: day-over-day change in USDT equity."""
    points = _history()["points"]
    if not points:
        return {"days": [], "total": 0.0, "source": "equity history"}
    by_day = {}
    for p in points:
        day = p["ts"][:10]
        by_day[day] = float(p["eq"])
    days = []
    prev = None
    for day in sorted(by_day):
        eq = by_day[day]
        pnl = None if prev is None else eq - prev
        days.append({"date": day, "pnl": round(pnl, 4) if pnl is not None else 0.0,
                     "equity": round(eq, 4)})
        prev = eq
    return {
        "days": days,
        "total": round(sum(d["pnl"] for d in days), 4),
        "source": "equity history",
        "note": "day-over-day USDT equity change; first day is baseline only",
    }


def _sampler() -> None:
    while True:
        time.sleep(SAMPLE_SECONDS)
        try:
            _snapshot()
        except Exception:
            pass


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: bytes, content_type: str = "application/json"):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        auth = self.headers.get("Authorization", "")
        return bool(TOKEN) and hmac.compare_digest(auth, f"Bearer {TOKEN}")

    def do_GET(self):
        if self.path == "/health":
            self._send(200, b'{"ok":true}')
            return
        if self.path in ("/", "/index.html"):
            page = DASHBOARD_DIR / "index.html"
            if page.exists():
                html = page.read_text(encoding="utf-8")
                tag = f'<script>window.__SNAPSHOT_TOKEN__={json.dumps(TOKEN)};</script>'
                html = html.replace("</head>", tag + "</head>", 1)
                self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
                return
        if not self._authorized():
            self._send(401, b'{"error":"unauthorized"}')
            return
        if self.path.startswith("/api/"):
            self.path = self.path[4:] or "/status"
        if self.path == "/status":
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
            return
        if self.path == "/history":
            self._send(200, json.dumps(_history(), ensure_ascii=False).encode())
            return
        if self.path == "/runtime":
            try:
                body = RUNTIME_PATH.read_bytes()
            except Exception:
                body = b'{"symbols": {}, "exit_counts": {}, "exit_total": 0, "updated_at": null}'
            self._send(200, body)
            return
        if self.path == "/daily":
            try:
                self._send(200, json.dumps(_daily(), ensure_ascii=False).encode())
            except Exception as exc:
                self._send(502, json.dumps({"error": str(exc)}).encode())
            return
        self._send(404, b'{"error":"not found"}')

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    _LAST_APPEND = _load_last_append()
    threading.Thread(target=_sampler, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
