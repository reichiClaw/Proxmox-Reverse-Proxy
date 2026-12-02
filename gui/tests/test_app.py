from __future__ import annotations

from gui.app.paths import APPS_DIR

from .conftest import TEST_PASSWORD, do_login, do_setup, get_csrf


class TestHealth:
    def test_healthz_public_and_minimal(self, client):
        resp = client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}


class TestBootstrapFlow:
    def test_everything_redirects_to_setup_before_bootstrap(self, client):
        for path in ("/", "/services", "/settings", "/login"):
            resp = client.get(path, follow_redirects=False)
            assert resp.status_code == 303
            assert resp.headers["location"] == "/setup"

    def test_setup_creates_admin_and_signs_in(self, client):
        resp = do_setup(client)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/services"
        assert client.get("/services").status_code == 200

    def test_setup_rejects_missing_csrf(self, client):
        client.get("/setup")
        resp = client.post(
            "/setup",
            data={"username": "admin", "password": TEST_PASSWORD, "password2": TEST_PASSWORD},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        # still requires setup — no account was created
        from gui.app.auth import is_bootstrap_required

        assert is_bootstrap_required()

    def test_setup_unavailable_after_bootstrap(self, client):
        do_setup(client)
        resp = client.get("/setup", follow_redirects=False)
        assert resp.headers["location"] == "/login"


class TestLogin:
    def test_login_and_logout(self, client):
        do_setup(client)
        client.post("/logout", data={"csrf_token": get_csrf(client, "/services")})
        resp = client.get("/services", follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"].startswith("/login")

        resp = do_login(client)
        assert resp.headers["location"] == "/services"
        assert client.get("/services").status_code == 200

    def test_wrong_password_rejected(self, client):
        do_setup(client)
        client.post("/logout", data={"csrf_token": get_csrf(client, "/services")})
        resp = do_login(client, password="not-the-password!")
        assert resp.headers["location"] == "/login"
        resp = client.get("/services", follow_redirects=False)
        assert resp.status_code == 303

    def test_open_redirect_blocked(self, client):
        do_setup(client)
        client.post("/logout", data={"csrf_token": get_csrf(client, "/services")})
        token = get_csrf(client, "/login")
        resp = client.post(
            "/login",
            data={
                "username": "admin",
                "password": TEST_PASSWORD,
                "next": "//evil.example.com/phish",
                "csrf_token": token,
            },
            follow_redirects=False,
        )
        assert resp.headers["location"] == "/services"

    def test_lockout_after_repeated_failures(self, client):
        do_setup(client)
        client.post("/logout", data={"csrf_token": get_csrf(client, "/services")})
        for _ in range(5):
            do_login(client, password="wrong-password-x")
        # correct password now rejected while locked
        resp = do_login(client)
        assert resp.headers["location"] == "/login"
        follow = client.get("/login")
        assert "Too many failed attempts" in follow.text

    def test_session_cookie_flags(self, client):
        resp = client.get("/setup", follow_redirects=False)
        set_cookie = resp.headers.get("set-cookie", "")
        assert "httponly" in set_cookie.lower()
        assert "samesite=lax" in set_cookie.lower()


class TestSecurityHeaders:
    def test_headers_present(self, client):
        resp = client.get("/healthz")
        assert resp.headers["X-Content-Type-Options"] == "nosniff"
        assert resp.headers["X-Frame-Options"] == "DENY"
        assert "default-src 'self'" in resp.headers["Content-Security-Policy"]
        assert "script-src 'self'" in resp.headers["Content-Security-Policy"]


class TestServiceCrud:
    def test_create_requires_auth(self, client):
        do_setup(client)
        client.post("/logout", data={"csrf_token": get_csrf(client, "/services")})
        resp = client.post(
            "/services/new",
            data={"name": "sneaky", "upstream": "http://10.0.0.9:80", "csrf_token": "x"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert not (APPS_DIR / "sneaky.yml").exists()

    def test_create_requires_csrf(self, client):
        do_setup(client)
        resp = client.post(
            "/services/new",
            data={"name": "sneaky", "upstream": "http://10.0.0.9:80"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert not (APPS_DIR / "sneaky.yml").exists()

    def test_create_edit_delete_with_csrf(self, client):
        do_setup(client)
        token = get_csrf(client, "/services/new")
        client.post(
            "/services/new",
            data={"name": "gitea", "upstream": "http://10.0.0.5:3000", "csrf_token": token},
        )
        assert (APPS_DIR / "gitea.yml").exists()

        token = get_csrf(client, "/services/gitea/edit")
        client.post(
            "/services/gitea/edit",
            data={"upstream": "http://10.0.0.5:3001", "new_name": "gitea", "csrf_token": token},
        )
        assert 'url: "http://10.0.0.5:3001"' in (APPS_DIR / "gitea.yml").read_text()

        token = get_csrf(client, "/services")
        client.post("/services/gitea/delete", data={"csrf_token": token})
        assert not (APPS_DIR / "gitea.yml").exists()

    def test_create_path_based_route(self, client):
        do_setup(client)
        token = get_csrf(client, "/services/new")
        client.post(
            "/services/new",
            data={
                "name": "gotify",
                "upstream": "http://10.2.0.6:8680",
                "csrf_token": token,
            },
        )
        token = get_csrf(client, "/services/new")
        client.post(
            "/services/new",
            data={
                "name": "gotify-webhook",
                "subdomain": "gotify",
                "route_path": "/webhook",
                "upstream": "http://10.2.0.6:8682/webhook",
                "csrf_token": token,
            },
        )
        content = (APPS_DIR / "gotify-webhook.yml").read_text()
        assert "PathPrefix(`/webhook`)" in content
        assert "Host(`gotify.test.example.com`)" in content
        assert "stripPrefix" not in content
        page = client.get("/services")
        assert "gotify.test.example.com/webhook" in page.text

    def test_create_strip_prefix_route(self, client):
        do_setup(client)
        token = get_csrf(client, "/services/new")
        client.post(
            "/services/new",
            data={
                "name": "dashboard",
                "upstream": "http://10.2.0.8:8080",
                "csrf_token": token,
            },
        )
        token = get_csrf(client, "/services/new")
        client.post(
            "/services/new",
            data={
                "name": "dashboard-admin",
                "subdomain": "dashboard",
                "route_path": "/admin",
                "strip_prefix": "on",
                "upstream": "http://10.2.0.8:7200",
                "csrf_token": token,
            },
        )
        content = (APPS_DIR / "dashboard-admin.yml").read_text()
        assert "Host(`dashboard.test.example.com`)" in content
        assert "PathPrefix(`/admin`)" in content
        assert "stripPrefix:" in content
        assert "- /admin" in content
        page = client.get("/services")
        assert "dashboard.test.example.com/admin" in page.text
        assert "strip" in page.text

        # Edit form shows the checkbox checked.
        edit = client.get("/services/dashboard-admin/edit")
        assert edit.status_code == 200
        assert 'name="strip_prefix"' in edit.text
        assert "checked" in edit.text

        # Uncheck strip via edit.
        token = get_csrf(client, "/services/dashboard-admin/edit")
        client.post(
            "/services/dashboard-admin/edit",
            data={
                "new_name": "dashboard-admin",
                "subdomain": "dashboard",
                "domain": "test.example.com",
                "route_path": "/admin",
                "upstream": "http://10.2.0.8:7200",
                "route_mode": "proxy",
                "csrf_token": token,
            },
        )
        content = (APPS_DIR / "dashboard-admin.yml").read_text()
        assert "stripPrefix" not in content
        assert "PathPrefix(`/admin`)" in content

    def test_create_rejects_bad_upstream(self, client):
        do_setup(client)
        token = get_csrf(client, "/services/new")
        client.post(
            "/services/new",
            data={"name": "bad", "upstream": 'http://h"/inject', "csrf_token": token},
        )
        assert not (APPS_DIR / "bad.yml").exists()

    def test_system_service_delete_blocked(self, client):
        do_setup(client)
        token = get_csrf(client, "/services")
        client.post("/services/pve/delete", data={"csrf_token": token})
        from gui.app.paths import GATE_YML, PVE_YML

        assert PVE_YML.exists()
        client.post("/services/gate/delete", data={"csrf_token": token})
        assert GATE_YML.exists()
        page = client.get("/services")
        assert "system (fixed)" in page.text
        edit = client.get("/services/gate/edit")
        assert "name and public host are fixed" in edit.text
        assert 'name="subdomain"' not in edit.text


class TestStatusAndDiagnose:
    def test_services_list_shows_status_pills(self, client):
        do_setup(client)
        token = get_csrf(client, "/services/new")
        client.post(
            "/services/new",
            data={"name": "statusy", "upstream": "http://10.0.0.5:80", "csrf_token": token},
        )
        page = client.get("/services")
        assert "Saved" in page.text
        assert "Active" in page.text
        assert "Checked" in page.text

    def test_edit_shows_configured_vs_active(self, client):
        do_setup(client)
        token = get_csrf(client, "/services/new")
        client.post(
            "/services/new",
            data={"name": "cmp", "upstream": "http://10.0.0.5:80", "csrf_token": token},
        )
        page = client.get("/services/cmp/edit")
        assert "Konfiguriertes Ziel" in page.text
        assert "http://10.0.0.5:80" in page.text
        assert "Speichern und prüfen" in page.text or "Save" in page.text

    def test_site_placeholder_save_without_upstream(self, client):
        from gui.app.paths import SITE_PLACEHOLDER_UPSTREAM, SITE_YML, WWW_YML

        do_setup(client)
        page = client.get("/services")
        assert "site" in page.text
        assert "www" in page.text
        assert "test.example.com" in page.text
        assert "redirect" in page.text.lower() or "www" in page.text

        edit = client.get("/services/site/edit")
        assert edit.status_code == 200
        assert 'name="route_mode"' in edit.text
        assert "Built-in HTML placeholder" in edit.text

        token = get_csrf(client, "/services/site/edit")
        resp = client.post(
            "/services/site/edit",
            data={
                "route_mode": "placeholder",
                "upstream": "",
                "new_name": "site",
                "csrf_token": token,
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        text = SITE_YML.read_text()
        assert SITE_PLACEHOLDER_UPSTREAM in text
        assert "Host(`test.example.com`)" in text

        www_edit = client.get("/services/www/edit")
        assert www_edit.status_code == 200
        assert 'name="route_mode"' in www_edit.text
        assert "Redirect to URL" in www_edit.text
        token = get_csrf(client, "/services/www/edit")
        resp = client.post(
            "/services/www/edit",
            data={
                "route_mode": "redirect",
                "upstream": "https://test.example.com/",
                "new_name": "www",
                "csrf_token": token,
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "www-redirect" in WWW_YML.read_text()
        assert "test.example.com" in WWW_YML.read_text()

    def test_diagnose_page_and_download(self, client):
        do_setup(client)
        page = client.get("/diagnose")
        assert page.status_code == 200
        assert "Diagnose" in page.text
        dl = client.get("/diagnose.txt")
        assert dl.status_code == 200
        assert "text/plain" in dl.headers.get("content-type", "")
        assert "Gate diagnose report" in dl.text


class TestSettingsPage:
    def test_settings_update_and_injection_rejected(self, client):
        do_setup(client)
        token = get_csrf(client, "/settings")
        client.post(
            "/settings",
            data={
                "domain": "new.example.org",
                "acme_email": "ops@new.example.org",
                "acme_staging": "on",
                "csrf_token": token,
            },
        )
        from gui.app.store import load_settings

        assert load_settings().domain == "new.example.org"

        token = get_csrf(client, "/settings")
        client.post(
            "/settings",
            data={
                "domain": "evil.com`) || Host(`x",
                "acme_email": "ops@new.example.org",
                "acme_staging": "on",
                "csrf_token": token,
            },
        )
        assert load_settings().domain == "new.example.org"

    def test_site_placeholder_edit_and_reset(self, client):
        do_setup(client)
        page = client.get("/settings")
        assert page.status_code == 200
        assert "Apex placeholder page" in page.text
        assert "rcserver" in page.text or "<!DOCTYPE html>" in page.text

        token = get_csrf(client, "/settings")
        custom = (
            "<!DOCTYPE html><html><head><title>hi</title></head>"
            "<body><h1>{{HOST}}</h1><p>custom rcserver mark</p></body></html>"
        )
        resp = client.post(
            "/settings/site-placeholder",
            data={"html": custom, "csrf_token": token},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        from gui.app.paths import SITE_PLACEHOLDER_HTML
        from gui.app.store import load_site_placeholder_html

        assert SITE_PLACEHOLDER_HTML.exists()
        assert "custom rcserver mark" in load_site_placeholder_html()

        token = get_csrf(client, "/settings")
        bad = client.post(
            "/settings/site-placeholder",
            data={"html": "not html at all", "csrf_token": token},
            follow_redirects=True,
        )
        assert bad.status_code == 200
        assert "full HTML document" in bad.text
        assert "custom rcserver mark" in load_site_placeholder_html()

        token = get_csrf(client, "/settings")
        client.post(
            "/settings/site-placeholder/reset",
            data={"csrf_token": token},
            follow_redirects=False,
        )
        restored = load_site_placeholder_html()
        assert "rcserver" in restored
        assert "custom rcserver mark" not in restored
