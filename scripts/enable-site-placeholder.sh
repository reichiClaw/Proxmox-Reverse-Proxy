#!/usr/bin/env bash
# Publish a fixed system placeholder on the apex domain and www.<DOMAIN>.
# Same class of route as pve/gate: not deletable; only upstream is editable.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DOMAIN=""
ACME_EMAIL=""
if [[ -f "$ROOT/config/base.env" ]]; then
  DOMAIN="$(grep -E '^DOMAIN=' "$ROOT/config/base.env" | head -1 | cut -d= -f2- | tr -d '"' | tr -d "'")"
  ACME_EMAIL="$(grep -E '^ACME_EMAIL=' "$ROOT/config/base.env" | head -1 | cut -d= -f2- | tr -d '"' | tr -d "'")"
fi
DOMAIN="${DOMAIN:-rcserver.io}"

echo "==> ACME contact email"
TRAEFIK_YML="$ROOT/config/traefik.yml"
CURRENT_EMAIL="$(grep -E '^\s*email:' "$TRAEFIK_YML" | head -1 | sed -E 's/.*email:\s*//' | tr -d '"' | tr -d "'")"
if [[ -z "$ACME_EMAIL" || "$ACME_EMAIL" == *example.com ]]; then
  echo "ERROR: config/base.env ACME_EMAIL is missing or still *@example.com" >&2
  echo "       Let's Encrypt rejects example.com contacts — set a real mailbox, e.g.:" >&2
  echo "       sed -i 's/^ACME_EMAIL=.*/ACME_EMAIL=you@yourdomain.com/' $ROOT/config/base.env" >&2
  exit 1
fi
if [[ "$CURRENT_EMAIL" != "$ACME_EMAIL" || "$CURRENT_EMAIL" == *example.com ]]; then
  echo "  syncing traefik.yml email: ${CURRENT_EMAIL:-<none>} -> ${ACME_EMAIL}"
  sed -i -E "s|^(\s*email:\s*).*$|\1${ACME_EMAIL}|" "$TRAEFIK_YML"
  # Drop only the ACME account object so Traefik re-registers with the new email.
  # Existing Certificates entries are kept.
  python3 - <<'PY' || true
import json
from pathlib import Path
p = Path("/var/lib/traefik/acme.json")
if not p.exists():
    raise SystemExit(0)
data = json.loads(p.read_text() or "{}")
changed = False
for blob in data.values():
    if isinstance(blob, dict) and "Account" in blob:
        blob.pop("Account", None)
        changed = True
if changed:
    p.write_text(json.dumps(data, indent=2) + "\n")
    print("  cleared ACME Account for re-registration (certs kept)")
PY
  NEED_TRAEFIK_RESTART=1
else
  echo "  ok: ${ACME_EMAIL}"
  NEED_TRAEFIK_RESTART=0
fi

echo "==> Installing gate-site (127.0.0.1:8100)"
install -d -m 0755 /usr/local/share/gate-site
install -m 0644 "$ROOT/deploy/gate-site.html" /usr/local/share/gate-site/index.html
install -m 0755 "$ROOT/deploy/gate-site.py" /usr/local/bin/gate-site.py
install -m 0644 "$ROOT/deploy/gate-site.service" /etc/systemd/system/gate-site.service
# Seed editable Settings HTML only when missing (never overwrite custom edits).
# Must be gate-owned — the admin GUI (User=gate) saves here from Settings.
PLACEHOLDER_HTML="$ROOT/config/site-placeholder.html"
if [[ ! -f "$PLACEHOLDER_HTML" ]]; then
  install -m 0644 "$ROOT/deploy/gate-site.html" "$PLACEHOLDER_HTML"
  echo "  seeded config/site-placeholder.html"
else
  echo "  keeping existing config/site-placeholder.html"
fi
chown gate:gate "$PLACEHOLDER_HTML" 2>/dev/null || true
chmod 0644 "$PLACEHOLDER_HTML" 2>/dev/null || true
systemctl daemon-reload
systemctl enable --now gate-site.service
systemctl restart gate-site.service
systemctl is-active gate-site.service

# Top-level next to pve.yml (not under apps/)
SITE_YML="$ROOT/config/dynamic/site.yml"
# Remove legacy apps/site.yml so it does not duplicate / confuse the GUI
rm -f "$ROOT/config/dynamic/apps/site.yml"

