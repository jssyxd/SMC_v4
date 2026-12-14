#!/usr/bin/env python3
"""Cancel all OKX demo pending orders and close open SWAP positions at market.

Run only during a deliberate version cutover with the trading container stopped.
Secrets are read from /opt/nautilus/.env (default) and never printed.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

OKX = "https://www.okx.com"


def load_env(path: str) -> None:
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    for k in ("OKX_API_KEY", "OKX_API_SECRET", "OKX_API_PASSPHRASE"):
        if os.environ.get(k):
            os.environ[k] = os.environ[k].strip()


def _sign(secret: str, ts: str, method: str, path: str, body: str = "") -> str:
    msg = f"{ts}{method}{path}{body}".encode()
    return base64.b64encode(hmac.new(secret.encode(), msg, hashlib.sha256).digest()).decode()


def api(method: str, path: str, payload=None) -> dict:
    body = json.dumps(payload, separators=(",", ":")) if payload is not None else ""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    headers = {
        "OK-ACCESS-KEY": os.environ["OKX_API_KEY"],
        "OK-ACCESS-SIGN": _sign(os.environ["OKX_API_SECRET"], ts, method, path, body),
        "OK-ACCESS-TIMESTAMP": ts,
        "OK-ACCESS-PASSPHRASE": os.environ["OKX_API_PASSPHRASE"],
        "Content-Type": "application/json",
        "x-simulated-trading": "1",
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json",
    }
    data = body.encode() if method == "POST" else None
    req = urllib.request.Request(OKX + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode(errors="ignore")
        try:
            return json.loads(raw)
        except Exception:
            return {"code": str(exc.code), "msg": raw[:300]}


def get_pending_orders() -> list:
    out = api("GET", "/api/v5/trade/orders-pending?instType=SWAP")
    return out.get("data") or []


def get_positions() -> list:
    out = api("GET", "/api/v5/account/positions?instType=SWAP")
    return [p for p in (out.get("data") or []) if abs(float(p.get("pos") or 0)) > 0]


def cancel_pending_orders() -> int:
    orders = get_pending_orders()
    for o in orders:
        body = {"instId": o.get("instId"), "ordId": o.get("ordId")}
        res = api("POST", "/api/v5/trade/cancel-order", body)
        ok = str(res.get("code")) == "0" or "already" in str(res.get("msg", "")).lower()
        print(f"cancel {o.get('instId')} ordId={o.get('ordId')} code={res.get('code')} ok={ok}")
    algo = api("GET", "/api/v5/trade/orders-algo-pending?instType=SWAP")
    algo_rows = algo.get("data") or []
    if algo_rows:
        payload = [{"instId": a.get("instId"), "algoId": a.get("algoId")} for a in algo_rows]
        res = api("POST", "/api/v5/trade/cancel-algos", payload)
        print(f"cancel algo orders n={len(payload)} code={res.get('code')}")
    return len(orders) + len(algo_rows)


def close_positions() -> int:
    positions = get_positions()
    for p in positions:
        inst_id = p.get("instId")
        pos_side = p.get("posSide")
        mgn_mode = p.get("mgnMode") or "cross"
        body = {"instId": inst_id, "mgnMode": mgn_mode, "autoCxl": True}
        if pos_side in ("long", "short"):
            body["posSide"] = pos_side
        res = api("POST", "/api/v5/trade/close-position", body)
        ok = str(res.get("code")) == "0"
        if not ok:
            pos_val = float(p.get("pos") or 0)
            side = "sell" if pos_val > 0 else "buy"
            fallback = {
                "instId": inst_id,
                "tdMode": mgn_mode,
                "side": side,
                "ordType": "market",
                "sz": str(abs(int(pos_val))) if abs(pos_val).is_integer() else str(abs(pos_val)),
                "reduceOnly": True,
            }
            if pos_side in ("long", "short"):
                fallback["posSide"] = pos_side
            res = api("POST", "/api/v5/trade/order", fallback)
            ok = str(res.get("code")) == "0"
            print(f"close fallback {inst_id} posSide={pos_side} code={res.get('code')} ok={ok}")
        else:
            print(f"close-position {inst_id} posSide={pos_side} pos={p.get('pos')} code=0 ok=True")
    return len(positions)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--env-file", default="/opt/nautilus/.env")
    ap.add_argument("--wait-seconds", type=int, default=15)
    args = ap.parse_args()
    load_env(args.env_file)
    for k in ("OKX_API_KEY", "OKX_API_SECRET", "OKX_API_PASSPHRASE"):
        if not os.environ.get(k):
            print(f"missing env {k}", flush=True)
            return 2
    canceled = cancel_pending_orders()
    closed = close_positions()
    deadline = time.time() + max(1, args.wait_seconds)
    while time.time() < deadline:
        orders = get_pending_orders()
        positions = get_positions()
        if not orders and not positions:
            print(f"FLAT_OK canceled_initial={canceled} closed_initial={closed} pending=0 positions=0")
            return 0
        time.sleep(1)
    orders = get_pending_orders()
    positions = get_positions()
    print(f"NOT_FLAT pending={len(orders)} positions={len(positions)}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
