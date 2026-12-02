from __future__ import annotations

import stat

import pytest

from gui.app import store
from gui.app.paths import APPS_DIR, SETTINGS_FILE


class TestValidateName:
    def test_accepts_simple_labels(self):
        assert store.validate_name("gitea") == "gitea"
        assert store.validate_name("my-app") == "my-app"
        assert store.validate_name("  Gitea  ") == "gitea"

    @pytest.mark.parametrize(
        "bad",
        ["", "-app", "app-", "a b", "../etc", "a/b", "app.name", "a" * 64, "über"],
    )
    def test_rejects_invalid(self, bad):
        with pytest.raises(ValueError):
            store.validate_name(bad)

    def test_rejects_reserved(self):
        with pytest.raises(ValueError):
            store.validate_name("gate")

    def test_allow_reserved_for_existing_gate(self):
        assert store.validate_name("gate", allow_reserved=True) == "gate"


class TestValidateUpstream:
    @pytest.mark.parametrize(
        "ok",
        [
            "http://10.0.0.5:3000",
            "https://pve.internal:8006",
            "http://host",
            "http://[fd00::1]:9000",
            "https://app.example.com/base/path",
        ],
    )
    def test_accepts_valid(self, ok):
        assert store.validate_upstream(ok) == ok

    @pytest.mark.parametrize(
        "bad",
        [
            "ftp://host",
            "host:3000",
            "http://user:pass@host",
            "http://host:99999",
            "http://host?x=1",
            "http://host#frag",
            'http://host"/x',
            "http://host`whoami`",
            "http://host/path with space",
            "http://host/x\ny",
            "http://host|evil",
        ],
    )
    def test_rejects_invalid(self, bad):
        with pytest.raises(ValueError):
            store.validate_upstream(bad)


class TestValidateDomain:
    def test_accepts_valid(self):
        assert store.validate_domain("Lab.Example.COM") == "lab.example.com"

    @pytest.mark.parametrize(
        "bad",
        [
            "localhost",  # no dot
            "",
            "exa mple.com",
            "example.com`) || Host(`evil.com",
            "example..com",
            "-bad.example.com",
        ],
    )
    def test_rejects_invalid(self, bad):
        with pytest.raises(ValueError):
            store.validate_domain(bad)


class TestValidateRoutePath:
    @pytest.mark.parametrize("ok", ["", "/", "/webhook", "/api/v1", "/a-b_c~1"])
    def test_accepts(self, ok):
        out = store.validate_route_path(ok)
        if ok in ("", "/"):
            assert out == ""
        else:
            assert out.startswith("/")

    @pytest.mark.parametrize("bad", ["/../etc", "/x y", "/x`y", "/x\"y", "//x"])
    def test_rejects(self, bad):
        with pytest.raises(ValueError):
            store.validate_route_path(bad)


