from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from .paths import (
    APPS_DIR,
    BASE_ENV,
    BASE_ENV_EXAMPLE,
    CONFIG_DIR,
    DYNAMIC_DIR,
    GATE_YML,
    PVE_YML,
    REVISION_YML,
    SETTINGS_FILE,
    SITE_PLACEHOLDER_DEFAULT,
    SITE_PLACEHOLDER_HTML,
    SITE_PLACEHOLDER_MAX_BYTES,
    SITE_PLACEHOLDER_UPSTREAM,
    SITE_YML,
    SYSTEM_ROUTE_NAMES,
    TRAEFIK_YML,
    WWW_YML,
)
from . import statusstore

# Values written into Traefik YAML or Host(`...`) rules are validated against
# strict allowlists. This is the barrier that keeps an authenticated GUI admin
# (or a compromised session) from injecting arbitrary Traefik configuration —
# routers, middlewares, or catch-all rules — through crafted form input.
NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
DOMAIN_RE = re.compile(
    r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]([a-z0-9-]{0,61}[a-z0-9])?$"
)
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
MIDDLEWARE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
UPSTREAM_HOST_RE = re.compile(r"^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$")
UPSTREAM_IPV6_RE = re.compile(r"^[0-9a-f:]+$")
UPSTREAM_PATH_RE = re.compile(r"^/[A-Za-z0-9._~%/-]*$")
# Public path prefix on the Host (PathPrefix). Empty = whole host.
ROUTE_PATH_RE = re.compile(r"^(/[A-Za-z0-9._~%-]+)+/?$")
HOST_RE = re.compile(r"Host\(`([^`]+)`\)")
PATH_PREFIX_RE = re.compile(r"PathPrefix\(`([^`]+)`\)")
RESERVED_NAMES = {"_template", "admin", "gate", "traefik", "site", "www"}
# Path-based routers need higher priority than the catch-all Host() sibling.
PATH_ROUTE_PRIORITY = 100
# Route kinds: reverse-proxy, HTTP redirect, or built-in HTML placeholder (site).
KIND_PROXY = "proxy"
KIND_REDIRECT = "redirect"
KIND_PLACEHOLDER = "placeholder"
ROUTE_KINDS = frozenset({KIND_PROXY, KIND_REDIRECT, KIND_PLACEHOLDER})

STAGING_CA = "https://acme-staging-v02.api.letsencrypt.org/directory"
PROD_CA = "https://acme-v02.api.letsencrypt.org/directory"


def split_public_host(host: str, known_domains: list[str] | None = None) -> tuple[str, str]:
    """Split ``host`` into (subdomain_label, registrable_domain).

    Apex hosts that equal a configured domain (e.g. ``rcserver.io``) return
    ``("", "rcserver.io")`` — never the bogus domain ``"io"``.
    """
    host = (host or "").strip().lower().rstrip(".")
    if not host:
        return "", ""
    known = list(known_domains) if known_domains is not None else []
    if not known:
        try:
            known = load_settings().allowed_domains
        except Exception:  # noqa: BLE001 — parse-time / tests without full settings
            known = []
    if host in known:
        return "", host
    for domain in sorted(known, key=len, reverse=True):
        suffix = "." + domain
        if host.endswith(suffix):
            rest = host[: -len(suffix)]
            # Path-style multi-label left side: keep first label as subdomain id.
            return (rest.split(".", 1)[0] if rest else ""), domain
    parts = host.split(".")
    if len(parts) <= 2:
        return "", host
    return parts[0], ".".join(parts[1:])


@dataclass
class Service:
    name: str
    host: str
    upstream: str
    middlewares: list[str] = field(default_factory=list)
    source: str = "app"  # app | system
    path: Path | None = None
    tls: bool = True
    # URL path prefix (e.g. "/webhook"); empty means the whole host.
    route_path: str = ""
    # When True with route_path, Traefik stripPrefix removes that prefix
    # before proxying (e.g. /admin/x → backend sees /x). Default off.
    strip_prefix: bool = False
    # First DNS label of the public host; empty string = apex (no subdomain).
    # Set differently to attach a path route onto another service's host
    # (e.g. name=gotify-webhook, subdomain=gotify, route_path=/webhook).
    subdomain: str = ""
    # proxy | redirect | placeholder — redirect stores target URL in upstream.
    kind: str = KIND_PROXY

    def __post_init__(self) -> None:
        # Empty subdomain means "derive from host" (apex → still empty).
        if self.host and not self.subdomain:
            label, _ = split_public_host(self.host)
            object.__setattr__(self, "subdomain", label)
        if self.kind not in ROUTE_KINDS:
            object.__setattr__(self, "kind", KIND_PROXY)

    @property
    def public_url(self) -> str:
        if not self.host:
            return ""
        return f"https://{self.host}{self.route_path}"

    @property
    def domain(self) -> str:
        """Registrable domain (apex), never a TLD fragment like ``io``."""
        _, base = split_public_host(self.host)
        return base

    @property
    def uses_placeholder(self) -> bool:
        """True when apex still points at the built-in placeholder page."""
        return self.kind == KIND_PLACEHOLDER or (
            self.name == "site" and is_site_placeholder_upstream(self.upstream)
        )

    @property
    def is_redirect(self) -> bool:
        return self.kind == KIND_REDIRECT


def is_site_placeholder_upstream(upstream: str) -> bool:
    u = (upstream or "").strip().rstrip("/")
    return not u or u == SITE_PLACEHOLDER_UPSTREAM.rstrip("/")


def resolve_site_upstream(upstream: str | None) -> str:
    """Empty / placeholder marker → local gate-site; otherwise a normal URL."""
    raw = (upstream or "").strip()
    if is_site_placeholder_upstream(raw):
        return SITE_PLACEHOLDER_UPSTREAM
    return validate_upstream(raw)


def normalize_route_kind(kind: str | None, *, default: str = KIND_PROXY) -> str:
    k = (kind or default).strip().lower()
    if k not in ROUTE_KINDS:
        raise ValueError(f"Unknown route mode '{kind}'. Use proxy or redirect.")
    return k


