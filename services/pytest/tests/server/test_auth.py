import datetime as dt
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from opengsync_db import SyncSession, categories as C

from server.core import auth as core_auth

from ._http import auth, get, post_form


def _public(response) -> None:
    assert response.status_code not in (303, 401, 403)


def test_health(client: TestClient):
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_help_is_public(client: TestClient):
    _public(client.get("/help", follow_redirects=False))


def test_help_shows_insider_sops_only_to_insiders(client: TestClient, user_token: str, insider_token: str):
    insider_sop = "I need to Re-Sequence whole pool"
    assert insider_sop not in client.get("/help").text
    assert insider_sop not in client.get("/help", headers=auth(user_token)).text
    assert insider_sop in client.get("/help", headers=auth(insider_token)).text


def test_dashboard_requires_authentication(client: TestClient):
    response = get(client, "/")
    assert response.status_code == 303
    assert "/auth/login" in response.headers.get("location", "")


def test_login_page_is_public(client: TestClient):
    _public(get(client, "/auth/login"))


def test_login_form_is_public(client: TestClient):
    _public(get(client, "/htmx/auth/login"))


def test_register_form_is_public(client: TestClient):
    _public(get(client, "/htmx/auth/register"))


def test_complete_registration_page_is_public(client: TestClient):
    _public(get(client, "/auth/complete-registration/not-a-real-token"))


def test_reset_password_page_is_public(client: TestClient):
    _public(get(client, "/auth/reset-password", params={"token": "not-a-real-token"}))


def test_logout_requires_authentication(client: TestClient):
    response = client.post("/htmx/auth/logout", follow_redirects=False)
    assert response.status_code == 303
    assert "/auth/login" in response.headers.get("location", "")


def test_login_rejects_invalid_credentials(client: TestClient, user):
    response = post_form(
        client,
        "/htmx/auth/login",
        {"email": user.email, "password": "wrong-password"},
    )
    assert response.status_code == 202


def test_login_sets_access_token(client: TestClient, user):
    response = post_form(
        client,
        "/htmx/auth/login",
        {"email": user.email, "password": "testpassword"},
    )
    assert response.status_code in (200, 204, 303)
    assert "access_token" in response.cookies or "access_token" in response.headers.get("set-cookie", "")


def test_login_records_last_login(client: TestClient, session: SyncSession, user):
    assert user.last_login is None

    post_form(client, "/htmx/auth/login", {"email": user.email, "password": "testpassword"})

    session.expire_all()
    assert user.last_login is not None


def test_failed_login_does_not_record_last_login(client: TestClient, session: SyncSession, user):
    post_form(client, "/htmx/auth/login", {"email": user.email, "password": "wrong-password"})

    session.expire_all()
    assert user.last_login is None


def _deactivate_stale(session: SyncSession, user) -> None:
    user.role = C.UserRole.DEACTIVATED
    user.last_login = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=400)
    session.commit()


def _is_recent(value: dt.datetime | None) -> bool:
    return value is not None and value > dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)


def test_activate_user_restarts_inactivity_window(client: TestClient, session: SyncSession, user, insider_token: str, fake_mailer):
    _deactivate_stale(session, user)

    post_form(client, f"/htmx/auth/{user.id}/activate", {}, token=insider_token)

    session.expire_all()
    assert user.role == C.UserRole.CLIENT
    assert _is_recent(user.last_login)


def test_start_user_session_restarts_inactivity_window(client: TestClient, session: SyncSession, user, admin_token: str):
    _deactivate_stale(session, user)

    post_form(client, f"/htmx/auth/{user.id}/start-user-session", {}, token=admin_token)

    session.expire_all()
    assert user.role == C.UserRole.TEMPORARY
    assert _is_recent(user.last_login)


def test_dashboard_with_user_token(client: TestClient, user_token: str):
    response = client.get("/", headers=auth(user_token), follow_redirects=False)
    assert response.status_code not in (303, 401, 403)


def test_share_status_unknown_when_unconfigured(client: TestClient):
    from server.core import config

    original = dict(config.settings.app_config.canary_files)
    config.settings.app_config.canary_files.clear()
    try:
        response = client.get("/htmx/files/share-status")
        assert response.status_code == 200
        assert response.json() == {"status": "unknown", "details": {}}
    finally:
        config.settings.app_config.canary_files.update(original)


