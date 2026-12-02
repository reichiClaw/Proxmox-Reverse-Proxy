from __future__ import annotations

import os
from pathlib import Path

# gui/app/paths.py → repo root is parents[2]
REPO_ROOT = Path(os.environ.get("GATE_REPO_ROOT", Path(__file__).resolve().parents[2]))
CONFIG_DIR = Path(os.environ.get("GATE_CONFIG_DIR", REPO_ROOT / "config"))
BASE_ENV = CONFIG_DIR / "base.env"
BASE_ENV_EXAMPLE = CONFIG_DIR / "base.env.example"
TRAEFIK_YML = CONFIG_DIR / "traefik.yml"
DYNAMIC_DIR = CONFIG_DIR / "dynamic"
APPS_DIR = DYNAMIC_DIR / "apps"
PVE_YML = DYNAMIC_DIR / "pve.yml"
SITE_YML = DYNAMIC_DIR / "site.yml"
WWW_YML = DYNAMIC_DIR / "www.yml"
# Admin GUI route — lives under apps/ but is treated as a system service.
GATE_YML = APPS_DIR / "gate.yml"
MIDDLEWARES_YML = DYNAMIC_DIR / "middlewares.yml"
# Route ids that are always "system" (not deletable; only upstream editable).
SYSTEM_ROUTE_NAMES = frozenset({"pve", "gate", "site", "www"})
# Built-in apex placeholder (gate-site.service). Empty site upstream → this.
SITE_PLACEHOLDER_UPSTREAM = "http://127.0.0.1:8100"
# Editable HTML served by gate-site (Settings textarea). Packaged default is deploy/gate-site.html.
SITE_PLACEHOLDER_HTML = CONFIG_DIR / "site-placeholder.html"
SITE_PLACEHOLDER_DEFAULT = REPO_ROOT / "deploy" / "gate-site.html"
SITE_PLACEHOLDER_MAX_BYTES = 256 * 1024
TEMPLATE_YML = APPS_DIR / "_template.yml.example"
SETTINGS_FILE = CONFIG_DIR / "gui.env"
# Outside Traefik's watched tree — revision/status/backups live here.
STATUS_FILE = CONFIG_DIR / "runtime-status.json"
BACKUP_DIR = CONFIG_DIR / "backups"
# Touched after every publish so Traefik's top-level directory watcher reloads
# even when only a nested apps/*.yml changed (or a prior sibling read failed).
REVISION_YML = DYNAMIC_DIR / "gate-revision.yml"
# Local-only Traefik API (entryPoint traefik on 127.0.0.1:8090).
TRAEFIK_API_URL = os.environ.get("GATE_TRAEFIK_API", "http://127.0.0.1:8090")
