#!/usr/bin/env python3
"""Serve the apex/www HTML placeholder for Gate (loopback only).

Traefik routes Host(apex) || Host(www.apex) here while no custom upstream
is configured. Visitors get a real HTML page in the browser.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

PORT = 8100
HTML_PATH = Path("/usr/local/share/gate-site/index.html")

# Full page embedded so the browser always gets HTML even if the file install failed.
EMBEDDED = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>__HOST__</title>
  <style>
    :root {
      --ink: #14212b;
      --muted: #5c6b76;
      --line: rgba(20, 33, 43, 0.12);
      --bg1: #f7f1e8;
      --bg2: #e7eef2;
      --surface: rgba(255, 252, 247, 0.88);
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      min-height: 100vh;
      font-family: system-ui, sans-serif;
      color: var(--ink);
      background: linear-gradient(160deg, var(--bg1), var(--bg2));
      display: grid;
      place-items: center;
      padding: 2rem 1.25rem;
    }
    main {
      width: min(28rem, 100%);
      padding: 2.25rem 1.75rem;
      border: 1px solid var(--line);
      border-radius: 18px;
      background: var(--surface);
      text-align: center;
    }
    .brand {
      margin: 0 0 1.1rem;
      font-size: 0.78rem;
      letter-spacing: 0.14em;
      text-transform: uppercase;
      color: var(--muted);
      font-weight: 600;
    }
    h1 {
      margin: 0 0 0.85rem;
      font-size: clamp(1.65rem, 4vw, 2.15rem);
      font-weight: 650;
    }
    p { margin: 0; color: var(--muted); line-height: 1.55; }
    .hint {
      margin-top: 1.35rem;
      padding-top: 1.1rem;
      border-top: 1px solid var(--line);
      font-size: 0.88rem;
    }
  </style>
</head>
<body>
  <main>
    <p class="brand">__HOST__</p>
    <h1>Nothing here yet</h1>
    <p>This domain is online, but no website is published on the apex yet. Services live on subdomains.</p>
    <p class="hint">Placeholder page · managed by Gate</p>
  </main>
</body>
</html>
"""


def load_template() -> str:
    try:
        return HTML_PATH.read_text(encoding="utf-8")
    except OSError:
        return EMBEDDED


class Handler(BaseHTTPRequestHandler):
    def _body(self) -> bytes:
        host = (self.headers.get("Host") or "site").split(":")[0]
        html = (
            load_template()
            .replace("{{HOST}}", host)
            .replace("__HOST__", host)
        )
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
