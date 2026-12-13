#!/usr/bin/env python3
"""Local preview for the dashboard: serves index.html and proxies /api/status to the VPS."""

import json
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV = ROOT / "snapshot.env"
TOKEN = next(
    (line.split("=", 1)[1].strip() for line in ENV.read_text(encoding="utf-8").splitlines() if line.startswith("SNAPSHOT_TOKEN=")),
    "",
)
UPSTREAM = "http://45.124.64.89:8787/status"


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._send(200, (ROOT / "index.html").read_bytes())
            return
        if self.path.startswith("/api/"):
            try:
                upstream = "http://45.124.64.89:8787" + self.path[4:]
                req = urllib.request.Request(upstream, headers={"Authorization": f"Bearer {TOKEN}"})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    self._send(resp.status, resp.read(), "application/json")
            except Exception as exc:
                self._send(502, json.dumps({"error": str(exc)}).encode(), "application/json")
            return
        self._send(404, b"not found", "text/plain")

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 8899), Handler).serve_forever()
