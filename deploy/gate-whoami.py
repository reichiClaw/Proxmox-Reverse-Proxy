#!/usr/bin/env python3
"""Tiny whoami responder for Gate public smoke tests (loopback only)."""
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = (
            "whoami ok\n"
            f"host: {self.headers.get('Host')}\n"
            f"path: {self.path}\n"
            f"x-forwarded-for: {self.headers.get('X-Forwarded-For', '')}\n"
            f"x-forwarded-proto: {self.headers.get('X-Forwarded-Proto', '')}\n"
            f"user-agent: {self.headers.get('User-Agent', '')}\n"
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", 8099), Handler).serve_forever()
