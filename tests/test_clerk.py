"""Signing in through Clerk (AUTH_PROVIDER=clerk), with tokens signed here instead of by Clerk."""

import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import jwt
import pytest
from conftest import scalar
from cryptography.hazmat.primitives.asymmetric import rsa

import clerk_auth
from config import settings

ISSUER = "https://example.clerk.accounts.dev"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _token(key=KEY, alg="RS256", **claims) -> str:
    now = int(time.time())
    body = {"sub": "user_1", "email": "alice@example.com", "iss": ISSUER, "iat": now, "exp": now + 60, **claims}
    return jwt.encode({k: v for k, v in body.items() if v is not None}, key, algorithm=alg)


@pytest.fixture
def clerk(monkeypatch):
    monkeypatch.setattr(settings, "auth_provider", "clerk")
    monkeypatch.setattr(settings, "clerk_issuer", ISSUER)
    monkeypatch.setattr(settings, "clerk_secret_key", "")
    keys = SimpleNamespace(get_signing_key_from_jwt=lambda _token: SimpleNamespace(key=KEY.public_key()))
    monkeypatch.setattr(clerk_auth, "_client", lambda: keys)


def _me(client, token):
    return client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})


def test_a_new_person_gets_one_account_and_keeps_it(client, clerk):
    first = _me(client, _token())
    assert first.status_code == 200 and first.json()["email"] == "alice@example.com"
    # Clerk's id is what identifies them from now on, even after a change of address.
    assert _me(client, _token(email="new@example.com")).json()["id"] == first.json()["id"]
    assert scalar("SELECT COUNT(*) FROM users") == 1


@pytest.mark.parametrize("address", ["alice@example.com", "Alice@Example.com"])
def test_an_existing_library_is_linked_by_email(client, alice, monkeypatch, request, address):
    before = alice.get("/api/auth/me").json()["id"]
    request.getfixturevalue("clerk")
    assert _me(client, _token(email=address)).json()["id"] == before
    assert scalar("SELECT clerk_user_id FROM users WHERE id = %s", (before,)) == "user_1"


def test_an_unverified_email_never_opens_someone_elses_library(client, alice, request):
    request.getfixturevalue("clerk")
    assert _me(client, _token(sub="attacker", email_verified=False)).status_code == 401
    assert scalar("SELECT clerk_user_id FROM users WHERE email = 'alice@example.com'") is None


@pytest.mark.parametrize("token", [
    lambda: _token(key=OTHER_KEY),
    lambda: _token(exp=int(time.time()) - 120),
    lambda: _token(iss="https://someone-else.clerk.accounts.dev"),
    lambda: _token(exp=None),
    lambda: _token(key="a shared secret long enough for HS256 to accept", alg="HS256"),
    lambda: _token(key=None, alg="none"),
    lambda: _token(sub=None),
    lambda: "not a token",
], ids=["wrong key", "expired", "wrong issuer", "no expiry", "HS256", "unsigned", "no subject", "garbage"])
def test_a_token_clerk_did_not_issue_is_refused(client, clerk, token):
    r = _me(client, token())
    assert r.status_code == 401
    assert scalar("SELECT COUNT(*) FROM users") == 0


def test_the_first_page_load_sends_several_requests_and_makes_one_account(client, clerk):
    token = _token()
    with ThreadPoolExecutor(8) as pool:
        answers = list(pool.map(lambda _: _me(client, token), range(8)))
    assert {r.status_code for r in answers} == {200}
    assert len({r.json()["id"] for r in answers}) == 1


def test_password_sign_up_is_off(client, clerk):
    body = {"email": "bob@example.com", "password": "correct horse battery"}
    assert client.post("/api/auth/register", json=body).status_code == 404
