#!/usr/bin/env bash
# After `git reset --hard`, template Host(`*.example.com`) rules break the live
# domain (gate → Traefik 404). Re-apply DOMAIN from base.env and nudge Traefik.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DOMAIN=""
if [[ -f "$ROOT/config/base.env" ]]; then
  DOMAIN="$(grep -E '^DOMAIN=' "$ROOT/config/base.env" | head -1 | cut -d= -f2- | tr -d '"' | tr -d "'")"
fi
if [[ -z "$DOMAIN" || "$DOMAIN" == "example.com" ]]; then
  echo "Set DOMAIN in $ROOT/config/base.env first" >&2
  exit 1
fi

echo "==> example.com → ${DOMAIN} in all dynamic YAML"
find "$ROOT/config/dynamic" -type f \( -name '*.yml' -o -name '*.yaml' \) \
  -exec sed -i "s/example\\.com/${DOMAIN}/g" {} +

EMAIL="$(grep -E '^ACME_EMAIL=' "$ROOT/config/base.env" | head -1 | cut -d= -f2- | tr -d '"' | tr -d "'" || true)"
if [[ -n "${EMAIL:-}" && "$EMAIL" != *example.com ]]; then
  sed -i -E "s|^(\s*email:\s*).*$|\1${EMAIL}|" "$ROOT/config/traefik.yml"
  echo "==> ACME email → ${EMAIL}"
fi

# Prefer the dedicated gate host fixer (error-pages + gate.yml).
if [[ -x "$ROOT/scripts/fix-gate-host.sh" ]]; then
  bash "$ROOT/scripts/fix-gate-host.sh" "$DOMAIN"
fi

chown -R gate:gate "$ROOT/config/dynamic" 2>/dev/null || true
systemctl restart gate-admin
systemctl is-active gate-admin

echo "==> Expected: Host(\`gate.${DOMAIN}\`) in gate.yml"
grep -E 'rule:|url:' "$ROOT/config/dynamic/apps/gate.yml" | head -6

echo "==> Traefik routers"
curl -fsS --connect-timeout 2 http://127.0.0.1:8090/api/http/routers \
  | python3 -c "import json,sys; d=json.load(sys.stdin); dom='$DOMAIN';
[print(r.get('name'), r.get('rule'), r.get('status')) for r in d if dom in (r.get('rule') or '') or str(r.get('name','')).startswith(('gate@','pve@','site@','www@'))]" \
  || echo "Traefik API down — systemctl restart traefik"

echo
echo "Open https://gate.${DOMAIN}/ (Ctrl+Shift+R)."
