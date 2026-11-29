#!/usr/bin/env python3
"""Public smoke / diagnose responder for Gate (loopback only).

Shows the caller IP (from Traefik X-Forwarded-* headers) plus a short
request summary. Bind stays on 127.0.0.1 — Traefik is the only public edge.
Rate limiting belongs on the Traefik route (whoami-ratelimit middleware).
"""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse


def client_ip(headers) -> str:
    """Best-effort public client IP as seen through Traefik."""
    xff = (headers.get("X-Forwarded-For") or "").strip()
    if xff:
        # Traefik appends; left-most is the original client when hops are trusted.
        return xff.split(",")[0].strip()
    for key in ("X-Real-Ip", "Cf-Connecting-Ip"):
        val = (headers.get(key) or "").strip()
        if val:
            return val
    return ""


def build_info(handler: BaseHTTPRequestHandler) -> dict[str, str]:
    host = handler.headers.get("Host") or ""
    return {
        "ip": client_ip(handler.headers),
        "host": host,
        "path": handler.path.split("?", 1)[0],
        "method": handler.command,
        "proto": handler.headers.get("X-Forwarded-Proto") or "",
        "forwarded_for": handler.headers.get("X-Forwarded-For") or "",
        "forwarded_host": handler.headers.get("X-Forwarded-Host") or "",
        "user_agent": handler.headers.get("User-Agent") or "",
        "accept_language": handler.headers.get("Accept-Language") or "",
    }


def render_text(info: dict[str, str]) -> bytes:
    lines = [
        "whoami ok",
        f"ip: {info['ip'] or '(unknown — missing X-Forwarded-For)'}",
        f"host: {info['host']}",
        f"path: {info['path']}",
        f"method: {info['method']}",
        f"proto: {info['proto']}",
        f"x-forwarded-for: {info['forwarded_for']}",
        f"x-forwarded-host: {info['forwarded_host']}",
        f"user-agent: {info['user_agent']}",
        f"accept-language: {info['accept_language']}",
        "",
        "tip: append ?format=json for JSON",
        "",
    ]
    return "\n".join(lines).encode()


class Handler(BaseHTTPRequestHandler):
    def _want_json(self) -> bool:
        qs = parse_qs(urlparse(self.path).query)
        if (qs.get("format") or [""])[0].lower() == "json":
            return True
        accept = (self.headers.get("Accept") or "").lower()
        return "application/json" in accept and "text/html" not in accept

    def _reply(self) -> None:
        info = build_info(self)
        if self._want_json():
            body = (json.dumps(info, indent=2, sort_keys=True) + "\n").encode()
            ctype = "application/json; charset=utf-8"
        else:
            body = render_text(info)
            ctype = "text/plain; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        self._reply()

    def do_HEAD(self):  # noqa: N802
        info = build_info(self)
        body = render_text(info)
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def log_message(self, *_args):
        return


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", 8099), Handler).serve_forever()
