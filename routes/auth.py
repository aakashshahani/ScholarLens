"""Accounts, sessions, the demo login and settings."""

import re
import time

import psycopg2
import psycopg2.errors
import psycopg2.pool
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import EmailStr, Field, field_validator

import auth as authlib
from config import settings
from db.clean_text import Body
from db.database import User
from server import services

router = APIRouter()


# ── Auth & Settings (BYOK) ───────────────────────────────────

class RegisterRequest(Body):
    email: EmailStr
    password: str = Field(..., min_length=8, max_length=200)


class LoginRequest(Body):
    email: EmailStr
    password: str = Field(..., min_length=1, max_length=200)


class SettingsUpdateRequest(Body):
    # All optional — only provided fields change. For api_key and digest_email,
    # an empty string "" means "clear it"; omitting the field means "leave it".
    model: str | None = Field(None, max_length=80)
    digest_email: str | None = Field(None, max_length=320)
    library_name: str | None = Field(None, max_length=120)
    api_key: str | None = Field(None, max_length=200)

    @field_validator("digest_email")
    @classmethod
    def _valid_digest_email(cls, v):
        # Allow None / "" (clears the digest); otherwise require a valid shape.
        # Server-side check so a crafted request can't store garbage the daily
        # job would then try to send to.
        if v is None or v.strip() == "":
            return v
        if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", v.strip()):
            raise ValueError("Invalid email address")
        return v


class TestKeyRequest(Body):
    # If omitted, the stored key is tested instead.
    api_key: str | None = Field(None, max_length=200)


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=settings.session_cookie_name,
        value=token,
        httponly=True,                      # JS can't read it
        secure=settings.cookie_secure,      # https-only in prod (env-toggled)
        samesite=settings.cookie_samesite,  # "lax" — blocks cross-site CSRF
        max_age=settings.session_ttl_days * 24 * 3600,
        path="/",
    )


def _public_user(user: User) -> dict:
    """User shape safe to return to the client — never the password hash or
    the encrypted/decrypted API key. has_api_key is a boolean only."""
    return {
        "id": user.id,
        "email": user.email,
        "model": user.model,
        "digest_email": user.digest_email,
        "library_name": user.library_name,
        "has_api_key": bool(user.api_key_encrypted),
        "free_actions_used": user.free_actions_used,
        "free_action_limit": settings.free_action_limit,
        "free_sonnet_used": user.free_sonnet_used,
        "free_sonnet_limit": settings.free_sonnet_limit,
        "is_demo": authlib.is_demo_user(user),
    }


def _require_password_auth():
    """Password register/login only exist in password mode. Under Clerk they
    would mint sessions the Clerk dependency never accepts, and an unverified
    password row would be adopted by Clerk's link-by-email step."""
    if settings.auth_provider == "clerk":
        raise HTTPException(status_code=404, detail="Not found")


@router.post("/api/auth/register", dependencies=[Depends(_require_password_auth)])
@services.limiter.limit(settings.rl_register)
def register(request: Request, response: Response, req: RegisterRequest):
    email = req.email.lower().strip()
    if email == settings.demo_email or services.db.get_user_by_email(email):
        raise HTTPException(status_code=409, detail="Unable to register with this email.")
    try:
        user = services.db.create_user(email, authlib.hash_password(req.password))
    except psycopg2.errors.UniqueViolation:
        # Lost a race with a concurrent registration for the same email.
        raise HTTPException(status_code=409, detail="Unable to register with this email.") from None
    # The very first account adopts any pre-auth (unowned) papers, so existing
    # test data isn't stranded once scoping turns on. Fires exactly once.
    if services.db.count_users() == 1:
        services.db.adopt_orphan_papers(user.id)
    token = authlib.new_session_token()
    services.db.create_session(user.id, token, authlib.session_expiry_iso())
    _set_session_cookie(response, token)
    return {**_public_user(user), "session_token": token}


@router.post("/api/auth/login", dependencies=[Depends(_require_password_auth)])
@services.limiter.limit(settings.rl_login)
def login(request: Request, response: Response, req: LoginRequest):
    email = req.email.lower().strip()
    user = services.db.get_user_by_email(email)
    # Always run bcrypt even when the email is unknown — same wall-clock time
    # as a wrong-password attempt, so timing can't distinguish the two cases.
    if not authlib.verify_password_constant_time(req.password, user.password_hash if user else None):
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    token = authlib.new_session_token()  # fresh token on every login (rotation)
    services.db.create_session(user.id, token, authlib.session_expiry_iso())
    _set_session_cookie(response, token)
    return {**_public_user(user), "session_token": token}


