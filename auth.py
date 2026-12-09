"""
Authentication, sessions, and BYOK key encryption for ScholarLens.

Design (see SECURITY notes):
- Passwords: bcrypt. bcrypt silently caps at 72 bytes, so we truncate to 72
  bytes consistently in BOTH hash and verify (never a surprise mismatch).
- Sessions: opaque 256-bit random token (secrets.token_urlsafe), stored in an
  httpOnly + (prod) Secure + SameSite=Lax cookie. The token is the only thing
  in the cookie; all state lives server-side in the sessions table. A fresh
  token is issued on every login (rotation), and sessions expire after
  settings.session_ttl_days.
- BYOK: tenant Anthropic keys are encrypted at rest with Fernet (symmetric,
  AES-128-CBC + HMAC). The Fernet key comes from FERNET_KEY in the environment
  and is NEVER stored in the DB or returned to the client. Decrypted keys are
  never logged.
"""

import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import bcrypt
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException, Request

from config import settings
from db.database import Database, User

# Single DB handle for auth lookups (shares the app-wide connection pool).
_db = Database()

_BCRYPT_MAX_BYTES = 72

# Pre-computed dummy hash used in constant-time login checks.
# When the email doesn't exist we still run bcrypt so the timing is
# indistinguishable from a wrong-password attempt on a real account.
_DUMMY_HASH = bcrypt.hashpw(b"dummy", bcrypt.gensalt()).decode("utf-8")


# ── Passwords ────────────────────────────────────────────────

