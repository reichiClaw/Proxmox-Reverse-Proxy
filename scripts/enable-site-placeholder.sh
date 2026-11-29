#!/usr/bin/env bash
# Publish a fixed system placeholder on the apex domain and www.<DOMAIN>.
# Same class of route as pve/gate: not deletable; only upstream is editable.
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

# Top-level next to pve.yml (not under apps/)
SITE_YML="$ROOT/config/dynamic/site.yml"
# Remove legacy apps/site.yml so it does not duplicate / confuse the GUI
rm -f "$ROOT/config/dynamic/apps/site.yml"

echo "==> Writing system site route for ${DOMAIN} + www.${DOMAIN}"
cat >"$SITE_YML" <<EOF
# Managed by scripts/enable-site-placeholder.sh — system route (like pve/gate)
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

echo "==> Traefik dynamic path"
if [[ -L /etc/traefik/dynamic ]]; then
  echo "symlink: /etc/traefik/dynamic -> $(readlink -f /etc/traefik/dynamic)"
elif [[ -d /etc/traefik/dynamic ]]; then
  echo "WARN: /etc/traefik/dynamic is a real directory (not symlink to $ROOT/config/dynamic)"
  echo "      Copying site.yml into Traefik's tree so the router loads."
  install -m 0644 "$SITE_YML" /etc/traefik/dynamic/site.yml
  if [[ -f "$REV" ]]; then
    install -m 0644 "$REV" /etc/traefik/dynamic/gate-revision.yml
  fi
else
  echo "WARN: /etc/traefik/dynamic missing"
fi

echo "==> Traefik routers (API)"
if curl -fsS --connect-timeout 2 http://127.0.0.1:8090/api/http/routers >/tmp/gate-routers.json 2>/dev/null; then
  python3 - <<'PY' || true
import json
from pathlib import Path
data = json.loads(Path("/tmp/gate-routers.json").read_text())
hits = [r for r in data if "site" in str(r.get("name","")).lower() or "rcserver" in str(r.get("rule","")).lower() or "Host(`" in str(r.get("rule",""))]
for r in data:
    rule = r.get("rule") or ""
    name = r.get("name") or ""
    if "site" in name.lower() or (DOMAIN := "") or True:
        pass
for r in sorted(data, key=lambda x: x.get("name") or ""):
    name = r.get("name") or ""
    rule = r.get("rule") or ""
    if "site@" in name or name.startswith("site@") or name == "site" or "Host(`" in rule and "www." in rule:
        print(f"  {name}: {rule} status={r.get('status')} provider={r.get('provider')}")
# Also show any router whose rule mentions the apex without a subdomain label left of domain — printed above filter may miss; dump Host rules containing domain from env via file
PY
  # Show routers that mention this domain
  grep -oE '"name":"[^"]*site[^"]*"|"rule":"Host\(`[^`]+`\)[^"]*"' /tmp/gate-routers.json | head -40 || true
  python3 - "$DOMAIN" <<'PY' || true
import json, sys
from pathlib import Path
domain = sys.argv[1]
data = json.loads(Path("/tmp/gate-routers.json").read_text())
found = False
for r in data:
    rule = r.get("rule") or ""
    name = r.get("name") or ""
    if domain in rule or name.startswith("site@"):
        print(f"  {name}: {rule} status={r.get('status')}")
        found = True
if not found:
    print(f"  (no router mentioning {domain} / site — Traefik has not loaded site.yml)")
PY
else
  echo "  Traefik API 127.0.0.1:8090 unreachable — restart traefik after updating traefik.yml"
fi

echo "==> Via Traefik"
# Prefer openssl s_client SNI check so "unrecognized_name" is obvious
echo | openssl s_client -connect 127.0.0.1:443 -servername "${DOMAIN}" 2>&1 | \
  grep -E 'subject=|issuer=|error|Verification|unrecognized' | head -8 || true
curl -ksS --connect-timeout 5 --max-time 20 \
  --resolve "${DOMAIN}:443:127.0.0.1" \
  -w "\napex HTTP=%{http_code}\n" \
  "https://${DOMAIN}/" | head -8 || true
curl -ksS --connect-timeout 5 --max-time 20 \
  --resolve "www.${DOMAIN}:443:127.0.0.1" \
  -w "\nwww HTTP=%{http_code}\n" \
  "https://www.${DOMAIN}/" | head -8 || true

echo
echo "GUI: Services → site (system / fixed apex+www)"
echo "Public: https://${DOMAIN}/  and  https://www.${DOMAIN}/"
echo "DNS: apex A/AAAA + www CNAME to the gate."
