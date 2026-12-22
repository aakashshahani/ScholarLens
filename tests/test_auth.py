"""Accounts, sessions and the BYOK key store."""

from conftest import column, scalar

import api
from server import services

PW = "correct horse battery"


def test_register_sets_an_httponly_session_cookie(client):
    r = client.post("/api/auth/register", json={"email": "Carol@Example.com", "password": PW})
    assert r.status_code == 200
    body = r.json()
    assert body["email"] == "carol@example.com"  # normalised
    assert "password_hash" not in body and "api_key_encrypted" not in body
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert client.get("/api/auth/me").json()["email"] == "carol@example.com"


def test_short_passwords_and_bad_emails_are_rejected(client):
    assert client.post("/api/auth/register", json={"email": "d@example.com", "password": "short"}).status_code == 422
    bad_email = {"email": "not-an-email", "password": "long enough pw"}
    assert client.post("/api/auth/register", json=bad_email).status_code == 422


def test_duplicate_email_is_refused_without_saying_why(client, alice):
    r = client.post("/api/auth/register", json={"email": "alice@example.com", "password": "another password"})
    assert r.status_code == 409
    assert "already" not in r.json()["detail"].lower()


def test_wrong_password_and_unknown_email_get_the_same_answer(client, alice):
    wrong = client.post("/api/auth/login", json={"email": "alice@example.com", "password": "wrong password"})
    unknown = client.post("/api/auth/login", json={"email": "nobody@example.com", "password": "wrong password"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()


def test_login_rotates_the_session(client, alice):
    first = alice.cookies.get("session")
    r = client.post("/api/auth/login", json={"email": "alice@example.com", "password": "correct horse battery"})
    assert r.status_code == 200
    assert r.json()["session_token"] != first


def test_protected_routes_need_a_session(client):
    for path in ("/api/papers", "/api/auth/me", "/api/settings", "/api/contradictions"):
        assert client.get(path).status_code == 401, path


def test_bearer_token_works_when_cookies_are_blocked(client):
    token = client.post("/api/auth/register", json={"email": "e@example.com", "password": PW}).json()["session_token"]
    client.cookies.clear()
    assert client.get("/api/auth/me").status_code == 401
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_logout_revokes_the_session_server_side(client):
    token = client.post("/api/auth/register", json={"email": "f@example.com", "password": PW}).json()["session_token"]
    assert client.post("/api/auth/logout").status_code == 200
    client.cookies.clear()
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_expired_sessions_are_refused_and_deleted(client):
    token = client.post("/api/auth/register", json={"email": "g@example.com", "password": PW}).json()["session_token"]
    with services.db._cursor() as cur:
        cur.execute("UPDATE sessions SET expires_at = '2000-01-01T00:00:00+00:00'")
    client.cookies.clear()
    r = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401
    assert scalar("SELECT count(*) FROM sessions") == 0


def test_sessions_are_not_stored_in_plaintext(client):
    token = client.post("/api/auth/register", json={"email": "h@example.com", "password": PW}).json()["session_token"]
    stored = column("SELECT token FROM sessions")
    assert stored and token not in stored  # a database leak must not hand out live sessions


def test_byok_key_is_encrypted_at_rest_and_never_returned(alice):
    r = alice.put("/api/settings", json={"api_key": "sk-ant-user-secret-key"})
    assert r.status_code == 200 and r.json()["has_api_key"] is True
    stored = scalar("SELECT api_key_encrypted FROM users WHERE email = 'alice@example.com'")
    assert stored and "sk-ant-user-secret-key" not in stored
    settings = alice.get("/api/settings").json()
    assert "sk-ant-user-secret-key" not in str(settings)
    assert settings["api_key_masked"].strip("•") == ""


def test_unknown_models_are_refused(alice):
    assert alice.put("/api/settings", json={"model": "gpt-4o"}).status_code == 400


def test_opus_is_never_run_on_the_server_key(alice):
    import auth
    alice.put("/api/settings", json={"model": "claude-opus-4-8"})
    user = services.db.get_user_by_email("alice@example.com")
    assert auth.resolve_user_model(user) == api.settings.anthropic_model


# CSRF: Origin check on cookie-authenticated writes

def test_a_cookie_write_from_another_site_is_refused(alice):
    assert alice.post("/api/insights", json={}, headers={"Origin": "https://evil.example"}).status_code == 403
    assert alice.post("/api/insights", json={},
                      headers={"Referer": "https://evil.example/page"}).status_code == 403
    assert alice.post("/api/insights", json={}, headers={"Origin": "null"}).status_code == 403


def test_a_cookie_write_from_an_allowed_origin_or_no_browser_passes(alice):
    assert alice.post("/api/insights", json={}, headers={"Origin": "http://localhost:3000"}).status_code == 200
    assert alice.post("/api/insights", json={}).status_code == 200          # curl-style, no Origin
    assert alice.get("/api/papers", headers={"Origin": "https://evil.example"}).status_code == 200  # reads


def test_every_cors_origin_is_accepted_by_the_origin_check(alice, monkeypatch):
    from config import settings
    monkeypatch.setattr(settings, "frontend_origin", "https://app.example, https://preview.example/")
    assert {"https://app.example", "https://preview.example"} <= set(settings.allowed_origins)
    for origin in settings.allowed_origins:
        assert alice.post("/api/insights", json={}, headers={"Origin": origin}).status_code == 200, origin


def test_bearer_requests_skip_the_origin_check(client):
    token = client.post("/api/auth/register", json={"email": "x@example.com", "password": PW}).json()["session_token"]
    client.cookies.clear()
    r = client.post("/api/insights", json={},
                    headers={"Authorization": f"Bearer {token}", "Origin": "https://evil.example"})
    assert r.status_code == 200


# Digest recipient

def test_the_digest_email_can_only_be_the_account_email(alice):
    assert alice.put("/api/settings", json={"digest_email": "someone.else@example.com"}).status_code == 400
    assert alice.put("/api/settings", json={"digest_email": "Alice@Example.com"}).status_code == 200
    assert alice.put("/api/settings", json={"digest_email": ""}).status_code == 200


def test_a_stored_third_party_digest_email_still_mails_the_account(alice, monkeypatch):
    """Rows saved before the restriction may hold another address: the test
    digest goes to the account email regardless."""
    sent = {}
    alice.post("/api/monitor/topics", json={"name": "Graphs", "keywords": ["graph"], "sources": ["arxiv"]})
    with services.db._cursor() as cur:
        cur.execute("UPDATE users SET digest_email = 'victim@example.com' WHERE email = 'alice@example.com'")
    monkeypatch.setattr(services.monitor, "run_full_scan",
                        lambda **k: (sent.update(k), ([], True, None, []))[1])
    r = alice.post("/api/monitor/test-digest")
    assert r.status_code == 200, r.text
    assert sent["recipient"] == "alice@example.com"


def test_the_scheduled_digest_goes_to_the_account_email():
    from types import SimpleNamespace

    from db.database import User
    from jobs.run_monitor import run
    user = User(id="u1", email="me@example.com", password_hash="x", digest_email="victim@example.com")
    topic = SimpleNamespace(id="t1", name="Graphs", keywords=["graph"], sources=["arxiv"], is_active=True,
                            cadence="daily", last_scanned_at=None)
    sent = {}
    db = SimpleNamespace(list_users_with_active_topics=lambda: [user], list_monitor_topics=lambda uid: [topic],
                         update_topic_scanned_at=lambda tid: None)
    monitor = SimpleNamespace(run_scan_persisted=lambda **k: (sent.update(k), ([], True, None, []))[1])
    assert run(db=db, monitor=monitor) == 1
    assert sent["recipient"] == "me@example.com"
