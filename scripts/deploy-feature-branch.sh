#!/usr/bin/env bash
# Deploy a feature branch onto the live Gate CT without wiping production config.
#
# Default branch is the config-reliability PR (site placeholder + publish fixes).
# Run as root inside the Gate LXC:
#   bash /opt/gate/scripts/deploy-feature-branch.sh
#   bash /opt/gate/scripts/deploy-feature-branch.sh cursor/gate-config-reliability-1e72
set -euo pipefail

ROOT=/opt/gate
BRANCH="${1:-cursor/gate-config-reliability-1e72}"
cd "$ROOT"

if [[ ! -d .git ]]; then
  echo "Not a git checkout: $ROOT" >&2
  exit 1
fi

DOMAIN=""
if [[ -f config/base.env ]]; then
  DOMAIN="$(grep -E '^DOMAIN=' config/base.env | head -1 | cut -d= -f2- | tr -d '"' | tr -d "'")"
fi
DOMAIN="${DOMAIN:-rcserver.io}"

echo "== preserve live secrets / ACME / env =="
KEEP=(
  config/base.env
  config/gui.env
  config/cloudflare.env
  config/acme.json
  config/traefik.yml
)
STASH_DIR="$(mktemp -d /tmp/gate-live-XXXXXX)"
for f in "${KEEP[@]}"; do
  if [[ -f "$ROOT/$f" ]]; then
    mkdir -p "$STASH_DIR/$(dirname "$f")"
    cp -a "$ROOT/$f" "$STASH_DIR/$f"
    echo "  kept $f"
  fi
done
# Keep all live app routes (gotify, etc.)
if [[ -d config/dynamic/apps ]]; then
  mkdir -p "$STASH_DIR/config/dynamic/apps"
  cp -a config/dynamic/apps/. "$STASH_DIR/config/dynamic/apps/" 2>/dev/null || true
  echo "  kept config/dynamic/apps/"
fi
for f in config/dynamic/pve.yml config/dynamic/middlewares.yml; do
  if [[ -f "$ROOT/$f" ]]; then
    mkdir -p "$STASH_DIR/$(dirname "$f")"
    cp -a "$ROOT/$f" "$STASH_DIR/$f"
    echo "  kept $f"
  fi
done

echo "== fix git ownership (root-owned .git breaks gate fetch) =="
# Earlier root git commands leave .git/objects root-owned; gate then cannot fetch.
chown -R gate:gate "$ROOT"
git config --global --add safe.directory "$ROOT" 2>/dev/null || true

echo "== fetch + checkout ${BRANCH} =="
# Explicit refspec: some checkouts only update FETCH_HEAD and never create origin/<branch>.
runuser -u gate -- git -C "$ROOT" fetch origin \
  "+refs/heads/${BRANCH}:refs/remotes/origin/${BRANCH}"
# Live enable script often leaves a dirty apps/site.yml that blocks checkout.
runuser -u gate -- git -C "$ROOT" stash push -u -m "pre-deploy-site" -- \
  config/dynamic/apps/site.yml config/dynamic/site.yml 2>/dev/null || true
rm -f "$ROOT/config/dynamic/apps/site.yml"
if runuser -u gate -- git -C "$ROOT" rev-parse --verify "origin/${BRANCH}" >/dev/null 2>&1; then
  runuser -u gate -- git -C "$ROOT" checkout -B "$BRANCH" "origin/${BRANCH}"
else
  # Fallback: whatever fetch left in FETCH_HEAD
  runuser -u gate -- git -C "$ROOT" checkout -B "$BRANCH" FETCH_HEAD
fi

echo "== restore live config over branch templates =="
for f in "${KEEP[@]}" config/dynamic/pve.yml config/dynamic/middlewares.yml; do
  if [[ -f "$STASH_DIR/$f" ]]; then
    cp -a "$STASH_DIR/$f" "$ROOT/$f"
  fi
done
if [[ -d "$STASH_DIR/config/dynamic/apps" ]]; then
  mkdir -p "$ROOT/config/dynamic/apps"
  cp -a "$STASH_DIR/config/dynamic/apps/." "$ROOT/config/dynamic/apps/"
fi
chown -R gate:gate "$ROOT/config"
rm -rf "$STASH_DIR"

echo "== verify GUI template has Homepage dropdown =="
if ! grep -q 'name="site_mode"' "$ROOT/gui/app/templates/service_form.html"; then
  echo "ERROR: service_form.html has no site_mode — wrong tree?" >&2
  runuser -u gate -- git -C "$ROOT" log -1 --oneline
  exit 1
fi
runuser -u gate -- git -C "$ROOT" log -1 --oneline
grep -n 'site_mode\|Homepage' "$ROOT/gui/app/templates/service_form.html" | head -5

echo "== restart gate-admin =="
systemctl restart gate-admin.service
systemctl is-active gate-admin.service

echo "== enable HTML placeholder (apex + www) =="
bash "$ROOT/scripts/enable-site-placeholder.sh"

echo
echo "Done. Hard-refresh the Gate GUI (Ctrl+Shift+R), then open Services → site."
echo "Expect a Homepage dropdown. Public: https://${DOMAIN}/ and https://www.${DOMAIN}/"