def hash_password(password: str) -> str:
    pw = password.encode("utf-8")[:_BCRYPT_MAX_BYTES]
    return bcrypt.hashpw(pw, bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    pw = password.encode("utf-8")[:_BCRYPT_MAX_BYTES]
    try:
        return bcrypt.checkpw(pw, password_hash.encode("utf-8"))
    except (ValueError, TypeError):
        return False


def verify_password_constant_time(password: str, user_hash: str | None) -> bool:
    """Always runs bcrypt regardless of whether a user was found, so unknown
    emails take the same wall-clock time as wrong passwords on real accounts."""
    hash_to_check = user_hash if user_hash is not None else _DUMMY_HASH
    result = verify_password(password, hash_to_check)
    return result and user_hash is not None


# ── BYOK key encryption (Fernet) ─────────────────────────────

def _fernet() -> Fernet:
    key = settings.fernet_key
    if not key:
        # Fail loud server-side; never silently store a plaintext key.
        raise HTTPException(
            status_code=500,
            detail="Server encryption key is not configured.",
        )
    try:
        return Fernet(key.encode("utf-8") if isinstance(key, str) else key)
    except (ValueError, TypeError):
        raise HTTPException(
            status_code=500,
            detail="Server encryption key is invalid.",
        ) from None


def encrypt_api_key(plaintext: str) -> str:
    """Encrypt a tenant Anthropic key for storage. Returns a Fernet token."""
    return _fernet().encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt_api_key(token: str) -> str:
    """Decrypt a stored key. Raises 500 if FERNET_KEY changed since storage."""
    try:
        return _fernet().decrypt(token.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        raise HTTPException(
            status_code=500,
            detail="Stored API key could not be decrypted (server key changed?).",
        ) from None


# ── Sessions ─────────────────────────────────────────────────

def new_session_token() -> str:
    return secrets.token_urlsafe(32)  # 256 bits of entropy


def session_expiry_iso(*, demo: bool = False) -> str:
    ttl = timedelta(hours=settings.demo_session_hours) if demo else timedelta(days=settings.session_ttl_days)
    return (datetime.now(UTC) + ttl).isoformat()


# ── Read-only demo ───────────────────────────────────────────

# What a demo visitor may do besides reading: search (a cent of embedding,
# rate limited per visitor), the graph (forced read-only) and the insight
# feed (a DB read), and signing out. Everything else that writes or spends
# model tokens is refused.
_DEMO_WRITES_ALLOWED = {"/api/search", "/api/graph", "/api/insights", "/api/auth/logout"}
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

DEMO_READ_ONLY = ("This is the read-only demo library. Create a free account "
                  "to upload and analyze your own papers.")


def is_demo_user(user: User | None) -> bool:
    return bool(user and settings.demo_email and user.email == settings.demo_email)


def _enforce_demo_read_only(request: Request, user: User) -> None:
    if (is_demo_user(user) and request.method not in _SAFE_METHODS
            and request.url.path not in _DEMO_WRITES_ALLOWED):
        raise HTTPException(status_code=403, detail=DEMO_READ_ONLY)


def _is_expired(expires_at: str) -> bool:
    try:
        return datetime.fromisoformat(expires_at) < datetime.now(UTC)
    except ValueError:
        return True  # unparseable -> treat as expired (fail closed)


# ── FastAPI dependency ───────────────────────────────────────

def session_token_from_request(request: Request) -> str | None:
    """The opaque session token: the httpOnly cookie (same-origin), else an
    Authorization: Bearer header (cross-origin, where third-party cookies are
    blocked — Chrome 2024+)."""
    token = request.cookies.get(settings.session_cookie_name)
    if token:
        return token
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header[7:].strip() or None
    return None


def _enforce_cookie_origin(request: Request) -> None:
    """CSRF guard for the session cookie. A write (POST/PUT/PATCH/DELETE)
    authenticated only by the cookie must come from an origin CORS allows; a
    browser always sends Origin on such requests, so another site's form or
    fetch is refused. A Bearer header can't be set cross-site without passing
    CORS, so those requests skip the check, as do non-browser clients that send
    neither Origin nor Referer."""
    if request.method in _SAFE_METHODS:
        return
    if request.headers.get("Authorization", "").startswith("Bearer "):
        return
    if not request.cookies.get(settings.session_cookie_name):
        return
    origin = request.headers.get("origin")
    if origin is None:
        referer = request.headers.get("referer")
        if not referer:
            return
        parts = urlsplit(referer)
        origin = f"{parts.scheme}://{parts.netloc}"
    if origin.rstrip("/") not in settings.allowed_origins:
        raise HTTPException(status_code=403, detail="Cross-site request refused.")


def get_current_user(request: Request) -> User:
    """Resolve the logged-in user from the session cookie or Authorization
    header, or raise 401.

    Checks in order:
      1. httpOnly session cookie (local dev, same-origin)
      2. Authorization: Bearer <token> header (cross-origin production)

    Use as: `user: User = Depends(get_current_user)`."""
    # Delegate to Clerk when configured. Kept as a lazy import so PyJWT/Clerk
    # code never loads in the default password deployment.
    if settings.auth_provider == "clerk":
        from clerk_auth import get_current_user_clerk
        user = get_current_user_clerk(request)
        request.state.user = user  # lets the rate limiter key by user
        return user

    token = session_token_from_request(request)
    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")
    _enforce_cookie_origin(request)

    found = _db.get_session_user(token)
    if not found:
        raise HTTPException(status_code=401, detail="Invalid session")
    expires_at, user = found

    if _is_expired(expires_at):
        _db.delete_session(token)  # clean up the dead row
        raise HTTPException(status_code=401, detail="Session expired")

    _enforce_demo_read_only(request, user)

    # Per-endpoint rate limits run after dependencies resolve, so setting this
    # here makes them key on the account instead of the (shared) client IP.
    request.state.user = user
    return user


def resolve_user_api_key(user: User) -> str:
    """The Anthropic key to use for this user's LLM calls: their own decrypted
    BYOK key if set, otherwise the server's env key (so the owner can use the
    app without configuring BYOK). Wired into the agents in the scoping phase."""
    if user.api_key_encrypted:
        return decrypt_api_key(user.api_key_encrypted)
    return settings.anthropic_api_key


def user_has_own_key(user: User) -> bool:
    """True if the user has stored their own BYOK key (so they're uncapped and
    may run any allowed model)."""
    return bool(user.api_key_encrypted)


def model_tier(model_string: str) -> str:
    """'haiku' | 'sonnet' | 'opus' | 'unknown' for an allowlisted model."""
    info = settings.ALLOWED_MODELS.get(model_string)
    return info["tier"] if info else "unknown"


def resolve_user_model(user: User) -> str:
    """The model to actually use for this user's calls, enforcing the free-tier
    ceiling server-side (defense in depth — the client can't override it):

      • own key (BYOK): their chosen model, if allowlisted; else the default.
      • server key:     Haiku and Sonnet are allowed (Sonnet is metered by the
                        caller); Opus is never run on the server key, so an Opus
                        selection is floored to the Haiku default.
    """
    chosen = user.model if user.model in settings.ALLOWED_MODELS else settings.anthropic_model
    if user_has_own_key(user):
        return chosen
    if model_tier(chosen) == "opus":
        return settings.anthropic_model
    return chosen