def redirect_target_origin(url: str) -> str:
    """Scheme://host[:port] used as the redirect destination origin."""
    url = validate_upstream(url)
    parts = urlsplit(url)
    netloc = parts.netloc
    return f"{parts.scheme}://{netloc}"


def _extract_redirect_target(middlewares_doc: dict, router_mws: list[str]) -> str | None:
    """Return redirect target URL if the router uses a redirectRegex middleware."""
    for mw_name in router_mws:
        mw = (middlewares_doc or {}).get(mw_name) or {}
        rr = mw.get("redirectRegex") if isinstance(mw, dict) else None
        if not isinstance(rr, dict):
            continue
        repl = str(rr.get("replacement") or "").strip()
        if not repl:
            continue
        # Path-preserving form: https://apex/${1}  or  https://apex/$1
        repl = re.sub(r"/?\$\{?1\}?$", "", repl)
        try:
            return validate_upstream(repl if "://" in repl else f"https://{repl}")
        except ValueError:
            return repl
    return None


@dataclass
class Settings:
    domain: str = "example.com"
    extra_domains: list[str] = field(default_factory=list)
    acme_email: str = "admin@example.com"
    acme_staging: bool = True
    admin_user: str = "admin"
    # password hash stored in gui.env; empty means not configured yet
    admin_password_hash: str = ""
    # base32 TOTP secret; empty means 2FA disabled
    totp_secret: str = ""

    @property
    def totp_enabled(self) -> bool:
        return bool(self.totp_secret)

    @property
    def allowed_domains(self) -> list[str]:
        seen: list[str] = [self.domain]
        for domain in self.extra_domains:
            if domain and domain not in seen:
                seen.append(domain)
        return seen


