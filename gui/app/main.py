from __future__ import annotations

import asyncio
import logging
import os
import secrets
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import dns
from .auth import (
    SESSION_PENDING_2FA,
    SESSION_PENDING_TOTP_SECRET,
    SESSION_USER_KEY,
    authenticate,
    bootstrap_admin,
    is_bootstrap_required,
    login_throttle,
    totp_enabled,
    verify_totp,
)
from .store import (
    KIND_PLACEHOLDER,
    KIND_PROXY,
    KIND_REDIRECT,
    create_service,
    delete_service,
    ensure_apex_routes,
    ensure_site_service,
    ensure_www_service,
    get_service,
    list_services,
    load_settings,
    load_site_placeholder_html,
    reset_site_placeholder_html,
    save_settings,
    save_site_placeholder_html,
    save_totp_secret,
    update_service,
)
from . import totp as totp_mod
from . import publish as publish_mod
from . import runtime as runtime_mod
from . import statusstore
from .diagnose import build_diagnose_report

logger = logging.getLogger("gate")

APP_DIR = Path(__file__).resolve().parent
TEMPLATES = Jinja2Templates(directory=str(APP_DIR / "templates"))

SESSION_MAX_AGE = int(os.environ.get("GATE_SESSION_MAX_AGE", str(8 * 3600)))

_session_secret = os.environ.get("GATE_SESSION_SECRET", "")
if not _session_secret:
    # Ephemeral secret: sessions are invalidated on restart and cannot be
    # shared across processes. Fine for a single local process; set
    # GATE_SESSION_SECRET in production (see deploy/gate-admin.service).
    _session_secret = secrets.token_hex(32)
    logger.warning(
        "GATE_SESSION_SECRET is not set; using an ephemeral session secret. "
        "Sessions will not survive a restart."
    )

app = FastAPI(title="Proxmox Gate", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=_session_secret,
    session_cookie="gate_session",
    same_site="lax",
    https_only=os.environ.get("GATE_HTTPS_ONLY", "0") == "1",
    max_age=SESSION_MAX_AGE,
)
app.mount("/static", StaticFiles(directory=str(APP_DIR / "static")), name="static")