class TestServices:
    def test_create_and_delete(self):
        svc = store.create_service("gitea", "http://10.0.0.5:3000")
        assert svc.host == "gitea.test.example.com"
        path = APPS_DIR / "gitea.yml"
        assert path.exists()
        content = path.read_text()
        assert 'url: "http://10.0.0.5:3000"' in content
        assert "Host(`gitea.test.example.com`)" in content

        store.delete_service("gitea")
        assert not path.exists()

    def test_path_route_on_shared_host(self):
        store.create_service("gotify", "http://10.2.0.6:8680")
        svc = store.create_service(
            "gotify-webhook",
            "http://10.2.0.6:8682/webhook",
            subdomain="gotify",
            route_path="/webhook",
        )
        assert svc.host == "gotify.test.example.com"
        assert svc.route_path == "/webhook"
        assert svc.public_url == "https://gotify.test.example.com/webhook"
        assert svc.strip_prefix is False
        content = (APPS_DIR / "gotify-webhook.yml").read_text()
        assert "PathPrefix(`/webhook`)" in content
        assert "Host(`gotify.test.example.com`)" in content
        assert f"priority: {store.PATH_ROUTE_PRIORITY}" in content
        assert "stripPrefix" not in content
        # Round-trip parse
        parsed = store.get_service("gotify-webhook")
        assert parsed is not None
        assert parsed.route_path == "/webhook"
        assert parsed.subdomain == "gotify"
        assert parsed.strip_prefix is False

    def test_strip_prefix_path_route(self):
        store.create_service("dashboard", "http://10.2.0.8:8080")
        svc = store.create_service(
            "dashboard-admin",
            "http://10.2.0.8:7200",
            subdomain="dashboard",
            route_path="/admin",
            strip_prefix=True,
        )
        assert svc.host == "dashboard.test.example.com"
        assert svc.route_path == "/admin"
        assert svc.strip_prefix is True
        content = (APPS_DIR / "dashboard-admin.yml").read_text()
        assert "PathPrefix(`/admin`)" in content
        assert "stripPrefix:" in content
        assert "- /admin" in content
        assert "dashboard-admin-strip" in content
        assert f"priority: {store.PATH_ROUTE_PRIORITY}" in content
        parsed = store.get_service("dashboard-admin")
        assert parsed is not None
        assert parsed.strip_prefix is True
        assert "dashboard-admin-strip" not in parsed.middlewares

        # Turning strip off must remove the middleware block.
        updated = store.update_service("dashboard-admin", strip_prefix=False)
        assert updated.strip_prefix is False
        text = (APPS_DIR / "dashboard-admin.yml").read_text()
        assert "stripPrefix" not in text
        assert "PathPrefix(`/admin`)" in text

        with pytest.raises(ValueError, match="Strip prefix requires"):
            store.create_service(
                "bad-strip",
                "http://10.2.0.8:7200",
                strip_prefix=True,
            )

    def test_route_files_are_world_readable(self):
        store.create_service("readable", "http://10.0.0.5:80")
        mode = (APPS_DIR / "readable.yml").stat().st_mode & 0o777
        assert mode == 0o644

    def test_duplicate_create_rejected(self):
        store.create_service("gitea", "http://10.0.0.5:3000")
        with pytest.raises(ValueError):
            store.create_service("gitea", "http://10.0.0.6:3000")

    def test_system_service_cannot_be_deleted(self):
        with pytest.raises(ValueError):
            store.delete_service("pve")

    def test_gate_is_system_service_like_pve(self):
        from gui.app.paths import APPS_DIR, GATE_YML

        # Repo template is copied into the test config; ensure it exists.
        assert GATE_YML.exists() or (APPS_DIR / "gate.yml").exists()
        path = GATE_YML if GATE_YML.exists() else APPS_DIR / "gate.yml"
        if not path.exists():
            path.write_text(
                store._render_app_yaml(
                    "gate",
                    "test.example.com",
                    "http://127.0.0.1:8080",
                    allow_reserved=True,
                ),
                encoding="utf-8",
            )
        svc = store.get_service("gate")
        assert svc is not None
        assert svc.source == "system"
        with pytest.raises(ValueError, match="cannot be deleted"):
            store.delete_service("gate")
        updated = store.update_service("gate", upstream="http://127.0.0.1:8081")
        assert updated.source == "system"
        assert updated.upstream == "http://127.0.0.1:8081"
        assert updated.host == svc.host  # host stays fixed
        assert "gate-errors" in path.read_text()

    def test_cannot_create_reserved_gate(self):
        with pytest.raises(ValueError, match="reserved"):
            store.create_service("gate", "http://127.0.0.1:8080")

    def test_site_placeholder_html_roundtrip(self):
        from gui.app.paths import SITE_PLACEHOLDER_HTML

        default = store.load_site_placeholder_html()
        assert "<!DOCTYPE html>" in default
        assert "rcserver" in default
        assert 'viewBox="0 0 96 96"' in default  # inline SVG logo

        custom = (
            "<!DOCTYPE html><html><body><p id='x'>{{HOST}}</p></body></html>\n"
        )
        store.save_site_placeholder_html(custom)
        assert SITE_PLACEHOLDER_HTML.exists()
        assert store.load_site_placeholder_html() == custom

        with pytest.raises(ValueError, match="full HTML"):
            store.save_site_placeholder_html("just text")

        store.reset_site_placeholder_html()
        restored = store.load_site_placeholder_html()
        assert "rcserver" in restored
        assert "id='x'" not in restored
        # Saved file must be world-readable (gate-site DynamicUser).
        mode = SITE_PLACEHOLDER_HTML.stat().st_mode & 0o777
        assert mode == 0o644

    def test_site_empty_upstream_restores_placeholder(self):
        from gui.app.paths import SITE_PLACEHOLDER_UPSTREAM, SITE_YML

        SITE_YML.write_text(
            'http:\n  routers:\n    site:\n'
            '      rule: "Host(`test.example.com`) || Host(`www.test.example.com`)"\n'
            "  services:\n    site:\n      loadBalancer:\n"
            f'        servers:\n          - url: "http://10.2.0.9:80"\n',
            encoding="utf-8",
        )
        svc = store.update_system_service("site", upstream="")
        assert svc.upstream == SITE_PLACEHOLDER_UPSTREAM
        assert svc.uses_placeholder is True
        svc2 = store.update_system_service("site", upstream="http://10.2.0.9:8080")
        assert svc2.upstream == "http://10.2.0.9:8080"
        assert svc2.uses_placeholder is False

    def test_ensure_site_creates_and_repairs_domain(self):
        from gui.app.paths import SITE_PLACEHOLDER_UPSTREAM, SITE_YML, WWW_YML

        if SITE_YML.exists():
            SITE_YML.unlink()
        created = store.ensure_site_service()
        assert created is not None
        assert created.host == "test.example.com"
        assert created.upstream == SITE_PLACEHOLDER_UPSTREAM
        assert created.uses_placeholder is True
        text = SITE_YML.read_text()
        assert 'rule: "Host(`test.example.com`)"' in text
        assert "site-www:" not in text

        www = store.ensure_www_service()
        assert www is not None
        assert www.name == "www"
        assert www.host == "www.test.example.com"
        assert www.is_redirect is True
        assert "test.example.com" in www.upstream
        assert "redirectRegex:" in WWW_YML.read_text()
        assert "noop@internal" in WWW_YML.read_text()

        # Wrong apex from repo template — repair host, keep custom upstream.
        SITE_YML.write_text(
            'http:\n  routers:\n    site:\n'
            '      rule: "Host(`example.com`)"\n'
            "  services:\n    site:\n      loadBalancer:\n"
            '        servers:\n          - url: "http://10.2.0.9:80"\n',
            encoding="utf-8",
        )
        fixed = store.ensure_site_service()
        assert fixed is not None
        assert fixed.host == "test.example.com"
        assert fixed.upstream == "http://10.2.0.9:80"
        assert fixed.uses_placeholder is False

    def test_redirect_route_create_and_parse(self):
        svc = store.create_service(
            "oldblog",
            "https://new.example.org/",
            kind="redirect",
            subdomain="blog",
        )
        assert svc.is_redirect
        assert svc.host == "blog.test.example.com"
        from gui.app.paths import APPS_DIR

        text = (APPS_DIR / "oldblog.yml").read_text()
        assert "redirectRegex:" in text
        assert "noop@internal" in text
        assert "https://new.example.org/${1}" in text
        again = store.get_service("oldblog")
        assert again is not None
        assert again.is_redirect
        assert again.upstream.rstrip("/") == "https://new.example.org"

    def test_apex_host_does_not_yield_tld_domain(self):
        label, base = store.split_public_host(
            "test.example.com", known_domains=["test.example.com"]
        )
        assert label == ""
        assert base == "test.example.com"
        # Without known domains, 2-label hosts are treated as apex.
        label2, base2 = store.split_public_host("rcserver.io", known_domains=[])
        assert label2 == ""
        assert base2 == "rcserver.io"
        assert base2 != "io"

    def test_site_apex_and_www_rewrite(self):
        from gui.app.paths import SITE_YML, WWW_YML

        SITE_YML.write_text(
            'http:\n  routers:\n    site:\n'
            '      rule: "Host(`test.example.com`)"\n'
            "  services:\n    site:\n      loadBalancer:\n"
            '        servers:\n          - url: "http://127.0.0.1:8100"\n',
            encoding="utf-8",
        )
        WWW_YML.write_text(
            store._www_yaml_body("test.example.com", "https://test.example.com/"),
            encoding="utf-8",
        )
        store._rewrite_all_hosts("test.example.com", "new.example.org")
        text = SITE_YML.read_text()
        assert "Host(`new.example.org`)" in text
        assert "test.example.com" not in text
        www_text = WWW_YML.read_text()
        assert "www.new.example.org" in www_text
        assert "https://new.example.org" in www_text
        settings = store.load_settings()
        settings.domain = "new.example.org"
        store.save_settings(settings, rewrite_hosts=False)
        svc = store.get_service("site")
        assert svc is not None
        assert svc.source == "system"
        assert svc.host == "new.example.org"
        assert svc.domain == "new.example.org"
        assert svc.subdomain == ""
        assert svc.domain != "io"
        assert "io" != svc.domain

    def test_rename_service(self):
        store.create_service("gitea", "http://10.0.0.5:3000")
        svc = store.update_service("gitea", upstream="http://10.0.0.5:3000", new_name="forgejo")
        assert svc.name == "forgejo"
        assert not (APPS_DIR / "gitea.yml").exists()
        assert (APPS_DIR / "forgejo.yml").exists()

    def test_invalid_middleware_names_rejected_on_render(self):
        with pytest.raises(ValueError):
            store._render_app_yaml(
                "app", "test.example.com", "http://h:80", ["ok", "bad`injection"]
            )


