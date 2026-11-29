#!/usr/bin/env python3
"""Serve the apex/www HTML placeholder for Gate (loopback only).

Traefik routes Host(apex) here while no custom upstream is configured.
HTML is loaded each request from (first hit wins):

  1. /opt/gate/config/site-placeholder.html  (editable in Gate Settings)
  2. /usr/local/share/gate-site/index.html   (packaged default)
  3. EMBEDDED fallback below
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

PORT = 8100
CONFIG_HTML = Path("/opt/gate/config/site-placeholder.html")
SHARE_HTML = Path("/usr/local/share/gate-site/index.html")
# Also try a sibling file when running from the repo checkout.
_SIBLING_HTML = Path(__file__).with_name("gate-site.html")

# Full page embedded so the browser always gets HTML even if installs failed.
EMBEDDED = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>rcserver.io</title>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=Outfit:wght@400;500;600;700&family=IBM+Plex+Mono:wght@400;500&display=swap" rel="stylesheet" />
  <style>
    :root {
      --bg: #070b12;
      --ink: #edf3f8;
      --muted: #8b9bb0;
      --line: rgba(237, 243, 248, 0.1);
      --accent: #2fe0c2;
      --accent-dim: rgba(47, 224, 194, 0.14);
      --warm: #f0c48a;
    }
    * { box-sizing: border-box; }
    html, body { margin: 0; min-height: 100%; }
    body {
      font-family: "Outfit", system-ui, sans-serif;
      color: var(--ink);
      background: var(--bg);
      overflow-x: hidden;
    }
    .stage {
      position: relative;
      min-height: 100vh;
      display: grid;
      place-items: center;
      padding: clamp(1.5rem, 4vw, 3rem);
      isolation: isolate;
    }
    .stage::before {
      content: "";
      position: absolute;
      inset: 0;
      background:
        radial-gradient(900px 520px at 12% 8%, rgba(47, 224, 194, 0.16), transparent 55%),
        radial-gradient(700px 480px at 88% 18%, rgba(240, 196, 138, 0.1), transparent 50%),
        radial-gradient(800px 600px at 50% 110%, rgba(80, 120, 180, 0.12), transparent 55%),
        linear-gradient(180deg, #070b12 0%, #0a101b 55%, #070b12 100%);
      z-index: -2;
    }
    .grid {
      position: absolute;
      inset: 0;
      background-image:
        linear-gradient(rgba(237, 243, 248, 0.035) 1px, transparent 1px),
        linear-gradient(90deg, rgba(237, 243, 248, 0.035) 1px, transparent 1px);
      background-size: 56px 56px;
      mask-image: radial-gradient(ellipse 70% 60% at 50% 40%, #000 20%, transparent 75%);
      z-index: -1;
      animation: drift 28s linear infinite;
    }
    @keyframes drift {
      from { transform: translateY(0); }
      to { transform: translateY(56px); }
    }
    .panel {
      width: min(40rem, 100%);
      text-align: center;
      animation: rise 0.9s cubic-bezier(0.22, 1, 0.36, 1) both;
    }
    @keyframes rise {
      from { opacity: 0; transform: translateY(18px); }
      to { opacity: 1; transform: translateY(0); }
    }
    .mark {
      width: clamp(4.5rem, 12vw, 6rem);
      height: auto;
      margin: 0 auto 1.35rem;
      display: block;
      filter: drop-shadow(0 0 24px rgba(47, 224, 194, 0.25));
      animation: glow 4.5s ease-in-out infinite;
    }
    @keyframes glow {
      0%, 100% { filter: drop-shadow(0 0 18px rgba(47, 224, 194, 0.2)); }
      50% { filter: drop-shadow(0 0 32px rgba(47, 224, 194, 0.4)); }
    }
    .brand {
      margin: 0 0 0.85rem;
      font-size: clamp(1.85rem, 5vw, 2.55rem);
      font-weight: 700;
      letter-spacing: -0.04em;
      line-height: 1.05;
    }
    .brand span { color: var(--accent); font-weight: 600; }
    .tag {
      display: inline-block;
      margin: 0 0 1.35rem;
      padding: 0.35rem 0.7rem;
      border: 1px solid var(--line);
      border-radius: 999px;
      background: var(--accent-dim);
      color: var(--accent);
      font-family: "IBM Plex Mono", ui-monospace, monospace;
      font-size: 0.72rem;
      letter-spacing: 0.12em;
      text-transform: uppercase;
    }
    h1 {
      margin: 0 0 0.85rem;
      font-size: clamp(1.35rem, 3.2vw, 1.75rem);
      font-weight: 600;
      letter-spacing: -0.02em;
      line-height: 1.25;
    }
    .lede {
      margin: 0 auto;
      max-width: 28rem;
      color: var(--muted);
      font-size: 1.05rem;
      line-height: 1.6;
    }
    .family {
      display: flex;
      flex-wrap: wrap;
      justify-content: center;
      gap: 0.65rem 1.25rem;
      margin-top: 2.25rem;
      padding-top: 1.5rem;
      border-top: 1px solid var(--line);
      animation: rise 1.1s 0.15s cubic-bezier(0.22, 1, 0.36, 1) both;
    }
    .family a {
      color: var(--muted);
      text-decoration: none;
      font-size: 0.92rem;
      transition: color 0.2s ease;
    }
    .family a:hover { color: var(--ink); }
    .family a em {
      font-style: normal;
      color: var(--warm);
      font-size: 0.72rem;
      margin-left: 0.35rem;
      letter-spacing: 0.08em;
      text-transform: uppercase;
    }
    .foot {
      margin-top: 1.75rem;
      color: rgba(139, 155, 176, 0.75);
      font-family: "IBM Plex Mono", ui-monospace, monospace;
      font-size: 0.72rem;
      letter-spacing: 0.06em;
    }
    @media (prefers-reduced-motion: reduce) {
      .grid, .mark, .panel, .family { animation: none; }
    }
  </style>
</head>
<body>
  <div class="stage">
    <div class="grid" aria-hidden="true"></div>
    <div class="panel">
      <svg class="mark" viewBox="0 0 96 96" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="rcserver logo">
        <defs>
          <linearGradient id="rcg" x1="12" y1="8" x2="84" y2="88" gradientUnits="userSpaceOnUse">
            <stop stop-color="#7dffd6"/>
            <stop offset="0.55" stop-color="#2fe0c2"/>
            <stop offset="1" stop-color="#f0c48a"/>
          </linearGradient>
        </defs>
        <rect x="4" y="4" width="88" height="88" rx="22" fill="#0e1522" stroke="url(#rcg)" stroke-width="2"/>
        <path d="M30 70V26h22.5c11.2 0 18.2 6.4 18.2 15.6 0 7.2-4.1 12.4-10.8 14.5L72 70H58.6L47.2 55.2H42V70H30Zm12-27.2h9.6c4.8 0 7.7-2.5 7.7-6.3s-2.9-6.2-7.7-6.2H42v12.5Z" fill="url(#rcg)"/>
        <circle cx="70" cy="28" r="4.5" fill="#f0c48a"/>
        <circle cx="78" cy="40" r="3" fill="#2fe0c2" opacity="0.85"/>
        <path d="M70 32.5v4.2M70 28v-3.2M74.2 30.8l2.4 2.4M65.8 30.8l-2.4 2.4" stroke="#f0c48a" stroke-width="1.2" stroke-linecap="round" opacity="0.7"/>
      </svg>
      <p class="brand">rcserver<span>.io</span></p>
      <p class="tag">infrastructure · {{HOST}}</p>
      <h1>Online. Quiet for now.</h1>
      <p class="lede">This edge is live and certificated. The homepage is a placeholder until a public site is published — services already run on subdomains.</p>
      <nav class="family" aria-label="Reichi network">
        <a href="https://reichi.it">reichi.it<em>home</em></a>
        <a href="https://reichi.com">reichi.com<em>web</em></a>
        <a href="https://rstream.at">rstream.at<em>stream</em></a>
      </nav>
      <p class="foot">REICHI · RC SERVER</p>
    </div>
  </div>
</body>
</html>
"""


def load_template() -> str:
    for path in (CONFIG_HTML, SHARE_HTML, _SIBLING_HTML):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if text.strip():
            return text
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
