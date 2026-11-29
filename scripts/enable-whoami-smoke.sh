#!/usr/bin/env bash
# Enable the public whoami smoke test on an existing Gate CT.
# - Installs gate-whoami on 127.0.0.1:8099
# - Points apps/whoami.yml at that upstream
# - Rewrites Host to whoami.<DOMAIN> from config/base.env
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DOMAIN=""
if [[ -f "$ROOT/config/base.env" ]]; then
  # shellcheck disable=SC1091
  DOMAIN="$(grep -E '^DOMAIN=' "$ROOT/config/base.env" | head -1 | cut -d= -f2- | tr -d '"' | tr -d "'")"
fi
DOMAIN="${DOMAIN:-rcserver.io}"

echo "==> Installing gate-whoami (127.0.0.1:8099)"
install -m 0755 "$ROOT/deploy/gate-whoami.py" /usr/local/bin/gate-whoami.py
install -m 0644 "$ROOT/deploy/gate-whoami.service" /etc/systemd/system/gate-whoami.service
systemctl daemon-reload
systemctl enable --now gate-whoami.service
systemctl is-active gate-whoami.service

WHOAMI_YML="$ROOT/config/dynamic/apps/whoami.yml"
mkdir -p "$(dirname "$WHOAMI_YML")"

echo "==> Writing whoami route for whoami.${DOMAIN} → http://127.0.0.1:8099"
cat >"$WHOAMI_YML" <<EOF
# Managed by scripts/enable-whoami-smoke.sh
# https://whoami.${DOMAIN} → http://127.0.0.1:8099

http:
  routers:
    whoami:
      rule: "Host(\`whoami.${DOMAIN}\`)"
      entryPoints:
        - websecure
      tls:
        certResolver: le
      service: whoami
      middlewares:
        - secured

  services:
    whoami:
      loadBalancer:
        passHostHeader: true
        servers:
          - url: "http://127.0.0.1:8099"
EOF
chmod 0644 "$WHOAMI_YML"
chown gate:gate "$WHOAMI_YML" 2>/dev/null || true

# Nudge Traefik file watcher (valid middleware stub — not empty http:{})
REV="$ROOT/config/dynamic/gate-revision.yml"
cat >"$REV" <<EOF
# Auto-updated by enable-whoami-smoke.sh
http:
  middlewares:
    gate-rev:
      headers:
        customRequestHeaders:
          X-Gate-Rev: "whoami-smoke"
EOF
chmod 0644 "$REV"

echo "==> Local backend"
curl -fsS --connect-timeout 2 http://127.0.0.1:8099/ | head
echo
echo "==> Via Traefik (may need DNS / ACME)"
curl -ksS --connect-timeout 5 --max-time 20 \
  --resolve "whoami.${DOMAIN}:443:127.0.0.1" \
  -w "\nHTTP=%{http_code}\n" \
  "https://whoami.${DOMAIN}/" | head -20

echo
echo "Public URL: https://whoami.${DOMAIN}/"
echo "Ensure DNS (Cloudflare/CNAME) points whoami.${DOMAIN} at the gate."
