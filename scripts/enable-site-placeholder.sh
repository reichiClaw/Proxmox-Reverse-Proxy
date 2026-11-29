#!/usr/bin/env bash
# Publish a placeholder on the apex domain and www.<DOMAIN>.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DOMAIN=""
if [[ -f "$ROOT/config/base.env" ]]; then
  DOMAIN="$(grep -E '^DOMAIN=' "$ROOT/config/base.env" | head -1 | cut -d= -f2- | tr -d '"' | tr -d "'")"
fi
DOMAIN="${DOMAIN:-rcserver.io}"

echo "==> Installing gate-site (127.0.0.1:8100)"
install -d -m 0755 /usr/local/share/gate-site
install -m 0644 "$ROOT/deploy/gate-site.html" /usr/local/share/gate-site/index.html
install -m 0755 "$ROOT/deploy/gate-site.py" /usr/local/bin/gate-site.py
install -m 0644 "$ROOT/deploy/gate-site.service" /etc/systemd/system/gate-site.service
systemctl daemon-reload
systemctl enable --now gate-site.service
systemctl restart gate-site.service
systemctl is-active gate-site.service

SITE_YML="$ROOT/config/dynamic/apps/site.yml"
mkdir -p "$(dirname "$SITE_YML")"
echo "==> Writing site route for ${DOMAIN} + www.${DOMAIN}"
cat >"$SITE_YML" <<EOF
# Managed by scripts/enable-site-placeholder.sh
# https://${DOMAIN} and https://www.${DOMAIN} → http://127.0.0.1:8100

http:
  routers:
    site:
      rule: "Host(\`${DOMAIN}\`) || Host(\`www.${DOMAIN}\`)"
      entryPoints:
        - websecure
      tls:
        certResolver: le
      service: site
      middlewares:
        - secured
        - whoami-ratelimit

  services:
    site:
      loadBalancer:
        passHostHeader: true
        servers:
          - url: "http://127.0.0.1:8100"
EOF
chmod 0644 "$SITE_YML"
chown gate:gate "$SITE_YML" 2>/dev/null || true

REV="$ROOT/config/dynamic/gate-revision.yml"
TS="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
cat >"$REV" <<EOF
# Auto-updated by enable-site-placeholder.sh
http:
  middlewares:
    gate-rev:
      headers:
        customRequestHeaders:
          X-Gate-Rev: "${TS}"
EOF
chmod 0644 "$REV"

sleep 1
echo "==> Local backend"
curl -fsS --connect-timeout 2 -H "Host: ${DOMAIN}" http://127.0.0.1:8100/ | head -5
echo
echo "==> Via Traefik"
curl -ksS --connect-timeout 5 --max-time 20 \
  --resolve "${DOMAIN}:443:127.0.0.1" \
  -w "\napex HTTP=%{http_code}\n" \
  "https://${DOMAIN}/" | head -8
curl -ksS --connect-timeout 5 --max-time 20 \
  --resolve "www.${DOMAIN}:443:127.0.0.1" \
  -w "\nwww HTTP=%{http_code}\n" \
  "https://www.${DOMAIN}/" | head -8

echo
echo "Public: https://${DOMAIN}/  and  https://www.${DOMAIN}/"
echo "DNS: apex A/AAAA (or Cloudflare) + www CNAME to the gate."
echo "Replace later: change upstream in Gate GUI (system service 'site') or delete when you publish a real homepage."