demo_available_cache: dict[str, float | bool] = {"value": False, "checked": 0.0}


@router.get("/api/auth/demo")
@services.limiter.exempt
def demo_available():
    """Whether this server has a demo library, so the sign-in page only offers
    the button when it will work. Cached for a minute: the landing page asks
    on every visit and the answer almost never changes."""
    now = time.time()
    if now - float(demo_available_cache["checked"]) > 60:
        exists = (settings.auth_provider != "clerk" and bool(settings.demo_email)
                  and services.db.get_user_by_email(settings.demo_email) is not None)
        demo_available_cache.update(value=exists, checked=now)
    return {"available": bool(demo_available_cache["value"])}


@router.post("/api/auth/demo", dependencies=[Depends(_require_password_auth)])
@services.limiter.limit(settings.rl_demo)
def demo_login(request: Request, response: Response):
    """Sign the visitor into the shared, read-only demo library. Each visitor
    gets their own short-lived session; the account itself has an unusable
    password, so this is the only way in."""
    user = services.db.get_user_by_email(settings.demo_email) if settings.demo_email else None
    if not user:
        raise HTTPException(status_code=404, detail="The demo library isn't set up on this server.")
    token = authlib.new_session_token()
    services.db.create_session(user.id, token, authlib.session_expiry_iso(demo=True))
    _set_session_cookie(response, token)
    return {**_public_user(user), "session_token": token}


@router.post("/api/auth/logout")
def logout(request: Request, response: Response):
    # Cookie or Bearer header: the frontend sends the token as a header on
    # cross-origin deploys, and that session must be revoked too.
    token = authlib.session_token_from_request(request)
    if token:
        services.db.delete_session(token)
    response.delete_cookie(settings.session_cookie_name, path="/")
    return {"status": "logged_out"}


@router.post("/api/auth/logout-all")
def logout_all(response: Response, user: User = Depends(authlib.get_current_user)):
    """Invalidate every session for this user (e.g. after a suspected leak)."""
    services.db.delete_sessions_for_user(user.id)
    response.delete_cookie(settings.session_cookie_name, path="/")
    return {"status": "all_sessions_revoked"}


@router.get("/api/auth/me")
def auth_me(user: User = Depends(authlib.get_current_user)):
    return _public_user(user)


@router.get("/api/settings")
def get_settings(user: User = Depends(authlib.get_current_user)):
    data = _public_user(user)
    # Show only a masked placeholder when a key is stored — never decrypt for
    # display, so the plaintext key is never sent back to the client. Use a
    # Unicode escape for the bullet so an editor can't mangle it into mojibake.
    data["api_key_masked"] = "•" * 12 if user.api_key_encrypted else None
    data["allowed_models"] = [
        {"id": mid, "label": info["label"], "tier": info["tier"]}
        for mid, info in settings.ALLOWED_MODELS.items()
    ]
    return data


@router.put("/api/settings")
def update_settings(req: SettingsUpdateRequest, user: User = Depends(authlib.get_current_user)):
    updates: dict = {}
    if req.model is not None:
        if req.model not in settings.ALLOWED_MODELS:
            raise HTTPException(status_code=400, detail="Unknown model.")
        updates["model"] = req.model
    if req.library_name is not None:
        updates["library_name"] = req.library_name.strip() or "My Library"
    if req.digest_email is not None:
        digest = req.digest_email.strip()
        if digest and digest.lower() != user.email.lower():
            raise HTTPException(status_code=400,
                                detail="Digests can only go to your account email for now.")
        updates["digest_email"] = digest or None
    if req.api_key is not None:
        key = req.api_key.strip()
        updates["api_key_encrypted"] = authlib.encrypt_api_key(key) if key else None

    services.db.update_user_settings(user.id, **updates)
    refreshed = services.db.get_user_by_id(user.id)
    return _public_user(refreshed)


@router.post("/api/settings/test-key")
@services.limiter.limit(settings.rl_test_key)
def test_api_key(request: Request, req: TestKeyRequest, user: User = Depends(authlib.get_current_user)):
    """Validate an Anthropic key WITHOUT spending tokens: models.list() is an
    auth check, not an inference call. Never echoes the key back."""
    key = (req.api_key or "").strip()
    if not key:
        if not user.api_key_encrypted:
            raise HTTPException(status_code=400, detail="No API key provided or stored.")
        key = authlib.decrypt_api_key(user.api_key_encrypted)
    try:
        from anthropic import Anthropic
        Anthropic(api_key=key, timeout=15).models.list(limit=1)
        return {"valid": True}
    except Exception:
        # Don't leak the upstream error verbatim.
        return {"valid": False, "error": "Key was rejected by Anthropic."}