# Keep custom upstream if site.yml already points elsewhere (and is not a redirect).
UPSTREAM="http://127.0.0.1:8100"
if [[ -f "$SITE_YML" ]] && ! grep -q 'redirectRegex' "$SITE_YML"; then
  PREV="$(grep -E '^\s*-\s*url:' "$SITE_YML" | head -1 | sed -E 's/.*url:\s*"([^"]+)".*/\1/' || true)"
  if [[ -n "${PREV:-}" ]]; then
    UPSTREAM="$PREV"
  fi
fi

DOMAIN_RE="${DOMAIN//./\\.}"
WWW_YML="$ROOT/config/dynamic/www.yml"
WWW_TARGET="https://${DOMAIN}/"
if [[ -f "$WWW_YML" ]]; then
  PREV_T="$(grep -E '^\s*replacement:' "$WWW_YML" | head -1 | sed -E "s/.*replacement:\s*'([^']+)'.*/\1/" | sed -E 's|/(\$\{?1\}?)$||' || true)"
  # Keep a custom target only when it already points at this DOMAIN (never example.com templates).
  if [[ -n "${PREV_T:-}" && "$PREV_T" == https://* && "$PREV_T" == *"://${DOMAIN}"* ]]; then
    WWW_TARGET="$PREV_T"
  fi
fi
WWW_ORIGIN="$(python3 -c "from urllib.parse import urlsplit; p=urlsplit('${WWW_TARGET}'); print(f'{p.scheme}://{p.netloc}')")"

echo "==> Writing apex site.yml (HTML/proxy) + www.yml (redirect → ${WWW_ORIGIN}/)"
cat >"$SITE_YML" <<EOF
# Managed by scripts/enable-site-placeholder.sh — apex homepage
# www is config/dynamic/www.yml (redirect)

http:
  routers:
    site:
      rule: "Host(\`${DOMAIN}\`)"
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
          - url: "${UPSTREAM}"
EOF
# Traefik must read every dynamic/*.yml — never leave 0600 here.
chmod 0644 "$SITE_YML"
chown gate:gate "$SITE_YML" 2>/dev/null || true
echo "  site.yml -> Host(\`${DOMAIN}\`) upstream=${UPSTREAM} mode=$(stat -c '%a' "$SITE_YML" 2>/dev/null || echo '?')"

cat >"$WWW_YML" <<EOF
# Managed by scripts/enable-site-placeholder.sh — www → apex redirect
# Edit target in Gate GUI: Services → www

http:
  middlewares:
    www-redirect:
      redirectRegex:
        permanent: true
        regex: '^https://www\\.${DOMAIN_RE}/(.*)'
        replacement: '${WWW_ORIGIN}/\${1}'
  routers:
    www:
      rule: "Host(\`www.${DOMAIN}\`)"
      entryPoints:
        - websecure
      tls:
        certResolver: le
      middlewares:
        - www-redirect
      service: noop@internal
EOF
chmod 0644 "$WWW_YML"
chown gate:gate "$WWW_YML" 2>/dev/null || true
rm -f "$ROOT/config/dynamic/apps/www.yml" "$ROOT/config/dynamic/apps/site.yml"

# Ensure every dynamic YAML is Traefik-readable (0600 breaks the file provider).
find "$ROOT/config/dynamic" -type f -name '*.yml' -exec chmod 0644 {} + 2>/dev/null || true

if [[ "${NEED_TRAEFIK_RESTART:-0}" == "1" ]]; then
  echo "==> Restarting Traefik (ACME email changed)"
  systemctl restart traefik.service
  sleep 2
fi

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
  install -m 0644 "$WWW_YML" /etc/traefik/dynamic/www.yml
  if [[ -f "$REV" ]]; then
    install -m 0644 "$REV" /etc/traefik/dynamic/gate-revision.yml
  fi
else
  echo "WARN: /etc/traefik/dynamic missing"
fi

site_router_loaded() {
  curl -fsS --connect-timeout 2 http://127.0.0.1:8090/api/http/routers 2>/dev/null \
    | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if any((r.get("name") or "").startswith("site@") for r in d) else 1)' \
    2>/dev/null
}

echo "==> Traefik routers (API)"
if curl -fsS --connect-timeout 2 http://127.0.0.1:8090/api/http/routers >/tmp/gate-routers.json 2>/dev/null; then
  python3 - "$DOMAIN" <<'PY' || true
import json, sys
from pathlib import Path
domain = sys.argv[1]
data = json.loads(Path("/tmp/gate-routers.json").read_text())
site = [r for r in data if (r.get("name") or "").startswith("site@")]
if site:
    for r in site:
        print(f"  {r.get('name')}: {r.get('rule')} status={r.get('status')}")
else:
    print("  ERROR: site@file missing — Traefik has not loaded config/dynamic/site.yml")
for r in sorted(data, key=lambda x: x.get("name") or ""):
    rule = r.get("rule") or ""
    name = r.get("name") or ""
    if domain in rule and not name.startswith("site@"):
        print(f"  {name}: {rule} status={r.get('status')}")
PY
  if ! site_router_loaded; then
    echo "==> site@file still missing — restarting Traefik to force reload"
    systemctl restart traefik.service
    sleep 3
    if site_router_loaded; then
      echo "  ok: site@file loaded after Traefik restart"
    else
      echo "  STILL missing. Check: ls -la $SITE_YML; journalctl -u traefik -n 80 --no-pager | grep -iE 'site|error|permission'"
    fi
  fi
else
  echo "  Traefik API 127.0.0.1:8090 unreachable — restart traefik after updating traefik.yml"
  systemctl restart traefik.service || true
  sleep 2
fi

echo "==> ACME certs covering ${DOMAIN}"
ACME_JSON=/var/lib/traefik/acme.json
python3 - "$ACME_JSON" "$DOMAIN" <<'PY' || true
import json, sys
from pathlib import Path
path, domain = Path(sys.argv[1]), sys.argv[2]
www = "www." + domain
if not path.exists():
    print(f"  missing {path}")
    raise SystemExit(0)
data = json.loads(path.read_text() or "{}")
found = []
for resolver, blob in (data or {}).items():
    if not isinstance(blob, dict):
        continue
    for cert in blob.get("Certificates") or []:
        dom = cert.get("domain") or {}
        main = dom.get("main") or ""
        sans = dom.get("sans") or []
        names = [main, *sans]
        if domain in names or www in names:
            found.append((resolver, main, sans))
if found:
    for resolver, main, sans in found:
        print(f"  ok resolver={resolver} main={main} sans={sans}")
else:
    print(f"  MISSING — no certificate for {domain} / {www} in acme.json")
    print("  With sniStrict=true Traefik rejects HTTPS until ACME succeeds.")
    print("  Check: dig +short A", domain, "; journalctl -u traefik -n 80 --no-pager | grep -i acme")
PY

echo "==> DNS"
dig +short A "$DOMAIN" 2>/dev/null | head -5 || true
dig +short AAAA "$DOMAIN" 2>/dev/null | head -3 || true
dig +short CNAME "www.$DOMAIN" 2>/dev/null | head -3 || true

echo "==> Via Traefik"
# Prefer openssl s_client SNI check so "unrecognized_name" is obvious
echo | openssl s_client -connect 127.0.0.1:443 -servername "${DOMAIN}" 2>&1 | \
  grep -E 'subject=|issuer=|error|Verification|unrecognized' | head -8 || true
HTTP_CODE="$(curl -ksS --connect-timeout 5 --max-time 20 \
  --resolve "${DOMAIN}:443:127.0.0.1" \
  -o /tmp/gate-site-apex.body -w "%{http_code}" \
  "https://${DOMAIN}/" || true)"
echo "apex HTTP=${HTTP_CODE}"
head -8 /tmp/gate-site-apex.body 2>/dev/null || true
HTTP_WWW="$(curl -ksS --connect-timeout 5 --max-time 20 \
  --resolve "www.${DOMAIN}:443:127.0.0.1" \
  -o /tmp/gate-site-www.body -w "%{http_code}" \
  "https://www.${DOMAIN}/" || true)"
echo "www HTTP=${HTTP_WWW}"
head -8 /tmp/gate-site-www.body 2>/dev/null || true

if [[ "${HTTP_CODE}" != "200" && "${HTTP_CODE}" != "301" && "${HTTP_CODE}" != "302" ]]; then
  echo
  echo "HTTPS for apex is not ready yet (often: no LE cert → sniStrict closes the handshake)."
  echo "Fix DNS for ${DOMAIN} to this Gate, then:"
  echo "  journalctl -u traefik -n 100 --no-pager | grep -iE 'acme|${DOMAIN}|error'"
  echo "  systemctl restart traefik   # retries ACME"
  echo "Until the cert exists, open http://127.0.0.1:8100/ on the CT to see the HTML page."
fi

echo
echo "GUI: Services → site (system / fixed apex+www)"
echo "Public: https://${DOMAIN}/  and  https://www.${DOMAIN}/"
echo "DNS: apex A/AAAA + www CNAME to the gate (required for LE HTTP-01)."