class TestSecrets:
    def test_gui_env_written_0600(self):
        store.save_gui_auth("admin", "$2b$12$" + "x" * 53)
        mode = stat.S_IMODE(SETTINGS_FILE.stat().st_mode)
        assert mode == 0o600

    def test_env_values_reject_newlines(self):
        with pytest.raises(ValueError):
            store._write_env_file(
                SETTINGS_FILE, {"A": "value\nB=injected"}, "# test"
            )


class TestMultiDomain:
    def _add_extra(self, extra: str):
        settings = store.load_settings()
        settings.extra_domains = [extra]
        store.save_settings(settings)

    def test_create_on_extra_domain(self):
        self._add_extra("second.example.org")
        svc = store.create_service("app", "http://10.0.0.5:80", domain="second.example.org")
        assert svc.host == "app.second.example.org"
        assert svc.domain == "second.example.org"

    def test_create_rejects_unconfigured_domain(self):
        with pytest.raises(ValueError):
            store.create_service("app", "http://10.0.0.5:80", domain="evil.example.net")

    def test_edit_preserves_extra_domain(self):
        self._add_extra("second.example.org")
        store.create_service("app", "http://10.0.0.5:80", domain="second.example.org")
        svc = store.update_service("app", upstream="http://10.0.0.5:81")
        assert svc.host == "app.second.example.org"
        assert 'url: "http://10.0.0.5:81"' in (APPS_DIR / "app.yml").read_text()

    def test_edit_can_move_domain(self):
        self._add_extra("second.example.org")
        store.create_service("app", "http://10.0.0.5:80")
        svc = store.update_service(
            "app", upstream="http://10.0.0.5:80", domain="second.example.org"
        )
        assert svc.host == "app.second.example.org"

    def test_extra_domains_roundtrip_and_validation(self):
        settings = store.load_settings()
        settings.extra_domains = ["Second.Example.ORG", "third.example.net"]
        store.save_settings(settings)
        loaded = store.load_settings()
        assert loaded.extra_domains == ["second.example.org", "third.example.net"]
        assert loaded.allowed_domains[0] == loaded.domain

        settings.extra_domains = ["bad`domain.com"]
        with pytest.raises(ValueError):
            store.save_settings(settings)


class TestSettings:
    def test_save_settings_rewrites_hosts(self):
        store.create_service("gitea", "http://10.0.0.5:3000")
        settings = store.load_settings()
        settings.domain = "new.example.org"
        store.save_settings(settings)
        content = (APPS_DIR / "gitea.yml").read_text()
        assert "gitea.new.example.org" in content
        assert "test.example.com" not in content

    def test_save_settings_rejects_injection_domain(self):
        settings = store.load_settings()
        settings.domain = "evil.com`) || PathPrefix(`/"
        with pytest.raises(ValueError):
            store.save_settings(settings)

    def test_acme_toggle_patches_traefik_yml(self):
        from gui.app.paths import TRAEFIK_YML

        settings = store.load_settings()
        settings.acme_staging = False
        store.save_settings(settings)
        text = TRAEFIK_YML.read_text()
        assert "acme-v02.api.letsencrypt.org" in text.split("# Production:")[0]
        assert store.load_settings().acme_staging is False
