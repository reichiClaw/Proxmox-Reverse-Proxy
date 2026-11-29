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

echo "== Traefik up + routers =="
systemctl is-active traefik
curl -fsS --connect-timeout 2 http://127.0.0.1:8090/api/http/routers \
  | python3 -c "import json,sys; d=json.load(sys.stdin); print('  routers', len(d));
[print(' ', r.get('name'), r.get('status')) for r in d if str(r.get('name','')).startswith(('gate@','site@','www@','pve@','whoami@'))]" \
  || echo "  WARN: Traefik API 8090 unreachable"

echo "== wait for ACME (HTTP-01 on :80; HTTPS fails until certs exist) =="
# Need at least gate + apex; www/pve/whoami are nice-to-have in the same run.
HOSTS=("gate.${DOMAIN}" "${DOMAIN}" "www.${DOMAIN}" "whoami.${DOMAIN}" "pve.${DOMAIN}")
REQUIRED=("gate.${DOMAIN}" "${DOMAIN}")
for round in $(seq 1 20); do
  for host in "${HOSTS[@]}"; do
    curl -ksS --connect-timeout 3 --max-time 20 \
      --resolve "${host}:443:127.0.0.1" \
      -o /dev/null "https://${host}/" 2>/dev/null || true
  done
  mapfile -t HAVE < <(python3 - "$ACME" <<'PY'
import json,sys
from pathlib import Path
data=json.loads(Path(sys.argv[1]).read_text() or "{}")
names=set()
for blob in (data or {}).values():
  if not isinstance(blob, dict):
    continue
  for c in blob.get("Certificates") or []:
    d=c.get("domain") or {}
    if d.get("main"):
      names.add(d["main"])
    for s in d.get("sans") or []:
      names.add(s)
print("\n".join(sorted(names)))
PY
)
  echo "  round ${round}/20 — have: ${HAVE[*]:-none}"
  missing=0
  for need in "${REQUIRED[@]}"; do
    ok=0
    for h in "${HAVE[@]:-}"; do
      [[ "$h" == "$need" ]] && ok=1 && break
    done
    [[ "$ok" -eq 1 ]] || missing=1
  done
  if [[ "$missing" -eq 0 ]]; then
    break
  fi
  sleep 5
done

echo "== certificates in acme.json =="
python3 - "$ACME" <<'PY' || true
import json, sys
from pathlib import Path
p = Path(sys.argv[1])
data = json.loads(p.read_text() or "{}")
found = False
for res, blob in (data or {}).items():
    if not isinstance(blob, dict):
        continue
    for c in blob.get("Certificates") or []:
        found = True
        d = c.get("domain") or {}
        print(f"  {res}: main={d.get('main')} sans={d.get('sans')}")
if not found:
    print("  (none yet)")
PY

echo "== recent ACME / TLS errors =="
journalctl -u traefik -n 120 --no-pager | grep -iE 'acme|certificate|error|unable' | tail -40 || true

echo "== local :80 check (ACME needs this reachable from the internet) =="
ss -lntp | grep -E ':80 |:443 ' || true
curl -sS -o /dev/null -w "  http://127.0.0.1/ → %{http_code}\n" --connect-timeout 3 http://127.0.0.1/ || true

echo
python3 - "$ACME" "$DOMAIN" <<'PY'
import json,sys
from pathlib import Path
data=json.loads(Path(sys.argv[1]).read_text() or "{}")
domain=sys.argv[2]
names=set()
for blob in (data or {}).values():
  if not isinstance(blob, dict):
    continue
  for c in blob.get("Certificates") or []:
    d=c.get("domain") or {}
    if d.get("main"):
      names.add(d["main"])
    for s in d.get("sans") or []:
      names.add(s)
need=[f"gate.{domain}", domain]
missing=[n for n in need if n not in names]
if missing:
    print("PARTIAL — still missing certs for:", ", ".join(missing))
    print("Keep triggering:")
    for n in missing:
        print(f"  curl -ksS --resolve {n}:443:127.0.0.1 https://{n}/ -o /dev/null")
    print("Or: journalctl -u traefik -f | grep -i acme")
    raise SystemExit(1)
print("OK — production certs for gate + apex present. Traefik auto-renews via acme.json.")
print("Uncheck staging in Gate → Settings if still checked.")
print(f"Hard-refresh https://{domain}/ and https://gate.{domain}/")
PY
