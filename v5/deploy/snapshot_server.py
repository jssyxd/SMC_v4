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
NAUTILUS_BASE_DIR = Path(os.environ.get("NAUTILUS_BASE_DIR", "/opt/nautilus"))
HISTORY_PATH = NAUTILUS_BASE_DIR / "equity_history.jsonl"
DASHBOARD_DIR = Path(os.environ.get("SNAPSHOT_DASHBOARD_DIR", "/opt/dashboard"))
RUNTIME_PATH = NAUTILUS_BASE_DIR / "logs/runtime_state.json"
VERSION_PATH = NAUTILUS_BASE_DIR / "logs/version.json"
OKX_SIMULATED = os.environ.get("OKX_SIMULATED", "1").strip() not in ("0", "false", "False")
SAMPLE_SECONDS = 60

_CACHE = {"ts": 0.0, "body": None}
_TRADE_CACHE = {"ts": 0.0, "body": None}
_HIST_LOCK = threading.Lock()
_LAST_APPEND = 0.0
TRADE_CACHE_TTL = 15.0

PATHS = {
    "balance": "/api/v5/account/balance",
    "positions": "/api/v5/account/positions?instType=SWAP",
    "orders": "/api/v5/trade/orders-pending?instType=SWAP",
    "fills": "/api/v5/trade/fills-history?instType=SWAP&limit=100",
    "positions_history": "/api/v5/account/positions-history?instType=SWAP&limit=50",
    "funding_bills": "/api/v5/account/bills?instType=SWAP&type=8&limit=100",
}

CLOSING_SIDE = {"long": "sell", "short": "buy"}
MATCH_WINDOW_MS = 1500
FILL_ROWS = 20