def _read_env_file(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.exists():
        return data
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        data[key.strip()] = value.strip().strip('"').strip("'")
    return data


def _write_env_file(path: Path, values: dict[str, str], header: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [header.rstrip(), ""]
    for key, value in values.items():
        # Newlines in a value would let one field smuggle extra variables
        # into the env file (which systemd may load) — reject outright.
        if any(c in f"{key}{value}" for c in ("\n", "\r", "\0")):
            raise ValueError("Env values must not contain newlines.")
        lines.append(f"{key}={value}")
    content = "\n".join(lines) + "\n"
    # Env files can hold credentials (gui.env): create/keep them 0600.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, content.encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(path, 0o600)


def ensure_base_env() -> None:
    if not BASE_ENV.exists() and BASE_ENV_EXAMPLE.exists():
        shutil.copy(BASE_ENV_EXAMPLE, BASE_ENV)
        os.chmod(BASE_ENV, 0o600)


def load_settings() -> Settings:
    ensure_base_env()
    base = _read_env_file(BASE_ENV)
    gui = _read_env_file(SETTINGS_FILE)
    traefik = {}
    staging = True
    email = base.get("ACME_EMAIL", "admin@example.com")
    if TRAEFIK_YML.exists():
        with TRAEFIK_YML.open(encoding="utf-8") as fh:
            traefik = yaml.safe_load(fh) or {}
        acme = (
            traefik.get("certificatesResolvers", {})
            .get("le", {})
            .get("acme", {})
        )
        email = acme.get("email") or email
        ca = acme.get("caServer") or STAGING_CA
        staging = "staging" in str(ca)
    extra = [
        d.strip().lower()
        for d in (base.get("EXTRA_DOMAINS") or "").split(",")
        if d.strip()
    ]
    return Settings(
        domain=base.get("DOMAIN") or gui.get("DOMAIN") or "example.com",
        extra_domains=extra,
        acme_email=email,
        acme_staging=staging,
        admin_user=gui.get("ADMIN_USER") or "admin",
        admin_password_hash=gui.get("ADMIN_PASSWORD_HASH") or "",
        totp_secret=gui.get("TOTP_SECRET") or "",
    )


def save_gui_auth(user: str, password_hash: str) -> None:
    existing = _read_env_file(SETTINGS_FILE)
    existing["ADMIN_USER"] = user
    existing["ADMIN_PASSWORD_HASH"] = password_hash
    _write_env_file(
        SETTINGS_FILE,
        existing,
        "# Gate admin GUI credentials — do not commit.",
    )


def save_totp_secret(secret: str) -> None:
    """Enable TOTP (secret is base32). Pass empty string to disable."""
    existing = _read_env_file(SETTINGS_FILE)
    if secret:
        existing["TOTP_SECRET"] = secret
    else:
        existing.pop("TOTP_SECRET", None)
    _write_env_file(
        SETTINGS_FILE,
        existing,
        "# Gate admin GUI credentials — do not commit.",
    )


def validate_domain(domain: str) -> str:
    domain = domain.strip().lower().rstrip(".")
    if not DOMAIN_RE.match(domain):
        raise ValueError("Domain must be a valid DNS name like example.com")
    return domain


def default_site_placeholder_html() -> str:
    """Packaged default page (inline SVG logo). Prefer the real deploy file."""
    # Prefer the live repo path (works even when GATE_REPO_ROOT is a test tmp).
    candidates = (
        Path(__file__).resolve().parents[2] / "deploy" / "gate-site.html",
        SITE_PLACEHOLDER_DEFAULT,
    )
    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if text.strip():
            return text
    return (
        "<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\" />"
        "<title>{{HOST}}</title></head><body><h1>{{HOST}}</h1>"
        "<p>Placeholder page · managed by Gate</p></body></html>\n"
    )


def load_site_placeholder_html() -> str:
    if SITE_PLACEHOLDER_HTML.exists():
        try:
            text = SITE_PLACEHOLDER_HTML.read_text(encoding="utf-8")
        except OSError:
            text = ""
        if text.strip():
            return text
    return default_site_placeholder_html()


def save_site_placeholder_html(html: str) -> None:
    text = (html or "").replace("\x00", "")
    if len(text.encode("utf-8")) > SITE_PLACEHOLDER_MAX_BYTES:
        raise ValueError(
            f"Placeholder HTML is too large (max {SITE_PLACEHOLDER_MAX_BYTES // 1024} KiB)"
        )
    lowered = text.lstrip().lower()
    if not (lowered.startswith("<!doctype html") or lowered.startswith("<html")):
        raise ValueError(
            "Placeholder must be a full HTML document (start with <!DOCTYPE html> or <html>)"
        )
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    # Atomic write + 0644 so gate-site (DynamicUser) can read even when the
    # admin GUI runs with UMask=0077. Root-seeded files must be gate-owned.
    tmp = SITE_PLACEHOLDER_HTML.with_suffix(".html.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.chmod(tmp, 0o644)
        os.replace(tmp, SITE_PLACEHOLDER_HTML)
        try:
            os.chmod(SITE_PLACEHOLDER_HTML, 0o644)
        except OSError:
            pass
    except OSError as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise ValueError(
            f"Cannot write {SITE_PLACEHOLDER_HTML.name}: {exc}. "
            "Fix ownership: chown gate:gate /opt/gate/config/site-placeholder.html "
            "&& chmod 644 /opt/gate/config/site-placeholder.html"
        ) from exc


def reset_site_placeholder_html() -> None:
    """Restore the packaged default (writes config so gate-site picks it up)."""
    save_site_placeholder_html(default_site_placeholder_html())


def validate_email(email: str) -> str:
    email = email.strip()
    if not EMAIL_RE.match(email):
        raise ValueError("ACME email looks invalid")
    return email


def save_settings(settings: Settings, *, rewrite_hosts: bool = True) -> None:
    settings.domain = validate_domain(settings.domain)
    settings.extra_domains = [
        validate_domain(d) for d in settings.extra_domains if d.strip()
    ]
    settings.acme_email = validate_email(settings.acme_email)

    old = load_settings()
    _write_env_file(
        BASE_ENV,
        {
            "DOMAIN": settings.domain,
            "EXTRA_DOMAINS": ",".join(settings.extra_domains),
            "ACME_EMAIL": settings.acme_email,
        },
        "# Managed by Gate admin GUI / scripts.",
    )

    if not TRAEFIK_YML.exists():
        raise ValueError(f"Missing {TRAEFIK_YML}")

    _patch_traefik_acme(
        email=settings.acme_email,
        staging=settings.acme_staging,
    )

    # Preserve auth fields
    gui = _read_env_file(SETTINGS_FILE)
    if settings.admin_password_hash:
        gui["ADMIN_PASSWORD_HASH"] = settings.admin_password_hash
    gui["ADMIN_USER"] = settings.admin_user
    if gui:
        _write_env_file(
            SETTINGS_FILE,
            gui,
            "# Gate admin GUI credentials — do not commit.",
        )

    if rewrite_hosts and old.domain != settings.domain:
        _rewrite_all_hosts(old.domain, settings.domain)


def validate_name(name: str, *, allow_reserved: bool = False) -> str:
    name = name.strip().lower()
    if not NAME_RE.match(name):
        raise ValueError("Name must be a lowercase DNS label (e.g. gitea, my-app).")
    # "gate" is reserved for *new* routes, but apps/gate.yml is a real managed
    # service — editing it must keep name/subdomain "gate".
    if name in RESERVED_NAMES and not allow_reserved:
        if name in ("www", "site"):
            raise ValueError(
                f"'{name}' is a built-in system route — open Services; "
                "Gate creates it automatically (do not Add service with that name)."
            )
        raise ValueError(f"Name '{name}' is reserved.")
    return name


def validate_upstream(upstream: str) -> str:
    """Allow only scheme://host[:port][/path] with a strict character set.

    The upstream is written into Traefik YAML inside double quotes; the
    allowlist excludes quotes, backticks, whitespace, userinfo and anything
    else that could terminate the string or alter the rendered config.
    """
    upstream = upstream.strip()
    # urlsplit strips \r\n\t before parsing (WHATWG alignment), so control
    # characters must be rejected on the raw string or they would survive
    # into the rendered YAML.
    if any(ord(c) < 0x21 or c in '"`\\\x7f' for c in upstream):
        raise ValueError("Upstream contains whitespace or control characters.")
    try:
        parts = urlsplit(upstream)
    except ValueError as exc:
        raise ValueError("Upstream is not a valid URL.") from exc
    if parts.scheme not in ("http", "https"):
        raise ValueError("Upstream must start with http:// or https://")
    if parts.username or parts.password:
        raise ValueError("Upstream must not contain credentials.")
    if parts.query or parts.fragment:
        raise ValueError("Upstream must not contain a query string or fragment.")
    host = parts.hostname or ""
    if host.startswith("[") or ":" in host:
        if not UPSTREAM_IPV6_RE.match(host.strip("[]").lower()):
            raise ValueError("Upstream IPv6 address is invalid.")
    elif not UPSTREAM_HOST_RE.match(host.lower()):
        raise ValueError("Upstream host must be a DNS name or IP address.")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("Upstream port must be between 1 and 65535.") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("Upstream port must be between 1 and 65535.")
    if parts.path and not UPSTREAM_PATH_RE.match(parts.path):
        raise ValueError("Upstream path contains unsupported characters.")
    return upstream


def validate_middlewares(middlewares: list[str]) -> list[str]:
    for mw in middlewares:
        if not isinstance(mw, str) or not MIDDLEWARE_RE.match(mw):
            raise ValueError(f"Invalid middleware reference: {mw!r}")
    return list(middlewares)


def validate_route_path(route_path: str) -> str:
    """Normalize an optional public path prefix (empty = whole host)."""
    route_path = (route_path or "").strip()
    if not route_path or route_path == "/":
        return ""
    if ".." in route_path or "`" in route_path or '"' in route_path:
        raise ValueError("Path prefix contains unsupported characters.")
    if not route_path.startswith("/"):
        route_path = "/" + route_path
    # Drop trailing slash except we never keep bare "/"
    if len(route_path) > 1:
        route_path = route_path.rstrip("/")
    if not ROUTE_PATH_RE.match(route_path):
        raise ValueError(
            "Path prefix must look like /webhook or /api/v1 (letters, digits, ._-~%)."
        )
    return route_path


def validate_subdomain(
    subdomain: str, *, fallback: str, allow_reserved: bool = False
) -> str:
    label = (subdomain or "").strip().lower() or fallback
    return validate_name(label, allow_reserved=allow_reserved)


def list_unreadable_dynamic() -> list[str]:
    """Return relative paths of dynamic YAML that are not world-readable."""
    bad: list[str] = []
    roots = [DYNAMIC_DIR]
    if APPS_DIR.exists():
        roots.append(APPS_DIR)
    for root in roots:
        if not root.exists():
            continue
        for path in sorted(root.glob("*.yml")):
            try:
                mode = path.stat().st_mode & 0o777
            except OSError as exc:
                bad.append(f"{path.name} ({exc})")
                continue
            # Traefik must read every sibling; 0600 blocked reload historically.
            if mode & 0o004 == 0:
                try:
                    rel = str(path.relative_to(DYNAMIC_DIR))
                except ValueError:
                    rel = path.name
                bad.append(f"{rel} mode={oct(mode)}")
    return bad


def ensure_dynamic_readable() -> list[str]:
    """Fix unreadable Traefik dynamic YAML before publish (returns fixed paths)."""
    fixed: list[str] = []
    roots = [DYNAMIC_DIR]
    if APPS_DIR.exists():
        roots.append(APPS_DIR)
    for root in roots:
        if not root.exists():
            continue
        try:
            os.chmod(root, 0o755)
        except OSError:
            pass
        for path in root.glob("*.yml"):
            try:
                mode = path.stat().st_mode & 0o777
                # Traefik (even as root under some sandboxing) failed on 0600
                # gate:gate files — keep route YAML world-readable.
                if mode != 0o644:
                    os.chmod(path, 0o644)
                    fixed.append(str(path))
            except OSError:
                continue
    return fixed


def bump_traefik_revision(reason: str = "") -> None:
    """Nudge Traefik's top-level file watcher after nested apps/ publishes.

    Traefik can keep a stale in-memory config when only a nested apps/*.yml
    changed (especially after a prior permission error). Writing a tiny valid
    middleware stub at the watched root forces a successful reload.

    Important: ``http: {}`` is rejected by Traefik
    (\"http cannot be a standalone element\") and disables the whole file
    provider — never emit an empty http block.
    """
    DYNAMIC_DIR.mkdir(parents=True, exist_ok=True)
    from datetime import datetime, timezone

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Unique unused middleware — safe no-op, valid dynamic HTTPConfiguration.
    safe_reason = "".join(c if c.isalnum() or c in "-._" else "-" for c in (reason or "publish"))[:48]
    body = (
        "# Auto-updated by Gate admin — do not edit.\n"
        "# Forces Traefik file-provider reload after nested config publishes.\n"
        f"# revised: {stamp}\n"
        f"# reason: {safe_reason}\n"
        "http:\n"
        "  middlewares:\n"
        "    gate-rev:\n"
        "      headers:\n"
        "        customRequestHeaders:\n"
        f"          X-Gate-Rev: \"{stamp}\"\n"
    )
    tmp = REVISION_YML.with_suffix(".yml.tmp")
    tmp.write_text(body, encoding="utf-8")
    os.chmod(tmp, 0o644)
    tmp.replace(REVISION_YML)
    os.chmod(REVISION_YML, 0o644)


def _write_route_yaml(path: Path, content: str, *, backup: bool = True) -> None:
    """Atomically write a Traefik route file as 0644 and nudge the watcher.

    gate-admin runs with UMask=0077 (secrets stay 0600), but Traefik must be
    able to read every dynamic/*.yml — a single 0600 file in apps/ makes the
    whole subdirectory provider fail with \"permission denied\", leaving the
    previous (stale) config active until a top-level file is touched.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    ensure_dynamic_readable()
    if backup and path.exists():
        statusstore.backup_file(path)

    # Validate YAML before publishing into the watched tree.
    try:
        yaml.safe_load(content)
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML for {path.name}: {exc}") from exc

    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.chmod(tmp, 0o644)
    tmp.replace(path)
    os.chmod(path, 0o644)
    bump_traefik_revision(reason=path.name)


def _parse_service_doc(path: Path, source: str) -> Service | None:
    if path.name.startswith("_") or path.suffix not in {".yml", ".yaml"}:
        return None
    with path.open(encoding="utf-8") as fh:
        doc = yaml.safe_load(fh) or {}
    http = doc.get("http") or {}
    routers = http.get("routers") or {}
    services = http.get("services") or {}
    middlewares_doc = http.get("middlewares") or {}
    if not routers:
        return None

    # Prefer router key matching filename stem
    stem = path.stem
    router_name = stem if stem in routers else next(iter(routers))
    router = routers[router_name] or {}
    rule = router.get("rule") or ""
    hosts = HOST_RE.findall(rule)
    # Prefer apex over www when the rule is Host(apex) || Host(www.apex).
    host = ""
    if hosts:
        host = next((h for h in hosts if not str(h).startswith("www.")), hosts[0])
    path_match = PATH_PREFIX_RE.search(rule)
    route_path = path_match.group(1) if path_match else ""

    service_name = router.get("service") or router_name
    svc = services.get(service_name) or {}
    servers = ((svc.get("loadBalancer") or {}).get("servers")) or []
    upstream = servers[0].get("url", "") if servers else ""
    middlewares = list(router.get("middlewares") or [])
    tls = bool(router.get("tls"))

    redirect_to = _extract_redirect_target(middlewares_doc, middlewares)
    kind = KIND_PROXY
    if redirect_to:
        kind = KIND_REDIRECT
        upstream = redirect_to
    elif stem == "site" and is_site_placeholder_upstream(upstream):
        kind = KIND_PLACEHOLDER

    name = stem if source == "app" else router_name
    # Top-level system files use the filename stem as the stable id.
    if path in (SITE_YML, WWW_YML, PVE_YML) or path.parent == DYNAMIC_DIR:
        name = stem

    strip_prefix, middlewares = _detect_strip_prefix(
        name, route_path, middlewares, middlewares_doc
    )
    label, _ = split_public_host(host)
    return Service(
        name=name,
        host=host,
        upstream=upstream,
        middlewares=middlewares,
        source=source,
        path=path,
        tls=tls,
        route_path=route_path,
        strip_prefix=strip_prefix,
        subdomain=label,
        kind=kind,
    )


def _strip_middleware_name(route_name: str) -> str:
    return f"{route_name}-strip"


def _detect_strip_prefix(
    route_name: str,
    route_path: str,
    middlewares: list[str],
    middlewares_doc: dict,
) -> tuple[bool, list[str]]:
    """Return (strip_enabled, middlewares without auto strip refs)."""
    strip_names: set[str] = set()
    enabled = False
    auto = _strip_middleware_name(route_name)
    for mw_name in middlewares:
        # Traefik may list "name@file"; compare the bare id.
        bare = mw_name.split("@", 1)[0]
        mw_def = middlewares_doc.get(bare) or middlewares_doc.get(mw_name) or {}
        sp = mw_def.get("stripPrefix")
        if not sp and bare != auto:
            continue
        if sp:
            prefixes = [str(p).rstrip("/") for p in (sp.get("prefixes") or [])]
            want = (route_path or "").rstrip("/")
            if not want or want in prefixes or any(p == want for p in prefixes):
                enabled = True
                strip_names.add(mw_name)
        elif bare == auto:
            # Named like our auto middleware but definition missing — still drop.
            strip_names.add(mw_name)
            enabled = True
    cleaned = [m for m in middlewares if m not in strip_names]
    return enabled, cleaned


def _render_redirect_yaml(
    name: str,
    host: str,
    target: str,
    *,
    route_path: str = "",
) -> str:
    """Traefik router that 301-redirects to target (path-preserving to origin)."""
    if not NAME_RE.match(name):
        raise ValueError("Name must be a lowercase DNS label (e.g. www, old-app).")
    route_path = validate_route_path(route_path)
    origin = redirect_target_origin(target)
    host_re = host.replace(".", r"\.")
    mw = f"{name}-redirect"
    if route_path:
        path_re = route_path.rstrip("/").replace(".", r"\.")
        rule = f"Host(`{host}`) && PathPrefix(`{route_path}`)"
        priority_yaml = f"      priority: {PATH_ROUTE_PRIORITY}\n"
        regex = f"^https://{host_re}{path_re}/?(.*)"
        replacement = f"{origin}{route_path.rstrip('/')}/${{1}}"
        public = f"https://{host}{route_path}"
    else:
        rule = f"Host(`{host}`)"
        priority_yaml = ""
        regex = f"^https://{host_re}/(.*)"
        replacement = f"{origin}/${{1}}"
        public = f"https://{host}"
    return (
        f"# Managed by Gate admin GUI — REDIRECT\n"
        f"# {public}  →  {origin}/\n"
        f"# Certificate: automatic via Traefik ACME (certResolver: le)\n"
        f"\n"
        f"http:\n"
        f"  middlewares:\n"
        f"    {mw}:\n"
        f"      redirectRegex:\n"
        f"        permanent: true\n"
        f"        regex: '{regex}'\n"
        f"        replacement: '{replacement}'\n"
        f"  routers:\n"
        f"    {name}:\n"
        f'      rule: "{rule}"\n'
        f"{priority_yaml}"
        f"      entryPoints:\n"
        f"        - websecure\n"
        f"      tls:\n"
        f"        certResolver: le\n"
        f"      middlewares:\n"
        f"        - {mw}\n"
        f"      service: noop@internal\n"
    )


def _site_yaml_body(domain: str, upstream: str) -> str:
    """Top-level apex homepage only (www is a separate system redirect route)."""
    return (
        f"# Managed by Gate — https://{domain}/ (apex homepage)\n"
        f"# Upstream {upstream} is the built-in HTML placeholder when it points at :8100.\n"
        f"# www is handled by www.yml (redirect).\n"
        "\n"
        "http:\n"
        "  routers:\n"
        "    site:\n"
        f'      rule: "Host(`{domain}`)"\n'
        "      entryPoints:\n"
        "        - websecure\n"
        "      tls:\n"
        "        certResolver: le\n"
        "      service: site\n"
        "      middlewares:\n"
        "        - secured\n"
        "\n"
        "  services:\n"
        "    site:\n"
        "      loadBalancer:\n"
        "        passHostHeader: true\n"
        "        servers:\n"
        f'          - url: "{upstream}"\n'
    )


def _www_yaml_body(domain: str, target: str) -> str:
    """www.<domain> → permanent redirect to target (usually https://<domain>/)."""
    return _render_redirect_yaml("www", f"www.{domain}", target)


def ensure_site_service() -> Service | None:
    """Create or repair apex site.yml for the configured domain (homepage only)."""
    settings = load_settings()
    domain = (settings.domain or "").strip().lower()
    if not domain or not DOMAIN_RE.match(domain):
        return None

    DYNAMIC_DIR.mkdir(parents=True, exist_ok=True)
    legacy = APPS_DIR / "site.yml"
    if SITE_YML.exists() and legacy.exists():
        try:
            legacy.unlink()
        except OSError:
            pass

    if SITE_YML.exists():
        svc = _parse_service_doc(SITE_YML, "system")
        if svc is None:
            _write_route_yaml(
                SITE_YML, _site_yaml_body(domain, SITE_PLACEHOLDER_UPSTREAM)
            )
            return _parse_service_doc(SITE_YML, "system")
        # Drop legacy embedded www router — www.yml owns that now.
        raw = SITE_YML.read_text(encoding="utf-8")
        needs_rewrite = svc.host != domain or "site-www:" in raw or "site-www-to-apex" in raw
        if not needs_rewrite and svc.kind != KIND_REDIRECT:
            return svc
        if svc.kind == KIND_REDIRECT:
            _write_route_yaml(
                SITE_YML, _render_redirect_yaml("site", domain, svc.upstream)
            )
        else:
            upstream = resolve_site_upstream(svc.upstream)
            _write_route_yaml(SITE_YML, _site_yaml_body(domain, upstream))
        return _parse_service_doc(SITE_YML, "system")

    _write_route_yaml(SITE_YML, _site_yaml_body(domain, SITE_PLACEHOLDER_UPSTREAM))
    return _parse_service_doc(SITE_YML, "system")


def ensure_www_service() -> Service | None:
    """Create or repair www.yml — permanent redirect to https://<domain>/."""
    settings = load_settings()
    domain = (settings.domain or "").strip().lower()
    if not domain or not DOMAIN_RE.match(domain):
        return None

    DYNAMIC_DIR.mkdir(parents=True, exist_ok=True)
    legacy = APPS_DIR / "www.yml"
    if legacy.exists():
        try:
            legacy.unlink()
        except OSError:
            pass

    default_target = f"https://{domain}/"
    expected_host = f"www.{domain}"
    if WWW_YML.exists():
        svc = _parse_service_doc(WWW_YML, "system")
        if svc and svc.host == expected_host and svc.is_redirect:
            return svc
        # Preserve custom target only when it already points at this apex domain.
        target = default_target
        if svc and svc.upstream and domain in svc.upstream:
            try:
                target = validate_upstream(svc.upstream)
            except ValueError:
                target = default_target
        _write_route_yaml(WWW_YML, _www_yaml_body(domain, target))
        return _parse_service_doc(WWW_YML, "system")

    _write_route_yaml(WWW_YML, _www_yaml_body(domain, default_target))
    return _parse_service_doc(WWW_YML, "system")


def ensure_apex_routes() -> None:
    """Ensure both apex homepage and www→apex redirect exist."""
    ensure_site_service()
    ensure_www_service()


def list_services() -> list[Service]:
    items: list[Service] = []
    seen: set[str] = set()
    if APPS_DIR.exists():
        for path in sorted(APPS_DIR.glob("*.yml")):
            # gate.yml is the admin UI route — fixed system entry like pve.
            # Skip legacy apps/site.yml / www.yml if top-level exists.
            if path.stem == "site" and SITE_YML.exists():
                continue
            if path.stem == "www" and WWW_YML.exists():
                continue
            source = "system" if path.stem in SYSTEM_ROUTE_NAMES else "app"
            svc = _parse_service_doc(path, source)
            if svc and svc.name not in seen:
                items.append(svc)
                seen.add(svc.name)
    for path, source in (
        (PVE_YML, "system"),
        (SITE_YML, "system"),
        (WWW_YML, "system"),
    ):
        if not path.exists():
            continue
        svc = _parse_service_doc(path, source)
        if svc and svc.name not in seen:
            items.append(svc)
            seen.add(svc.name)
    # system services first, then apps alpha
    items.sort(key=lambda s: (0 if s.source == "system" else 1, s.name))
    return items


def get_service(name: str) -> Service | None:
    for svc in list_services():
        if svc.name == name:
            return svc
    return None


def _render_app_yaml(
    name: str,
    domain: str,
    upstream: str,
    middlewares: list[str] | None = None,
    *,
    subdomain: str | None = None,
    route_path: str = "",
    strip_prefix: bool = False,
    allow_reserved: bool = False,
) -> str:
    mws = validate_middlewares(middlewares or ["secured"])
    # Gate admin UI must keep edge middlewares even if a stale parse dropped them.
    if name == "gate":
        required = ["secured", "gate-errors", "auth-ratelimit", "gate-buffering"]
        for mw in required:
            if mw not in mws:
                mws.append(mw)
        allow_reserved = True
    # Name itself is the router id; only validate DNS shape when reserved.
    if name in RESERVED_NAMES and not allow_reserved:
        raise ValueError(f"Name '{name}' is reserved.")
    if not NAME_RE.match(name):
        raise ValueError("Name must be a lowercase DNS label (e.g. gitea, my-app).")
    label = validate_subdomain(
        subdomain or name, fallback=name, allow_reserved=allow_reserved
    )
    route_path = validate_route_path(route_path)
    strip_mw = _strip_middleware_name(name)
    # Drop stale auto-strip refs; re-add below only when enabled.
    mws = [m for m in mws if m.split("@", 1)[0] != strip_mw]
    use_strip = bool(strip_prefix and route_path)
    if strip_prefix and not route_path:
        raise ValueError("Strip prefix requires a path prefix (e.g. /admin).")
    if use_strip and strip_mw not in mws:
        mws.append(strip_mw)
    mw_yaml = "\n".join(f"        - {m}" for m in mws)
    host = f"{label}.{domain}"
    if route_path:
        rule = f"Host(`{host}`) && PathPrefix(`{route_path}`)"
        priority_yaml = f"      priority: {PATH_ROUTE_PRIORITY}\n"
        public = f"https://{host}{route_path}"
    else:
        rule = f"Host(`{host}`)"
        priority_yaml = ""
        public = f"https://{host}"
    strip_block = ""
    if use_strip:
        strip_block = (
            f"  middlewares:\n"
            f"    {strip_mw}:\n"
            f"      stripPrefix:\n"
            f"        prefixes:\n"
            f"          - {route_path}\n"
            f"\n"
        )
    note = f"# {public}  →  {upstream}"
    if use_strip:
        note += f" (strip {route_path})"
    return (
        f"# Managed by Gate admin GUI\n"
        f"{note}\n"
        f"# Certificate: automatic via Traefik ACME (certResolver: le)\n"
        f"\n"
        f"http:\n"
        f"{strip_block}"
        f"  routers:\n"
        f"    {name}:\n"
        f"      rule: \"{rule}\"\n"
        f"{priority_yaml}"
        f"      entryPoints:\n"
        f"        - websecure\n"
        f"      tls:\n"
        f"        certResolver: le\n"
        f"      service: {name}\n"
        f"      middlewares:\n"
        f"{mw_yaml}\n"
        f"\n"
        f"  services:\n"
        f"    {name}:\n"
        f"      loadBalancer:\n"
        f"        passHostHeader: true\n"
        f"        servers:\n"
        f"          - url: \"{upstream}\"\n"
    )


def _resolve_domain(settings: Settings, domain: str | None, current: str = "") -> str:
    """Pick and validate the domain for a service host.

    ``current`` (a service's existing domain) stays valid even if it was
    removed from the configured list, so edits never break existing routes.
    """
    chosen = validate_domain(domain) if domain else (current or settings.domain)
    allowed = settings.allowed_domains
    if chosen not in allowed and chosen != current:
        raise ValueError(
            f"Domain '{chosen}' is not configured. Allowed: {', '.join(allowed)}"
        )
    return chosen


def create_service(
    name: str,
    upstream: str,
    domain: str | None = None,
    *,
    subdomain: str | None = None,
    route_path: str = "",
    strip_prefix: bool = False,
    kind: str = KIND_PROXY,
) -> Service:
    name = validate_name(name)
    kind = normalize_route_kind(kind)
    if kind == KIND_PLACEHOLDER:
        raise ValueError("Placeholder mode is only available for the site route.")
    route_path = validate_route_path(route_path)
    label = validate_subdomain(subdomain or name, fallback=name)
    settings = load_settings()
    chosen_domain = _resolve_domain(settings, domain)
    APPS_DIR.mkdir(parents=True, exist_ok=True)
    path = APPS_DIR / f"{name}.yml"
    if path.exists():
        raise ValueError(f"Service '{name}' already exists.")
    host = f"{label}.{chosen_domain}"
    if kind == KIND_REDIRECT:
        target = validate_upstream(upstream)
        content = _render_redirect_yaml(
            name, host, target, route_path=route_path
        )
    else:
        upstream = validate_upstream(upstream)
        content = _render_app_yaml(
            name,
            chosen_domain,
            upstream,
            subdomain=label,
            route_path=route_path,
            strip_prefix=bool(strip_prefix),
        )
    _write_route_yaml(path, content)
    svc = get_service(name)
    assert svc is not None
    statusstore.record_saved(svc.name, upstream=svc.upstream, host=svc.host)
    return svc


def update_service(
    name: str,
    *,
    upstream: str | None = None,
    new_name: str | None = None,
    domain: str | None = None,
    subdomain: str | None = None,
    route_path: str | None = None,
    strip_prefix: bool | None = None,
    kind: str | None = None,
) -> Service:
    svc = get_service(name)
    if svc is None:
        raise ValueError(f"Service '{name}' not found.")
    if svc.source == "system":
        return update_system_service(name, upstream=upstream, kind=kind)

    next_kind = normalize_route_kind(kind if kind is not None else svc.kind)
    if next_kind == KIND_PLACEHOLDER:
        raise ValueError("Placeholder mode is only available for the site route.")
    settings = load_settings()
    chosen_domain = _resolve_domain(settings, domain, current=svc.domain)
    # Keep existing reserved ids (e.g. gate); never rename *to* a reserved name.
    if new_name and new_name != name:
        target_name = validate_name(new_name, allow_reserved=False)
    else:
        target_name = name
    new_path = APPS_DIR / f"{target_name}.yml"
    proposed_sub = (
        subdomain if subdomain is not None else (svc.subdomain or target_name)
    )
    proposed_norm = (proposed_sub or "").strip().lower()
    keep_reserved_label = target_name in RESERVED_NAMES or (
        proposed_norm in RESERVED_NAMES
        and proposed_norm in {(svc.subdomain or "").lower(), name}
    )
    label = validate_subdomain(
        proposed_sub,
        fallback=target_name,
        allow_reserved=keep_reserved_label or target_name in RESERVED_NAMES,
    )
    path_prefix = (
        validate_route_path(route_path)
        if route_path is not None
        else svc.route_path
    )
    do_strip = (
        bool(strip_prefix) if strip_prefix is not None else bool(svc.strip_prefix)
    )
    host = f"{label}.{chosen_domain}"
    raw_up = upstream if upstream is not None else svc.upstream

    if target_name != name and new_path.exists():
        raise ValueError(f"Service '{target_name}' already exists.")

    if next_kind == KIND_REDIRECT:
        content = _render_redirect_yaml(
            target_name, host, validate_upstream(raw_up), route_path=path_prefix
        )
    else:
        # Drop old and new auto-strip names from preserved middleware list.
        preserved = list(svc.middlewares if not svc.is_redirect else ["secured"])
        for drop in (_strip_middleware_name(name), _strip_middleware_name(target_name)):
            preserved = [m for m in preserved if m.split("@", 1)[0] != drop]
        content = _render_app_yaml(
            target_name,
            chosen_domain,
            validate_upstream(raw_up),
            preserved,
            subdomain=label,
            route_path=path_prefix,
            strip_prefix=do_strip,
            allow_reserved=target_name in RESERVED_NAMES,
        )
    _write_route_yaml(new_path, content)
    if target_name != name and svc.path and svc.path.exists():
        svc.path.unlink()
    out = get_service(target_name)
    assert out is not None
    statusstore.record_saved(out.name, upstream=out.upstream, host=out.host)
    return out


def update_system_service(
    name: str, *, upstream: str | None = None, kind: str | None = None
) -> Service:
    """Update upstream/mode only — name and public host stay fixed."""
    svc = get_service(name)
    if svc is None or svc.path is None:
        raise ValueError(f"System service '{name}' not found.")

    if name == "www":
        # www is always a redirect; upstream field is the target URL.
        target = validate_upstream(
            upstream if upstream is not None else svc.upstream or f"https://{svc.domain}/"
        )
        _write_route_yaml(svc.path, _www_yaml_body(svc.domain, target))
        out = get_service(name)
        assert out is not None
        statusstore.record_saved(out.name, upstream=out.upstream, host=out.host)
        return out

    if name == "site":
        raw = "" if upstream is None else upstream.strip()
        if kind is not None:
            next_kind = normalize_route_kind(kind, default=KIND_PLACEHOLDER)
        elif upstream is not None and not raw:
            # Explicit empty upstream restores the built-in placeholder.
            next_kind = KIND_PLACEHOLDER
        elif svc.uses_placeholder and upstream is None:
            next_kind = KIND_PLACEHOLDER
        elif svc.kind == KIND_REDIRECT:
            next_kind = KIND_REDIRECT
        else:
            next_kind = KIND_PROXY
        if next_kind == KIND_PLACEHOLDER:
            up = SITE_PLACEHOLDER_UPSTREAM
            _write_route_yaml(
                svc.path, _site_yaml_body(svc.domain or load_settings().domain, up)
            )
        elif next_kind == KIND_REDIRECT:
            target = validate_upstream(raw or svc.upstream)
            _write_route_yaml(
                svc.path, _render_redirect_yaml("site", svc.host, target)
            )
        else:
            up = validate_upstream(raw or svc.upstream)
            _write_route_yaml(svc.path, _site_yaml_body(svc.domain, up))
        out = get_service(name)
        assert out is not None
        statusstore.record_saved(out.name, upstream=out.upstream, host=out.host)
        return out

    upstream = validate_upstream(upstream if upstream is not None else svc.upstream)
    with svc.path.open(encoding="utf-8") as fh:
        doc = yaml.safe_load(fh) or {}
    http = doc.setdefault("http", {})
    services = http.setdefault("services", {})
    routers = http.setdefault("routers", {})
    # update first / matching service servers
    key = name if name in services else next(iter(services), None)
    if key is None:
        raise ValueError("No upstream service block found.")
    lb = services[key].setdefault("loadBalancer", {})
    servers = lb.setdefault("servers", [{"url": upstream}])
    if servers:
        servers[0]["url"] = upstream
    else:
        servers.append({"url": upstream})
    # Keep Gate edge middlewares even if a prior edit dropped them.
    if name == "gate":
        router = routers.setdefault("gate", {})
        mws = list(router.get("middlewares") or [])
        for mw in ("secured", "gate-errors", "auth-ratelimit", "gate-buffering"):
            if mw not in mws:
                mws.append(mw)
        router["middlewares"] = mws
        router.setdefault("service", "gate")
    _write_route_yaml(
        svc.path,
        yaml.safe_dump(doc, sort_keys=False, default_flow_style=False),
    )
    out = get_service(name)
    assert out is not None
    statusstore.record_saved(out.name, upstream=out.upstream, host=out.host)
    return out


def delete_service(name: str) -> None:
    svc = get_service(name)
    if svc is None:
        raise ValueError(f"Service '{name}' not found.")
    if svc.source == "system" or name in SYSTEM_ROUTE_NAMES:
        raise ValueError(
            "System services (pve, gate, site, www) cannot be deleted from the GUI."
        )
    if svc.path and svc.path.exists():
        statusstore.backup_file(svc.path)
        svc.path.unlink()
        bump_traefik_revision(reason=f"delete:{name}")


def _rewrite_hosts_in_rule(rule: str, old_domain: str, new_domain: str) -> str:
    """Rewrite every Host(`…`) in a Traefik rule (supports Host() || Host())."""

    def _one(match: re.Match[str]) -> str:
        host = match.group(1)
        if host == old_domain:
            return f"Host(`{new_domain}`)"
        if host.endswith("." + old_domain):
            return f"Host(`{host[: -len(old_domain)] + new_domain}`)"
        return match.group(0)

    return HOST_RE.sub(_one, rule)


def _rewrite_host_in_file(path: Path, old_domain: str, new_domain: str) -> None:
    """Rewrite subdomain and apex Host rules, including Host() || Host() pairs."""
    text = path.read_text(encoding="utf-8")
    # www.old / app.old → www.new / app.new
    updated = text.replace(f".{old_domain}", f".{new_domain}")
    # Apex Host(`old`) → Host(`new`) (site placeholder uses bare domain)
    updated = re.sub(
        rf"Host\(`{re.escape(old_domain)}`\)",
        f"Host(`{new_domain}`)",
        updated,
    )
    if updated != text:
        _write_route_yaml(path, updated)
        return
    # Structured fallback
    with path.open(encoding="utf-8") as fh:
        doc = yaml.safe_load(fh) or {}
    routers = (doc.get("http") or {}).get("routers") or {}
    changed = False
    for router in routers.values():
        rule = router.get("rule") or ""
        new_rule = _rewrite_hosts_in_rule(rule, old_domain, new_domain)
        if new_rule != rule:
            router["rule"] = new_rule
            changed = True
    if changed:
        _write_route_yaml(
            path,
            yaml.safe_dump(doc, sort_keys=False, default_flow_style=False),
        )


def _rewrite_all_hosts(old_domain: str, new_domain: str) -> None:
    if not old_domain or old_domain == new_domain:
        return
    paths: list[Path] = []
    if APPS_DIR.exists():
        paths.extend(p for p in APPS_DIR.glob("*.yml") if not p.name.startswith("_"))
    if PVE_YML.exists():
        paths.append(PVE_YML)
    for path in paths:
        _rewrite_host_in_file(path, old_domain, new_domain)
    # Rebuild apex + www for the new domain (preserve custom upstream / redirect target).
    if SITE_YML.exists():
        svc = _parse_service_doc(SITE_YML, "system")
        if svc and svc.kind == KIND_REDIRECT:
            _write_route_yaml(
                SITE_YML, _render_redirect_yaml("site", new_domain, svc.upstream)
            )
        else:
            upstream = resolve_site_upstream(
                svc.upstream if svc else SITE_PLACEHOLDER_UPSTREAM
            )
            _write_route_yaml(SITE_YML, _site_yaml_body(new_domain, upstream))
    if WWW_YML.exists():
        svc = _parse_service_doc(WWW_YML, "system")
        target = (
            svc.upstream
            if svc and svc.upstream
            else f"https://{new_domain}/"
        )
        # If www still pointed at the old apex, follow the rename.
        if svc and old_domain and old_domain in (svc.upstream or ""):
            target = (svc.upstream or "").replace(old_domain, new_domain, 1)
        try:
            target = validate_upstream(target)
        except ValueError:
            target = f"https://{new_domain}/"
        _write_route_yaml(WWW_YML, _www_yaml_body(new_domain, target))


def _patch_traefik_acme(*, email: str, staging: bool) -> None:
    """Update ACME email/CA in traefik.yml while preserving comments."""
    text = TRAEFIK_YML.read_text(encoding="utf-8")
    ca = STAGING_CA if staging else PROD_CA

    if re.search(r"(?m)^\s*email:\s*", text):
        text = re.sub(r"(?m)^(\s*email:\s*).*$", rf"\1{email}", text, count=1)
    else:
        text = re.sub(
            r"(?m)^(\s*acme:\s*)$",
            rf"\1\n      email: {email}",
            text,
            count=1,
        )

    if re.search(r"(?m)^\s*caServer:\s*", text):
        # Prefer updating an active (uncommented) caServer line.
        text = re.sub(r"(?m)^(\s*caServer:\s*).*$", rf"\1{ca}", text, count=1)
    else:
        # Uncomment / inject near email.
        text = re.sub(
            r"(?m)^(\s*email:\s*.*)$",
            rf"\1\n      caServer: {ca}",
            text,
            count=1,
        )

    TRAEFIK_YML.write_text(text, encoding="utf-8")