CSP = (
    "default-src 'self'; "
    "style-src 'self' https://fonts.googleapis.com; "
    "font-src https://fonts.gstatic.com; "
    "script-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'"
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response: Response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Content-Security-Policy", CSP)
    response.headers.setdefault("Cache-Control", "no-store")
    return response


def _flash(request: Request, message: str, kind: str = "ok") -> None:
    request.session["flash"] = {"message": message, "kind": kind}


def _pop_flash(request: Request) -> dict | None:
    return request.session.pop("flash", None)


def current_user(request: Request) -> str | None:
    return request.session.get(SESSION_USER_KEY)


def _csrf_token(request: Request) -> str:
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


def _check_csrf(request: Request, token: str) -> bool:
    expected = request.session.get("csrf") or ""
    return bool(expected) and bool(token) and secrets.compare_digest(expected, token)


def _csrf_reject(request: Request, dest: str = "/") -> RedirectResponse:
    logger.warning("CSRF token mismatch on %s", request.url.path)
    _flash(request, "The form expired or was invalid. Please try again.", "error")
    return RedirectResponse(dest, status_code=303)


def _safe_next(next_path: str) -> str:
    # Same-origin relative paths only; "//host" and "/\host" would be treated
    # as protocol-relative URLs by browsers.
    if (
        next_path.startswith("/")
        and not next_path.startswith("//")
        and "\\" not in next_path
        and not next_path.startswith("/\t")
    ):
        return next_path
    return "/services"


def _client_ip(request: Request) -> str:
    # Direct peer address only. The Gate GUI sits behind Traefik on
    # localhost; we intentionally do not trust X-Forwarded-For here because
    # throttling by a spoofable header would be useless.
    return request.client.host if request.client else "unknown"


def _ctx(request: Request, **extra):
    return {
        "request": request,
        "user": current_user(request),
        "settings": load_settings(),
        "dns_config": dns.load_dns_config(),
        "flash": _pop_flash(request),
        "bootstrap": is_bootstrap_required(),
        "csrf_token": _csrf_token(request),
        **extra,
    }


_DNS_MESSAGES = {
    "created": "DNS: CNAME created in Cloudflare.",
    "updated": "DNS: CNAME updated in Cloudflare.",
    "exists": "DNS: CNAME already in place.",
    "conflict": "DNS: a record for this host already exists in Cloudflare and is NOT managed by Gate — left untouched.",
    "no-zone": "DNS: no Cloudflare zone matches this domain (check the API token's zone scope).",
    "deleted": "DNS: CNAME removed from Cloudflare.",
    "not-managed": "DNS: record kept — it is not managed by Gate.",
}


def _dns_ensure(host: str) -> str:
    """Best-effort DNS convergence; never blocks the route change."""
    try:
        status = dns.ensure_cname(host)
    except dns.DnsError as exc:
        logger.warning("DNS ensure failed for %s: %s", host, exc)
        return f" DNS error: {exc}"
    message = _DNS_MESSAGES.get(status, "")
    return f" {message}" if message else ""


def _dns_delete(host: str) -> str:
    try:
        status = dns.delete_cname(host)
    except dns.DnsError as exc:
        logger.warning("DNS delete failed for %s: %s", host, exc)
        return f" DNS error: {exc}"
    message = _DNS_MESSAGES.get(status, "")
    return f" {message}" if message else ""


def _require_login(request: Request) -> RedirectResponse | None:
    if is_bootstrap_required():
        return RedirectResponse("/setup", status_code=303)
    if request.session.get(SESSION_PENDING_2FA) and not current_user(request):
        return RedirectResponse("/login/totp", status_code=303)
    if not current_user(request):
        return RedirectResponse(f"/login?next={request.url.path}", status_code=303)
    return None


@app.get("/healthz")
async def healthz():
    return JSONResponse({"status": "ok"})


@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    if is_bootstrap_required():
        return RedirectResponse("/setup", status_code=303)
    if request.session.get(SESSION_PENDING_2FA) and not current_user(request):
        return RedirectResponse("/login/totp", status_code=303)
    if not current_user(request):
        return RedirectResponse("/login", status_code=303)
    return RedirectResponse("/services", status_code=303)


@app.get("/setup", response_class=HTMLResponse)
async def setup_get(request: Request):
    if not is_bootstrap_required():
        return RedirectResponse("/login", status_code=303)
    return TEMPLATES.TemplateResponse(request, "setup.html", _ctx(request, title="Initial setup"))


@app.post("/setup")
async def setup_post(
    request: Request,
    username: Annotated[str, Form()] = "admin",
    password: Annotated[str, Form()] = "",
    password2: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
):
    if not is_bootstrap_required():
        return RedirectResponse("/login", status_code=303)
    if not _check_csrf(request, csrf_token):
        return _csrf_reject(request, "/setup")
    if password != password2:
        _flash(request, "Passwords do not match.", "error")
        return RedirectResponse("/setup", status_code=303)
    try:
        username = bootstrap_admin(username, password)
    except ValueError as exc:
        _flash(request, str(exc), "error")
        return RedirectResponse("/setup", status_code=303)
    # Fresh session for the fresh account.
    request.session.clear()
    request.session[SESSION_USER_KEY] = username
    _csrf_token(request)
    logger.info("Admin account created (user=%s)", username)
    _flash(request, "Admin account created.")
    return RedirectResponse("/services", status_code=303)


@app.get("/login", response_class=HTMLResponse)
async def login_get(request: Request):
    if is_bootstrap_required():
        return RedirectResponse("/setup", status_code=303)
    if current_user(request):
        return RedirectResponse("/services", status_code=303)
    return TEMPLATES.TemplateResponse(
        request,
        "login.html",
        _ctx(request, title="Sign in", next=_safe_next(request.query_params.get("next", "/services"))),
    )


@app.post("/login")
async def login_post(
    request: Request,
    username: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    next: Annotated[str, Form()] = "/services",
    csrf_token: Annotated[str, Form()] = "",
):
    if not _check_csrf(request, csrf_token):
        return _csrf_reject(request, "/login")

    ip = _client_ip(request)
    throttle_keys = (f"user:{username.strip().lower()[:64]}", f"ip:{ip}")
    if login_throttle.is_locked(*throttle_keys):
        logger.warning("Login lockout active (ip=%s)", ip)
        _flash(request, "Too many failed attempts. Try again later.", "error")
        return RedirectResponse("/login", status_code=303)

    if authenticate(username, password):
        # Rotate the session on privilege change to prevent fixation.
        dest = _safe_next(next)
        request.session.clear()
        _csrf_token(request)
        if totp_enabled():
            request.session[SESSION_PENDING_2FA] = username
            request.session["login_next"] = dest
            logger.info("Password ok, TOTP required (user=%s, ip=%s)", username, ip)
            return RedirectResponse("/login/totp", status_code=303)
        login_throttle.record_success(*throttle_keys)
        request.session[SESSION_USER_KEY] = username
        logger.info("Login succeeded (user=%s, ip=%s)", username, ip)
        return RedirectResponse(dest, status_code=303)

    login_throttle.record_failure(*throttle_keys)
    logger.warning("Login failed (ip=%s)", ip)
    _flash(request, "Invalid username or password.", "error")
    return RedirectResponse("/login", status_code=303)


@app.get("/login/totp", response_class=HTMLResponse)
async def login_totp_get(request: Request):
    if not request.session.get(SESSION_PENDING_2FA):
        return RedirectResponse("/login", status_code=303)
    if current_user(request):
        return RedirectResponse("/services", status_code=303)
    return TEMPLATES.TemplateResponse(
        request,
        "login_totp.html",
        _ctx(request, title="Authenticator code"),
    )


@app.post("/login/totp")
async def login_totp_post(
    request: Request,
    code: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
):
    if not _check_csrf(request, csrf_token):
        return _csrf_reject(request, "/login/totp")
    pending = request.session.get(SESSION_PENDING_2FA)
    if not pending:
        return RedirectResponse("/login", status_code=303)

    ip = _client_ip(request)
    throttle_keys = (f"user:{str(pending).lower()}", f"ip:{ip}", f"totp:{ip}")
    if login_throttle.is_locked(*throttle_keys):
        request.session.pop(SESSION_PENDING_2FA, None)
        _flash(request, "Too many failed attempts. Try again later.", "error")
        return RedirectResponse("/login", status_code=303)

    if verify_totp(code):
        login_throttle.record_success(*throttle_keys)
        dest = _safe_next(request.session.pop("login_next", "/services"))
        request.session.clear()
        request.session[SESSION_USER_KEY] = pending
        _csrf_token(request)
        logger.info("Login succeeded with TOTP (user=%s, ip=%s)", pending, ip)
        return RedirectResponse(dest, status_code=303)

    login_throttle.record_failure(*throttle_keys)
    logger.warning("TOTP failed (ip=%s)", ip)
    _flash(request, "Invalid authenticator code.", "error")
    return RedirectResponse("/login/totp", status_code=303)


@app.post("/logout")
async def logout(request: Request, csrf_token: Annotated[str, Form()] = ""):
    if not _check_csrf(request, csrf_token):
        return _csrf_reject(request, "/")
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/services", response_class=HTMLResponse)
async def services_list(request: Request):
    if redir := _require_login(request):
        return redir
    had_www = get_service("www") is not None
    had_site = get_service("site") is not None
    ensure_apex_routes()
    if not had_www and get_service("www") is not None:
        _flash(
            request,
            "Created system route www (redirect → apex). Edit it to change the target URL.",
            "ok",
        )
    if not had_site and get_service("site") is not None:
        _flash(
            request,
            "Created system route site (apex homepage / placeholder).",
            "ok",
        )
    snap = runtime_mod.fetch_runtime()
    statuses = statusstore.all_statuses()
    rows = [publish_mod.service_view(s, statuses, snap) for s in list_services()]
    return TEMPLATES.TemplateResponse(
        request,
        "services.html",
        _ctx(
            request,
            title="Services",
            rows=rows,
            runtime_ok=snap.ok,
            runtime_error=snap.error,
            provider_errors=snap.provider_errors[:8],
        ),
    )


@app.get("/services/new", response_class=HTMLResponse)
async def services_new(request: Request):
    if redir := _require_login(request):
        return redir
    return TEMPLATES.TemplateResponse(
        request,
        "service_form.html",
        _ctx(request, title="Add service", mode="create", service=None),
    )


@app.post("/services/new")
async def services_create(
    request: Request,
    name: Annotated[str, Form()] = "",
    upstream: Annotated[str, Form()] = "",
    route_mode: Annotated[str, Form()] = "proxy",
    domain: Annotated[str, Form()] = "",
    subdomain: Annotated[str, Form()] = "",
    route_path: Annotated[str, Form()] = "",
    strip_prefix: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
):
    if redir := _require_login(request):
        return redir
    if not _check_csrf(request, csrf_token):
        return _csrf_reject(request, "/services/new")
    try:
        svc = create_service(
            name,
            upstream,
            domain=domain or None,
            subdomain=subdomain or None,
            route_path=route_path,
            strip_prefix=strip_prefix == "on",
            kind=route_mode or KIND_PROXY,
        )
    except ValueError as exc:
        _flash(request, str(exc), "error")
        return RedirectResponse("/services/new", status_code=303)
    logger.info(
        "Service created (name=%s, url=%s, upstream=%s)",
        svc.name,
        svc.public_url,
        svc.upstream,
    )
    dns_note = _dns_ensure(svc.host)
    result = await asyncio.to_thread(
        publish_mod.verify_service, svc.name, run_probes=True
    )
    kind = "ok" if result.ok else "error"
    _flash(
        request,
        f"Added {svc.public_url}. {result.message}{dns_note}",
        kind,
    )
    return RedirectResponse("/services", status_code=303)


@app.get("/services/{name}/edit", response_class=HTMLResponse)
async def services_edit(name: str, request: Request):
    if redir := _require_login(request):
        return redir
    if name in ("site", "www"):
        ensure_apex_routes()
    svc = get_service(name)
    if svc is None:
        _flash(request, "Service not found.", "error")
        return RedirectResponse("/services", status_code=303)
    snap = runtime_mod.fetch_runtime()
    row = publish_mod.service_view(svc, statusstore.all_statuses(), snap)
    return TEMPLATES.TemplateResponse(
        request,
        "service_form.html",
        _ctx(
            request,
            title=f"Edit {name}",
            mode="edit",
            service=svc,
            row=row,
            runtime_ok=snap.ok,
            runtime_error=snap.error,
        ),
    )


@app.post("/services/{name}/edit")
async def services_update(
    name: str,
    request: Request,
    upstream: Annotated[str, Form()] = "",
    route_mode: Annotated[str, Form()] = "",
    site_mode: Annotated[str, Form()] = "",
    new_name: Annotated[str, Form()] = "",
    domain: Annotated[str, Form()] = "",
    subdomain: Annotated[str, Form()] = "",
    route_path: Annotated[str, Form()] = "",
    strip_prefix: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
):
    if redir := _require_login(request):
        return redir
    if not _check_csrf(request, csrf_token):
        return _csrf_reject(request, "/services")
    if name in ("site", "www"):
        ensure_apex_routes()
    old = get_service(name)
    old_host = old.host if old else ""
    # Normalize mode: site_mode legacy values → route_mode.
    mode = (route_mode or site_mode or "").strip().lower()
    if mode == "custom":
        mode = KIND_PROXY
    if mode == "placeholder":
        mode = KIND_PLACEHOLDER
    if name == "www":
        mode = KIND_REDIRECT
    if name == "site" and not mode:
        mode = KIND_PLACEHOLDER
    if mode in (KIND_PROXY, KIND_REDIRECT) and not (upstream or "").strip():
        _flash(
            request,
            "Enter a URL for proxy/redirect mode, or choose the built-in placeholder.",
            "error",
        )
        return RedirectResponse(f"/services/{name}/edit", status_code=303)
    if mode == KIND_PLACEHOLDER:
        upstream = ""
    try:
        # Checkbox: absent from POST when unchecked → explicitly False for apps.
        strip_arg = None
        if old is None or old.source != "system":
            strip_arg = strip_prefix == "on"
        svc = update_service(
            name,
            upstream=upstream,
            new_name=new_name or None,
            domain=domain or None,
            subdomain=subdomain or None,
            route_path=route_path,
            strip_prefix=strip_arg,
            kind=mode or None,
        )
    except ValueError as exc:
        _flash(request, str(exc), "error")
        return RedirectResponse(f"/services/{name}/edit", status_code=303)
    logger.info(
        "Service updated (name=%s, url=%s, upstream=%s)",
        svc.name,
        svc.public_url,
        svc.upstream,
    )
    dns_note = ""
    if svc.host != old_host:
        dns_note = _dns_ensure(svc.host)
        if old_host:
            dns_note += _dns_delete(old_host)
    result = await asyncio.to_thread(
        publish_mod.verify_service, svc.name, run_probes=True
    )
    kind = "ok" if result.ok else "error"
    _flash(request, f"Updated {svc.public_url}. {result.message}{dns_note}", kind)
    return RedirectResponse(f"/services/{svc.name}/edit", status_code=303)


@app.post("/services/{name}/verify")
async def services_verify(
    name: str,
    request: Request,
    csrf_token: Annotated[str, Form()] = "",
):
    if redir := _require_login(request):
        return redir
    if not _check_csrf(request, csrf_token):
        return _csrf_reject(request, "/services")
    result = await asyncio.to_thread(
        publish_mod.verify_service, name, run_probes=True
    )
    kind = "ok" if result.ok else "error"
    _flash(request, result.message, kind)
    return RedirectResponse(f"/services/{name}/edit", status_code=303)


@app.post("/services/{name}/probe")
async def services_probe(
    name: str,
    request: Request,
    csrf_token: Annotated[str, Form()] = "",
):
    if redir := _require_login(request):
        return redir
    if not _check_csrf(request, csrf_token):
        return _csrf_reject(request, "/services")
    result = await asyncio.to_thread(
        publish_mod.verify_service, name, run_probes=True
    )
    parts = [result.message]
    if result.direct:
        d = result.direct
        parts.append(
            f"Direct: ok={d.get('ok')} HTTP={d.get('http_status')} "
            f"{d.get('duration_ms')}ms {d.get('error') or d.get('detail') or ''}".strip()
        )
    if result.via:
        v = result.via
        parts.append(
            f"Via Traefik: ok={v.get('ok')} HTTP={v.get('http_status')} "
            f"{v.get('duration_ms')}ms {v.get('error') or v.get('detail') or ''}".strip()
        )
    # Takeover success is enough for green; probe detail is informational.
    kind = "ok" if result.ok else "error"
    _flash(request, " | ".join(parts), kind)
    return RedirectResponse(f"/services/{name}/edit", status_code=303)


@app.get("/diagnose", response_class=HTMLResponse)
async def diagnose_page(request: Request):
    if redir := _require_login(request):
        return redir
    report = build_diagnose_report()
    return TEMPLATES.TemplateResponse(
        request,
        "diagnose.html",
        _ctx(request, title="Diagnose", report=report),
    )


@app.get("/diagnose.txt")
async def diagnose_txt(request: Request):
    if redir := _require_login(request):
        return redir
    report = build_diagnose_report()
    return Response(
        content=report,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="gate-diagnose.txt"'},
    )


@app.post("/services/{name}/delete")
async def services_delete(
    name: str,
    request: Request,
    csrf_token: Annotated[str, Form()] = "",
):
    if redir := _require_login(request):
        return redir
    if not _check_csrf(request, csrf_token):
        return _csrf_reject(request, "/services")
    svc = get_service(name)
    host = svc.host if svc else ""
    try:
        delete_service(name)
    except ValueError as exc:
        _flash(request, str(exc), "error")
        return RedirectResponse("/services", status_code=303)
    logger.info("Service deleted (name=%s)", name)
    dns_note = _dns_delete(host) if host else ""
    _flash(request, f"Removed service '{name}'.{dns_note}")
    return RedirectResponse("/services", status_code=303)


@app.get("/settings", response_class=HTMLResponse)
async def settings_get(request: Request):
    if redir := _require_login(request):
        return redir
    pending_secret = request.session.get(SESSION_PENDING_TOTP_SECRET)
    totp_setup = None
    if pending_secret:
        user = current_user(request) or "admin"
        totp_setup = {
            "secret": pending_secret,
            "manual_key": totp_mod.manual_entry_key(pending_secret),
            "qr_uri": totp_mod.qr_svg_data_uri(pending_secret, user),
            "otpauth": totp_mod.provisioning_uri(pending_secret, user),
        }
    return TEMPLATES.TemplateResponse(
        request,
        "settings.html",
        _ctx(
            request,
            title="Settings",
            totp_setup=totp_setup,
            site_placeholder_html=load_site_placeholder_html(),
        ),
    )


@app.post("/settings/site-placeholder")
async def settings_site_placeholder_post(
    request: Request,
    html: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
):
    if redir := _require_login(request):
        return redir
    if not _check_csrf(request, csrf_token):
        return _csrf_reject(request, "/settings")
    try:
        save_site_placeholder_html(html)
    except ValueError as exc:
        _flash(request, str(exc), "error")
        return RedirectResponse("/settings", status_code=303)
    logger.info("Site placeholder HTML saved (%s bytes)", len(html.encode("utf-8")))
    _flash(request, "Apex placeholder page saved. Reload https://your-domain/ to preview.")
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/site-placeholder/reset")
async def settings_site_placeholder_reset(
    request: Request,
    csrf_token: Annotated[str, Form()] = "",
):
    if redir := _require_login(request):
        return redir
    if not _check_csrf(request, csrf_token):
        return _csrf_reject(request, "/settings")
    reset_site_placeholder_html()
    logger.info("Site placeholder HTML reset to packaged default")
    _flash(request, "Apex placeholder restored to the packaged default.")
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/totp/start")
async def totp_start(request: Request, csrf_token: Annotated[str, Form()] = ""):
    if redir := _require_login(request):
        return redir
    if not _check_csrf(request, csrf_token):
        return _csrf_reject(request, "/settings")
    if totp_enabled():
        _flash(request, "Authenticator is already enabled.", "error")
        return RedirectResponse("/settings", status_code=303)
    request.session[SESSION_PENDING_TOTP_SECRET] = totp_mod.generate_secret()
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/totp/confirm")
async def totp_confirm(
    request: Request,
    code: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
):
    if redir := _require_login(request):
        return redir
    if not _check_csrf(request, csrf_token):
        return _csrf_reject(request, "/settings")
    pending = request.session.get(SESSION_PENDING_TOTP_SECRET)
    if not pending:
        _flash(request, "No authenticator setup in progress.", "error")
        return RedirectResponse("/settings", status_code=303)
    ok, _ = totp_mod.verify_code(pending, code)
    if not ok:
        _flash(request, "Invalid code — check the time on your phone and try again.", "error")
        return RedirectResponse("/settings", status_code=303)
    save_totp_secret(pending)
    request.session.pop(SESSION_PENDING_TOTP_SECRET, None)
    logger.info("TOTP enabled for admin")
    _flash(request, "Authenticator app enabled. It will be required at next login.")
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/totp/cancel")
async def totp_cancel(request: Request, csrf_token: Annotated[str, Form()] = ""):
    if redir := _require_login(request):
        return redir
    if not _check_csrf(request, csrf_token):
        return _csrf_reject(request, "/settings")
    request.session.pop(SESSION_PENDING_TOTP_SECRET, None)
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings/totp/disable")
async def totp_disable(
    request: Request,
    password: Annotated[str, Form()] = "",
    code: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
):
    if redir := _require_login(request):
        return redir
    if not _check_csrf(request, csrf_token):
        return _csrf_reject(request, "/settings")
    user = current_user(request) or ""
    if not authenticate(user, password) or not verify_totp(code):
        _flash(request, "Password or authenticator code incorrect.", "error")
        return RedirectResponse("/settings", status_code=303)
    save_totp_secret("")
    request.session.pop(SESSION_PENDING_TOTP_SECRET, None)
    logger.info("TOTP disabled for admin")
    _flash(request, "Authenticator app disabled.")
    return RedirectResponse("/settings", status_code=303)


@app.post("/settings")
async def settings_post(
    request: Request,
    domain: Annotated[str, Form()] = "",
    extra_domains: Annotated[str, Form()] = "",
    acme_email: Annotated[str, Form()] = "",
    acme_staging: Annotated[str, Form()] = "",
    cf_api_token: Annotated[str, Form()] = "",
    cf_target: Annotated[str, Form()] = "",
    cf_proxied: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
):
    if redir := _require_login(request):
        return redir
    if not _check_csrf(request, csrf_token):
        return _csrf_reject(request, "/settings")
    settings = load_settings()
    settings.domain = domain.strip().lower()
    settings.extra_domains = [d.strip().lower() for d in extra_domains.split(",") if d.strip()]
    settings.acme_email = acme_email.strip()
    settings.acme_staging = acme_staging == "on"
    try:
        save_settings(settings, rewrite_hosts=True)
    except ValueError as exc:
        _flash(request, str(exc), "error")
        return RedirectResponse("/settings", status_code=303)

    # Cloudflare DNS automation — blank token keeps the stored one.
    dns_config = dns.load_dns_config()
    dns_config.target = cf_target.strip().lower().rstrip(".")
    dns_config.proxied = cf_proxied == "on"
    if cf_api_token.strip():
        dns_config.api_token = cf_api_token.strip()
    dns.save_dns_config(dns_config)

    dns_note = ""
    if dns_config.enabled:
        try:
            zones = dns.list_zones(dns_config.api_token)
            matched = [d for d in settings.allowed_domains if dns._find_zone(f"x.{d}", zones)]
            missing = [d for d in settings.allowed_domains if d not in matched]
            dns_note = f" Cloudflare OK — zones visible: {', '.join(sorted(zones)) or 'none'}."
            if missing:
                dns_note += f" WARNING: no zone covers: {', '.join(missing)}."
        except dns.DnsError as exc:
            dns_note = f" Cloudflare token verification failed: {exc}"
    logger.info(
        "Settings saved (domain=%s, extra=%s, staging=%s, dns=%s)",
        settings.domain,
        ",".join(settings.extra_domains),
        settings.acme_staging,
        dns_config.enabled,
    )
    acme_note = ""
    if not settings.acme_staging:
        acme_note = (
            " Staging off in traefik.yml — run "
            "`bash /opt/gate/scripts/switch-acme-prod.sh` in the CT "
            "to clear acme.json and restart Traefik, or browsers keep staging certs."
        )
    _flash(request, f"Settings saved.{dns_note}{acme_note}")
    return RedirectResponse("/settings", status_code=303)