def test_share_status_online_degraded_offline(client: TestClient, tmp_path):
    from server.core import config

    original = dict(config.settings.app_config.canary_files)
    ok = tmp_path / "ok.txt"
    ok.write_text("ok\n")
    bad = tmp_path / "bad.txt"
    bad.write_text("nope\n")
    missing = tmp_path / "missing.txt"
    config.settings.app_config.canary_files.clear()
    try:
        config.settings.app_config.canary_files["ok"] = str(ok)
        response = client.get("/htmx/files/share-status")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "online"
        assert body["details"]["ok"] == "online"

        config.settings.app_config.canary_files["missing"] = str(missing)
        response = client.get("/htmx/files/share-status")
        assert response.status_code == 503
        body = response.json()
        assert body["status"] == "degraded"
        assert body["details"]["ok"] == "online"
        assert body["details"]["missing"] != "online"

        config.settings.app_config.canary_files.clear()
        config.settings.app_config.canary_files["bad"] = str(bad)
        response = client.get("/htmx/files/share-status")
        assert response.status_code == 503
        body = response.json()
        assert body["status"] == "offline"
        assert body["details"]["bad"] != "online"
    finally:
        config.settings.app_config.canary_files.clear()
        config.settings.app_config.canary_files.update(original)


# ---- ?redirect= after signing in ----------------------------------------------------

@pytest.mark.parametrize("target", ["/", "/pools/", "/pools/3?tab=libraries", "/help"])
def test_safe_redirect_accepts_app_pages(target: str):
    assert core_auth.safe_redirect(target) == target


@pytest.mark.parametrize("target", [
    None, "", "pools", "https://evil.example/", "//evil.example/x", "/\\evil.example", "\\\\evil.example",
    "/pools\r\nSet-Cookie: x=1", "javascript:alert(1)", "/auth/login", "/auth/login?redirect=/pools/",
    "/htmx/pools/table", "/api/health", "/api", "/" + "a" * 3000,
])
def test_safe_redirect_rejects_other_targets(target):
    assert core_auth.safe_redirect(target) is None


def _redirect_param(location: str) -> str | None:
    return parse_qs(urlsplit(location).query).get("redirect", [None])[0]


def test_unauthenticated_page_redirects_to_login_with_page(client: TestClient):
    response = get(client, "/pools/?status=1")
    assert response.status_code == 303
    location = response.headers["location"]
    assert "/auth/login" in location
    assert _redirect_param(location) == "/pools/?status=1"


def test_unauthenticated_dashboard_has_no_redirect(client: TestClient):
    response = get(client, "/")
    assert _redirect_param(response.headers["location"]) is None


def test_unauthenticated_htmx_redirects_back_to_browser_page(client: TestClient):
    response = get(client, "/htmx/pools/render-table-page", htmx=True, headers={"HX-Current-URL": "http://testserver/pools/?x=1"})
    location = response.headers.get("HX-Redirect", "")
    assert "/auth/login" in location
    assert _redirect_param(location) == "/pools/?x=1"


def test_login_page_passes_redirect_to_form(client: TestClient):
    page = get(client, "/auth/login", params={"redirect": "/pools/"})
    assert page.status_code == 200
    assert "redirect=%2Fpools%2F" in page.text

    form = get(client, "/htmx/auth/login", htmx=True, params={"redirect": "/pools/"})
    assert 'name="redirect"' in form.text
    assert 'value="/pools/"' in form.text


def test_login_page_drops_unsafe_redirect(client: TestClient):
    form = get(client, "/htmx/auth/login", htmx=True, params={"redirect": "//evil.example"})
    assert "evil.example" not in form.text


def test_login_redirects_to_requested_page(client: TestClient, user):
    response = post_form(
        client, "/htmx/auth/login",
        {"email": user.email, "password": "testpassword", "redirect": "/pools/3?tab=libraries"},
        htmx=True,
    )
    assert response.headers.get("HX-Redirect") == "/pools/3?tab=libraries"


def test_login_ignores_offsite_redirect(client: TestClient, user):
    response = post_form(
        client, "/htmx/auth/login",
        {"email": user.email, "password": "testpassword", "redirect": "//evil.example/x"},
        htmx=True,
    )
    location = response.headers.get("HX-Redirect", "")
    assert "evil.example" not in location
    assert urlsplit(location).path == "/"


def test_login_page_when_signed_in_follows_redirect(client: TestClient, user_token: str):
    response = client.get("/auth/login", params={"redirect": "/pools/"}, headers=auth(user_token), follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/pools/"


def test_login_page_when_signed_in_ignores_offsite_redirect(client: TestClient, user_token: str):
    response = client.get("/auth/login", params={"redirect": "https://evil.example"}, headers=auth(user_token), follow_redirects=False)
    assert response.status_code == 303
    assert "evil.example" not in response.headers["location"]


def test_sign_in_link_returns_to_current_page(client: TestClient):
    assert "/auth/login?redirect=%2Fhelp" in client.get("/help").text
