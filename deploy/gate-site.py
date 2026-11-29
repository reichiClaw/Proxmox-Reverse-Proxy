#!/usr/bin/env python3
"""Apex + www placeholder page for Gate (loopback only)."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

PORT = 8100
HTML_PATH = Path("/usr/local/share/gate-site/index.html")
FALLBACK = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>{host}</title></head>
<body style="font-family:sans-serif;text-align:center;padding:3rem">
<p>{host}</p><h1>Nothing here yet</h1>
<p>This domain is reserved for future use.</p></body></html>
"""


def load_template() -> str:
    try:
        return HTML_PATH.read_text(encoding="utf-8")
    except OSError:
        return FALLBACK


class Handler(BaseHTTPRequestHandler):
    def _body(self) -> bytes:
        host = (self.headers.get("Host") or "site").split(":")[0]
        display = host
        html = load_template().replace("{{HOST}}", display).replace("{host}", display)
        return html.encode()

    def do_GET(self):  # noqa: N802
        body = self._body()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):  # noqa: N802
        body = self._body()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def log_message(self, *_args):
        return


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