def _num(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _ts(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _version_info() -> dict:
    try:
        if VERSION_PATH.exists():
            data = json.loads(VERSION_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _stats_since_ms() -> int:
    info = _version_info()
    value = info.get("stats_since_utc")
    if not value:
        return 0
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return 0


def _iso_ms(value) -> int:
    if not value:
        return 0
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return 0


def _attribute_pnl(fills_raw: list, positions_raw: list, funding_raw: list) -> dict:
    """Attach realized PnL, fee and funding to every fill.

    OKX reports a fill's price PnL in `fillPnl` and its commission in `fee`, but
    funding fee is billed separately against the position, not the order. A closed
    position is rebuilt from `positions-history`, where one row describes one
    position lifecycle (a partially closed position is rewritten in place until it
    is fully closed, so it is still a single row).

    Every fill is matched to the innermost position that was open at that moment,
    which keeps a long-lived position from absorbing the closing fills of the
    shorter positions nested inside it:

      fillPnl != 0 -> the fill closed a position, so it matches the innermost
                      open position whose closing side equals the fill side
      fillPnl == 0 -> the fill opened a position, so it matches the innermost
                      open position whose opening side equals the fill side

    Funding bills carry the instrument only, so each is matched the same way, to
    the innermost position open at the billing timestamp. Every bill is consumed
    once, so overlapping windows cannot bill the same funding twice.

    A position counts as reconciled only when the exchange's own numbers add up:
      sum(exit fillPnl) == pnl
      sum(entry + exit fees) == fee
      sum(funding bills) == fundingFee
      pnl + fee + fundingFee == realizedPnl
    Only reconciled positions contribute funding to a fill; the rest keep their
    fill-level price PnL and commission, which OKX reports directly.
    """
    fills = []
    for f in fills_raw:
        fills.append({
            "id": f.get("billId") or f.get("tradeId"),
            "instId": f.get("instId"),
            "side": f.get("side"),
            "posSide": f.get("posSide"),
            "fillPx": f.get("fillPx"),
            "fillSz": f.get("fillSz"),
            "fillTime": f.get("fillTime"),
            "fee": f.get("fee"),
            "feeCcy": f.get("feeCcy"),
            "pnl": _num(f.get("fillPnl")),
            "funding": None,
            "net": None,
            "reconciled": False,
            "position": None,
        })
    positions = []
    for p in positions_raw:
        positions.append({
            "instId": p.get("instId"),
            "cTime": _ts(p.get("cTime")),
            "uTime": _ts(p.get("uTime")),
            "direction": p.get("direction"),
            "type": p.get("type"),
            "pnl": _num(p.get("pnl")),
            "fee": _num(p.get("fee")),
            "fundingFee": _num(p.get("fundingFee")),
            "realizedPnl": _num(p.get("realizedPnl")),
            "closeTotalPos": _num(p.get("closeTotalPos")),
            "closeSide": CLOSING_SIDE.get(p.get("direction"), "sell"),
        })
    for pos in positions:
        pos["entry_side"] = "buy" if pos["closeSide"] == "sell" else "sell"
        pos["close_fills"] = []
        pos["entry_fills"] = []
    bills = []
    for b in funding_raw:
        bills.append({
            "id": b.get("billId"),
            "instId": b.get("instId"),
            "ts": _ts(b.get("ts")),
            "amount": _num(b.get("pnl")),
            "used": False,
        })

    def _open_positions(inst_id: str, ts: int) -> list:
        return [
            pos for pos in positions
            if pos["instId"] == inst_id and pos["cTime"] - MATCH_WINDOW_MS <= ts <= pos["uTime"]
        ]

    # Match every fill to the innermost position that was open at that moment.
    for f in fills:
        ts = _ts(f["fillTime"])
        candidates = _open_positions(f["instId"], ts)
        if not candidates:
            continue
        if f["pnl"] != 0:
            role = "close"
        else:
            role = "entry"
        matches = [
            pos for pos in candidates
            if (pos["closeSide"] if role == "close" else pos["entry_side"]) == f["side"]
        ]
        if not matches:
            continue
        pos = max(matches, key=lambda p: (p["cTime"], -p["uTime"]))
        pos["close_fills" if role == "close" else "entry_fills"].append(f)
        f["position"] = pos

    for pos in positions:
        close_pnl = sum(f["pnl"] for f in pos["close_fills"])
        all_fee = sum(_num(f["fee"]) for f in pos["entry_fills"] + pos["close_fills"])
        closed_sz = sum(_num(f["fillSz"]) for f in pos["close_fills"])
        pos["pnl_ok"] = bool(pos["close_fills"]) and abs(close_pnl - pos["pnl"]) < 1e-6
        pos["fee_ok"] = abs(all_fee - pos["fee"]) < 1e-6
        pos["size_ok"] = abs(closed_sz - pos["closeTotalPos"]) < 1e-6
        pos["net_ok"] = abs(
            (pos["pnl"] + pos["fee"] + pos["fundingFee"]) - pos["realizedPnl"]
        ) < 1e-6
        # A row whose fills do not add up cannot vouch for its funding window, so
        # it is not allowed to claim funding bills that belong to other rows.
        pos["fill_reconciled"] = pos["pnl_ok"] and pos["fee_ok"] and pos["size_ok"]

    # Second pass: hand funding bills to the fill-reconciled rows only, oldest
    # close first, so an older window keeps its own funding instead of losing it
    # to a shorter position nested inside it.
    for pos in sorted(positions, key=lambda x: x["uTime"]):
        if not pos["fill_reconciled"]:
            pos["funding_bills"] = []
            pos["funding_ok"] = False
            pos["reconciled"] = False
            continue
        pos["funding_bills"] = [
            b for b in bills
            if not b["used"] and b["instId"] == pos["instId"]
            and pos["cTime"] < b["ts"] <= pos["uTime"]
        ]
        for b in pos["funding_bills"]:
            b["used"] = True
        pos["funding_ok"] = abs(
            sum(b["amount"] for b in pos["funding_bills"]) - pos["fundingFee"]
        ) < 1e-6
        pos["reconciled"] = pos["funding_ok"] and pos["net_ok"]

        closed_sz = sum(_num(f["fillSz"]) for f in pos["close_fills"])
        for f in pos["close_fills"]:
            if pos["reconciled"] and closed_sz:
                share = pos["fundingFee"] * _num(f["fillSz"]) / closed_sz
            else:
                share = None
            f["funding"] = share
            f["net"] = f["pnl"] + _num(f["fee"]) + (share if share is not None else 0.0)
            f["reconciled"] = pos["reconciled"]
        for f in pos["entry_fills"]:
            f["funding"] = 0.0
            f["net"] = f["pnl"] + _num(f["fee"])
            f["reconciled"] = pos["reconciled"]

    for f in fills:
        if f["funding"] is None:
            f["net"] = None

    reconciled = sum(1 for p in positions if p["reconciled"])
    return {
        "fills": fills,
        "positions": positions,
        "reconciled_positions": reconciled,
        "total_positions": len(positions),
        "unattributed_funding_bills": sum(1 for b in bills if not b["used"]),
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
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json",
    }
    if OKX_SIMULATED:
        headers["x-simulated-trading"] = "1"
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


def _trade_pnl() -> dict:
    """Closed-position PnL with funding attribution, cached separately from the snapshot."""
    now = time.time()
    if _TRADE_CACHE["body"] is not None and now - _TRADE_CACHE["ts"] < TRADE_CACHE_TTL:
        return _TRADE_CACHE["body"]
    since_ms = _stats_since_ms()
    fills = _get(PATHS["fills"]).get("data", [])
    positions = _get(PATHS["positions_history"]).get("data", [])
    funding = _get(PATHS["funding_bills"]).get("data", [])
    if since_ms > 0:
        fills = [f for f in fills if _ts(f.get("fillTime")) >= since_ms]
        positions = [p for p in positions if _ts(p.get("cTime")) >= since_ms]
        funding = [b for b in funding if _ts(b.get("ts")) >= since_ms]
    body = _attribute_pnl(fills, positions, funding)
    _TRADE_CACHE.update(ts=now, body=body)
    return body


def _snapshot() -> dict:
    balance = _get(PATHS["balance"])
    positions = _get(PATHS["positions"])
    orders = _get(PATHS["orders"])
    trade = _trade_pnl()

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
            "instId": f["instId"],
            "side": f["side"],
            "posSide": f["posSide"],
            "fillPx": f["fillPx"],
            "fillSz": f["fillSz"],
            "fillTime": f["fillTime"],
            "fee": f["fee"],
            "feeCcy": f["feeCcy"],
            "realizedPnl": round(f["pnl"], 8),
            "fundingFee": None if f["funding"] is None else round(f["funding"], 8),
            "netPnl": None if f["net"] is None else round(f["net"], 8),
            "reconciled": f["reconciled"],
        }
        for f in trade["fills"][:FILL_ROWS]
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
        "pnl_reconciliation": {
            "reconciled_positions": trade["reconciled_positions"],
            "total_positions": trade["total_positions"],
            "unattributed_funding_bills": trade["unattributed_funding_bills"],
        },
        "counts": {
            "positions": len(pos_rows),
            "pending_orders": len(order_rows),
            "fills": len(fill_rows),
        },
        "version": _version_info(),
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
    since_ms = _stats_since_ms()
    if since_ms > 0:
        points = [p for p in points if _iso_ms(p.get("ts")) >= since_ms]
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
