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

echo "==> Writing whoami route for whoami.${DOMAIN} → http://127.0.0.1:8099 (rate-limited)"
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
        - whoami-ratelimit

  services:
    whoami:
      loadBalancer:
        passHostHeader: true
        servers:
          - url: "http://127.0.0.1:8099"
EOF
chmod 0644 "$WHOAMI_YML"
chown gate:gate "$WHOAMI_YML" 2>/dev/null || true

# Ensure middleware definition is present (repo middlewares.yml may already have it)
if ! grep -q 'whoami-ratelimit:' "$ROOT/config/dynamic/middlewares.yml" 2>/dev/null; then
  echo "WARNING: whoami-ratelimit missing from middlewares.yml — pull latest repo."
fi

# Nudge Traefik file watcher (valid middleware stub — not empty http:{})
REV="$ROOT/config/dynamic/gate-revision.yml"
TS="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
cat >"$REV" <<EOF
# Auto-updated by enable-whoami-smoke.sh
http:
  middlewares:
    gate-rev:
      headers:
        customRequestHeaders:
          X-Gate-Rev: "${TS}"
EOF
chmod 0644 "$REV"

systemctl restart gate-whoami.service
sleep 1

echo "==> Local backend"
curl -fsS --connect-timeout 2 http://127.0.0.1:8099/ | head
echo
echo "==> JSON"
curl -fsS --connect-timeout 2 'http://127.0.0.1:8099/?format=json' | head
echo
echo "==> Via Traefik (may need DNS / ACME)"
curl -ksS --connect-timeout 5 --max-time 20 \
  --resolve "whoami.${DOMAIN}:443:127.0.0.1" \
  -H "X-Forwarded-For: 203.0.113.50" \
  -w "\nHTTP=%{http_code}\n" \
  "https://whoami.${DOMAIN}/" | head -25

echo
echo "Public URL: https://whoami.${DOMAIN}/"
echo "JSON:       https://whoami.${DOMAIN}/?format=json"
echo "Ensure DNS (Cloudflare/CNAME) points whoami.${DOMAIN} at the gate."
echo "Rate limit: whoami-ratelimit (5/s avg, burst 20) on the Traefik route."
