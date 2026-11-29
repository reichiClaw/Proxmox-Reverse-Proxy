#!/usr/bin/env bash
# Flip Traefik from Let’s Encrypt staging → production and force re-issue.
# Clears acme.json (backed up) so EVERY host — gate, pve, site, www, apps —
# gets a new production cert. Traefik renews them automatically afterwards.
#
# Run inside the Gate CT as root:
#   bash /opt/gate/scripts/switch-acme-prod.sh
set -euo pipefail

ROOT=/opt/gate
TRAEFIK_YML="$ROOT/config/traefik.yml"
ETC_YML=/etc/traefik/traefik.yml
ACME=/var/lib/traefik/acme.json
PROD=https://acme-v02.api.letsencrypt.org/directory

DOMAIN=""
if [[ -f "$ROOT/config/base.env" ]]; then
  DOMAIN="$(grep -E '^DOMAIN=' "$ROOT/config/base.env" | head -1 | cut -d= -f2- | tr -d '"' | tr -d "'")"
fi
DOMAIN="${DOMAIN:-rcserver.io}"

if [[ ! -f $TRAEFIK_YML ]]; then
  echo "Missing $TRAEFIK_YML" >&2
  exit 1
fi

EMAIL="$(grep -E '^\s*email:' "$TRAEFIK_YML" | head -1 | sed -E 's/.*email:\s*//' | tr -d '"' | tr -d "'")"
if [[ -z "$EMAIL" || "$EMAIL" == *example.com ]]; then
  echo "ACME email in traefik.yml is missing or still *@example.com — fix it first." >&2
  exit 1
fi

# Point the active (uncommented) caServer at production.
if grep -qE '^[[:space:]]*caServer:' "$TRAEFIK_YML"; then
  sed -i -E \
    's|^([[:space:]]*caServer:[[:space:]]*).+$|\1'"${PROD}"'|' \
    "$TRAEFIK_YML"
else
  sed -i -E \
    "s|^([[:space:]]*email:[[:space:]].*)$|\1\n      caServer: ${PROD}|" \
    "$TRAEFIK_YML"
fi

# If Traefik reads a separate copy, sync it.
if [[ -e $ETC_YML ]] && [[ ! $ETC_YML -ef $TRAEFIK_YML ]]; then
  echo "NOTE: $ETC_YML is not a symlink to the repo file — patching it too"
  sed -i -E \
    's|^([[:space:]]*caServer:[[:space:]]*).+$|\1'"${PROD}"'|' \
    "$ETC_YML" || true
fi

echo "== active caServer / email =="
grep -nE '^[[:space:]]*(email|caServer):' "$TRAEFIK_YML" || true

echo "== clearing staging ACME store (backed up) =="
systemctl stop traefik
if [[ -f $ACME ]]; then
  bak="${ACME}.staging.bak.$(date +%Y%m%d%H%M%S)"
  mv "$ACME" "$bak"
  echo "  backed up → $bak"
fi
touch "$ACME"
chmod 600 "$ACME"
chown root:root "$ACME" 2>/dev/null || true
systemctl start traefik
sleep 2

echo "== trigger production issuance (SNI to this CT) =="
for host in "gate.${DOMAIN}" "whoami.${DOMAIN}" "pve.${DOMAIN}" "${DOMAIN}" "www.${DOMAIN}"; do
  code="$(curl -ksS --connect-timeout 5 --max-time 30 \
    --resolve "${host}:443:127.0.0.1" \
    -o /dev/null -w "%{http_code}" \
    "https://${host}/" || true)"
  echo "  ${host} → HTTP ${code}"
done

sleep 3
echo "== certificates now in acme.json =="
python3 - "$ACME" <<'PY' || true
import json, sys
from pathlib import Path
p = Path(sys.argv[1])
data = json.loads(p.read_text() or "{}")
for res, blob in (data or {}).items():
    if not isinstance(blob, dict):
        continue
    for c in blob.get("Certificates") or []:
        d = c.get("domain") or {}
        print(f"  {res}: main={d.get('main')} sans={d.get('sans')}")
PY

echo
echo "Done. Traefik will auto-renew before expiry (managed via acme.json)."
echo "In Gate → Settings: uncheck “Use Let’s Encrypt staging CA” if still checked."
echo "Browser: hard-refresh https://${DOMAIN}/ and https://gate.${DOMAIN}/"
echo "Logs: journalctl -u traefik -n 80 --no-pager | grep -iE 'acme|error|${DOMAIN}'"
