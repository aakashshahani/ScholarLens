"""
ScholarLens API — FastAPI Backend

Exposes all agent functionality as REST endpoints.
The existing agent code stays exactly the same.
This is just a thin API layer on top.

Run: uvicorn api:app --reload --port 8000
"""

import logging
import sys
from pathlib import Path

# Ensure project root is on path
sys.path.insert(0, str(Path(__file__).resolve().parent))

import json
import os
import re
import secrets
import threading
import time
import uuid
from collections.abc import Callable
from typing import Annotated, NamedTuple

import anyio
import psycopg2
import psycopg2.errors
from anthropic import APIError
from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    File,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import EmailStr, Field, field_validator
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from slowapi.util import get_remote_address

import auth as authlib
from agents import (
    ContradictionAgent,
    HypothesisAgent,
    MonitoringAgent,
    MonitorTopic,
    PaperImporter,
    PDFAnalysisAgent,
)
from agents.monitoring_agent import email_problem
from agents.paper_import import ImportResult
from config import UPLOAD_DIR, settings
from db import Database, Paper
from db.clean_text import Body
from db.database import User
from db.job_store import DifferentRequestRunning, JobStore
from routes import library as library_routes
from utils.evidence_strength import evidence_gap, score_claim
from utils.llm import LLMBudgetExceeded, LLMBudgetUnavailable, PaidApisPaused, paid_apis_on, require_paid_apis
from utils.llm import daily_budget_usd as llm_daily_budget_usd
from utils.log import configure as configure_logging
from utils.log import request_id
from utils.pdf_parser import PDFRejected, check_pdf_bytes

configure_logging()
log = logging.getLogger(__name__)

# ── App Setup ────────────────────────────────────────────────

_is_prod = os.getenv("ENV", "production").lower() == "production"
app = FastAPI(
    title="ScholarLens API",
    description="Research intelligence platform — agentic paper analysis, "
                "cross-paper contradiction detection, and hypothesis generation.",
    version="1.0.0",
    # Docs disabled in production by default. Set ENV=development locally.
    docs_url=None if _is_prod else "/api/docs",
    redoc_url=None if _is_prod else "/api/redoc",
)

# ── Rate limiting ────────────────────────────────────────────
# Per-IP, keyed on the remote address. Storage is in-memory by default
# (correct for a single instance); set RATE_LIMIT_STORAGE_URI=redis://...
# in settings to share counters across instances. The global default is a
# coarse backstop — the meaningful limits are per-endpoint decorators below.
def _rate_key(request: Request) -> str:
    """Use authenticated user ID as the rate-limit key when available,
    falling back to IP for unauthenticated endpoints (login, register).
    This prevents users behind shared NAT from consuming each other's quota."""
    user = getattr(request.state, "user", None)
    # Every demo visitor shares one account, so keying them by it would let
    # one visitor use up everyone's quota: they're limited per IP instead.
    if user and hasattr(user, "id") and not authlib.is_demo_user(user):
        return f"user:{user.id}"
    return _client_ip(request)


def _client_ip(request: Request) -> str:
    header = settings.client_ip_header
    return (header and request.headers.get(header)) or get_remote_address(request)


limiter = Limiter(
    key_func=_rate_key,
    default_limits=[settings.rl_default],
    storage_uri=settings.rate_limit_storage_uri,
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Middleware order note: add_middleware prepends, so the LAST added runs
# outermost. SlowAPI is added first and CORS last, so CORS wraps SlowAPI and
# preflight OPTIONS requests get CORS headers without being rate-limited.
app.add_middleware(SlowAPIMiddleware)


class _BodyTooLarge(Exception):
    """Raised into the app when a body passes the cap, to stop it reading."""


class _ServerErrors:
    """A crash answers 500 with a clean message and the request's id, and logs the traceback.

    Innermost on purpose. An `exception_handler(Exception)` runs outside CORS, so the browser
    hides its answer and the person sees "failed to fetch" instead of the message."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        started = False

        async def watched_send(message):
            nonlocal started
            started = True
            await send(message)

        try:
            await self.app(scope, receive, watched_send)
        except _BodyTooLarge:
            raise
        except Exception:
            if scope["type"] != "http" or started:
                raise
            log.exception("unhandled error in %s %s", scope["method"], _route_of(scope))
            await JSONResponse(status_code=500, content={
                "detail": "Something went wrong on the server. If it keeps happening, report it "
                          f"with this code: {request_id.get()}"})(scope, receive, send)


def _route_of(scope) -> str:
    """The route's pattern, not the address: an address can hold a shared report's secret."""
    return getattr(scope.get("route"), "path", None) or "(no such route)"


app.add_middleware(_ServerErrors)

# Request body caps, checked on Content-Length before Starlette spools a
# multipart body to disk, and counted as the bytes arrive (a chunked request
# declares no length). Uploads get their file cap (25 MB by default, 20 of
# them for a batch) plus room for multipart framing; everything else is JSON.
MAX_BATCH_FILES = 20
_MULTIPART_OVERHEAD = 1024 * 1024
_MAX_JSON_BODY = 5 * 1024 * 1024
MAX_SCOPE_IDS = 1000


def _body_limit(path: str) -> int:
    if path == "/api/papers/upload":
        return settings.max_upload_bytes + _MULTIPART_OVERHEAD
    if path == "/api/papers/upload-batch":
        return MAX_BATCH_FILES * settings.max_upload_bytes + _MULTIPART_OVERHEAD
    return _MAX_JSON_BODY


class _BodySizeLimit:
    """413 for a body over the path's cap, by its declared Content-Length or, if
    that is missing or wrong, by the bytes received. Pure ASGI, added inside
    CORS so the browser can read the 413."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # No id or search contains a NUL character, and the database refuses one.
        if "\x00" in scope.get("path", "") or b"%00" in scope.get("query_string", b""):
            await JSONResponse(status_code=400, content={"detail": "Invalid character in the address."})(
                scope, receive, send)
            return
        limit = _body_limit(scope.get("path", ""))
        refusal = JSONResponse(status_code=413, content={
            "detail": f"Request body too large (limit {limit // (1024 * 1024)} MB)."})
        declared = dict(scope.get("headers") or []).get(b"content-length")
        try:
            too_big = declared is not None and int(declared) > limit
        except ValueError:
            too_big = True
        if too_big:
            await refusal(scope, receive, send)
            return

        received = 0
        exceeded = started = False

        async def counted_receive():
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    exceeded = True
                    raise _BodyTooLarge
            return message

        async def guarded_send(message):
            nonlocal started
            # The framework turns our exception into its own 400; hold that back.
            if exceeded and not started:
                return
            started = True
            await send(message)

        try:
            await self.app(scope, counted_receive, guarded_send)
        except Exception:
            if not exceeded:
                raise
        if exceeded and not started:
            await refusal(scope, receive, send)


app.add_middleware(_BodySizeLimit)

# Allowed origins: localhost for dev, plus the deployed frontend(s) from
# FRONTEND_ORIGIN (see settings.allowed_origins). allow_credentials=True forbids
# the "*" wildcard, so origins stay explicit.
_allowed_origins = settings.allowed_origins

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _log_and_security_headers(request: Request, call_next):
    request_id.set(uuid.uuid4().hex[:12])
    started = time.perf_counter()
    response = await call_next(request)
    route = _route_of(request.scope)
    # Probes arrive every few seconds; a healthy one isn't news.
    if response.status_code >= 400 or route not in ("/health", "/api/ready"):
        log.log(logging.WARNING if response.status_code >= 500 else logging.INFO, "%s %s %d %.0fms",
                request.method, route, response.status_code, (time.perf_counter() - started) * 1000)
    response.headers["X-Request-ID"] = request_id.get()
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if settings.cookie_secure:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


# ── Generic error handler ────────────────────────────────────
# Anything not handled here ends in _ServerErrors above.
@app.exception_handler(LLMBudgetExceeded)
async def _llm_budget_handler(request: Request, exc: LLMBudgetExceeded):
    if isinstance(exc, PaidApisPaused):
        return JSONResponse(status_code=503, content={
            "detail": "New AI analysis is paused on this site for now. Everything already in your "
                      "library can still be read."})
    if isinstance(exc, LLMBudgetUnavailable):
        return JSONResponse(status_code=503, content={
            "detail": "The shared AI key is paused because today's budget can't be checked. "
                      "Add your own Anthropic key in Settings, or try again in a few minutes."})
    # The shared server key has hit today's spending cap. Say so plainly:
    # a user with their own key is unaffected and can keep working.
    return JSONResponse(status_code=503, content={
        "detail": "The shared AI budget for today is used up. Add your own Anthropic key "
                  "in Settings to keep going, or try again tomorrow."})


@app.exception_handler(psycopg2.OperationalError)
@app.exception_handler(psycopg2.InterfaceError)
@app.exception_handler(psycopg2.pool.PoolError)
async def _database_away(request: Request, exc: psycopg2.Error):
    log.error("database not answering: %s", exc)
    return JSONResponse(status_code=503, headers={"Retry-After": "30"}, content={
        "detail": "The database isn't answering right now. Try again in a minute."})


@app.exception_handler(RequestValidationError)
async def _invalid_request(request: Request, exc: RequestValidationError):
    """What was wrong and where. FastAPI's own answer repeats the input: that sends a mistyped
    password back, and crashes on a number JSON can't hold (NaN)."""
    return JSONResponse(status_code=422, content={"detail": [
        {"type": e["type"], "loc": e["loc"], "msg": e["msg"]} for e in exc.errors()]})


# ── Admin gate ───────────────────────────────────────────────
# Guards expensive maintenance endpoints. When ADMIN_TOKEN is unset the gate
# fails closed (403) — so these are dead in prod unless deliberately enabled.
def require_admin(x_admin_token: str | None = Header(default=None)):
    expected = settings.admin_token
    if not expected or not x_admin_token or not secrets.compare_digest(x_admin_token, expected):
        raise HTTPException(status_code=403, detail="Admin access required")
    return True


# ── Upload helpers ───────────────────────────────────────────
def _safe_display_name(name: str | None) -> str:
    """Sanitize a client-supplied filename for DISPLAY/storage only — never for
    the on-disk path. Strips any directory components and disallowed chars."""
    if not name:
        return "upload.pdf"
    base = os.path.basename(name.replace("\\", "/"))
    base = re.sub(r"[^A-Za-z0-9._ -]", "_", base).strip()
    base = base[:120]
    return base or "upload.pdf"

# ── Services (initialized once at startup) ───────────────────

if settings.local_run_on_remote_database:
    log.warning("This looks like a local run (COOKIE_SECURE=false), but DATABASE_URL is a remote "
                "database. Every change made here is made there. See docker-compose.dev.yml.")
db = Database()
agent = PDFAnalysisAgent()
contradiction_agent = ContradictionAgent()
hypothesis_agent = HypothesisAgent()
importer = PaperImporter()
monitor = MonitoringAgent()


# ── Scheduled monitoring job ──────────────────────────────────────────────────
# In-process fallback for single-dyno deploys. It runs exactly the same code as
# the standalone `python -m jobs.run_monitor` worker (cadence-aware, persists
# per topic, emails a digest when one is configured) so the two can't drift.
# APScheduler state is in-memory: a missed daily scan after a restart is fine.

def _run_scheduled_monitor():
    """Background job: scan due topics for every user with active topics."""
    log.info("[scheduler] Starting daily monitor scan...")
    try:
        from jobs.run_monitor import run as run_monitor_worker
        run_monitor_worker(db=db, monitor=monitor)
    except Exception as e:
        log.warning(f"[scheduler] Job failed: {e}")


# The in-process scheduler runs the scan inside the web dyno. On the free tier
# that competes with request handling for 512MB and was a source of OOM kills.
# Set ENABLE_INPROCESS_MONITOR=false and run `python -m jobs.run_monitor` as a
# separate Render Cron Job instead — the recommended production setup. Session
# cleanup is cheap and stays in-process regardless.
_inprocess_monitor = os.getenv("ENABLE_INPROCESS_MONITOR", "true").strip().lower() in {"1", "true", "yes", "on"}

try:
    from apscheduler.schedulers.background import BackgroundScheduler
    _scheduler = BackgroundScheduler(timezone="UTC")
    # MONITOR_HOUR and MONITOR_MINUTE are UTC. Default 9:00 UTC (5am ET / 2am PT /
    # 10am London) — a reasonable wake-up time for global researchers.
    # Set MONITOR_HOUR=6 in Render env to revert to original behavior.
    _monitor_hour = int(os.getenv("MONITOR_HOUR", "9"))
    _monitor_minute = int(os.getenv("MONITOR_MINUTE", "0"))
    if _inprocess_monitor:
        _scheduler.add_job(_run_scheduled_monitor, "cron",
                           hour=_monitor_hour, minute=_monitor_minute,
                           id="daily_monitor", replace_existing=True)
    def _cleanup_sessions():
        """Delete expired sessions + stale jobs nightly."""
        try:
            purged = _job_store.purge()
            if purged:
                log.info(f"[scheduler] Purged {purged} old jobs")
            deleted = db.delete_expired_sessions()
            if deleted:
                log.info(f"[scheduler] Cleaned up {deleted} expired sessions")
        except Exception as e:
            log.warning(f"[scheduler] Session cleanup failed: {e}")

    _scheduler.add_job(_cleanup_sessions, "cron", hour=3, minute=0,
                       id="session_cleanup", replace_existing=True)
    _scheduler.start()
    if _inprocess_monitor:
        log.info(f"[scheduler] In-process daily monitor scheduled ({_monitor_hour:02d}:{_monitor_minute:02d} UTC)")
    else:
        log.info("[scheduler] In-process monitor disabled — expecting `jobs.run_monitor` cron worker")
    log.info("[scheduler] Nightly session cleanup scheduled (03:00 UTC)")
except ImportError:
    log.info("[scheduler] apscheduler not installed — scheduled monitoring disabled")
    _scheduler = None


# ── Insight feed cache ───────────────────────────────────────
# Simple in-process TTL cache — no new DB table needed.
# The feed is pure DB reads so it's cheap to recompute, but repeated
# page loads from the frontend shouldn't re-run the same queries on
# every request. Cache holds the last assembled result and its timestamp.
# Invalidated explicitly whenever a paper is added or deleted.

import time as _time

_INSIGHT_CACHE_TTL = 2 * 60 * 60  # 2 hours in seconds

# Per-user insight cache: user_id -> {"payload": list, "ts": float}. Keyed by
# user so one account's feed is never served to another.
_insight_cache: dict[str, dict] = {}


def _invalidate_library_caches():
    """Call this any time a library changes (papers added/removed, new
    relationships) so the insight feed and cached answers reflect it
    immediately. Clears every user's entries (cheap to rebuild)."""
    _insight_cache.clear()
    with _ask_lock:
        _ask_cache.clear()


# ── Request/Response Models ──────────────────────────────────

class SearchRequest(Body):
    query: str = Field(..., min_length=1, max_length=settings.max_query_len)
    n_results: int = Field(10, ge=1, le=50)
    paper_id: str | None = None


class _ChatMessage(Body):
    role: str = Field(..., pattern="^(user|assistant)$")
    content: str = Field(..., min_length=1, max_length=settings.max_query_len)


class AskRequest(Body):
    question: str = Field(..., min_length=1, max_length=settings.max_query_len)
    paper_id: str | None = None
    history: list[_ChatMessage] | None = Field(None, max_length=20)


class ContradictionRequest(Body):
    paper_ids: list[str] | None = Field(None, max_length=MAX_SCOPE_IDS)
    similarity_threshold: float = Field(0.5, ge=0.0, le=1.0)
    max_pairs: int = Field(50, ge=1, le=120)


class HypothesisRequest(Body):
    research_question: str | None = Field(None, max_length=settings.max_query_len)
    paper_ids: list[str] | None = Field(None, max_length=MAX_SCOPE_IDS)
    num_hypotheses: int = Field(5, ge=1, le=10)
    # Pass refresh=true to bypass the output cache and force regeneration.
    # Useful when you've added papers or run a new contradiction scan and
    # want hypotheses that reflect the updated conflict set immediately
    # (the cache would normally auto-invalidate via the watermark, but
    # explicit refresh is available as an escape hatch).
    refresh: bool = False


class ImportSearchRequest(Body):
    query: str = Field(..., min_length=1, max_length=500)
    sources: list[str] = ["arxiv", "semantic_scholar"]
    max_per_source: int = Field(5, ge=1, le=20)


_Keyword = Annotated[str, Field(min_length=1, max_length=200)]
_AuthorName = Annotated[str, Field(min_length=1, max_length=300)]

_ALLOWED_SOURCES = {"semantic_scholar", "openalex", "arxiv"}


class ImportAddRequest(Body):
    title: str = Field(..., min_length=1, max_length=1000)
    authors: list[_AuthorName] = Field(..., max_length=50)
    abstract: str = Field(..., max_length=10_000)
    year: int | None = Field(None, ge=1000, le=2100)
    source: str = Field(..., max_length=50)
    source_id: str = Field(..., max_length=200)
    doi: str | None = Field(None, max_length=200)
    pdf_url: str | None = Field(None, max_length=2000)
    url: str = Field(..., max_length=2000)

    @field_validator("source")
    @classmethod
    def _known_source(cls, v):
        if v not in _ALLOWED_SOURCES:
            raise ValueError(f"Unknown source: {v}")
        return v

    @field_validator("pdf_url", "url", mode="before")
    @classmethod
    def _safe_url(cls, v):
        if v is None:
            return v
        from urllib.parse import urlparse
        parsed = urlparse(str(v))
        if parsed.scheme not in ("http", "https"):
            raise ValueError("URL must use http or https")
        return v


class ImportLookupRequest(Body):
    identifier: str = Field(..., min_length=1, max_length=500)


class _MonitorTopicInput(Body):
    name: str = Field(..., min_length=1, max_length=120)
    keywords: list[_Keyword] = Field(..., min_length=1, max_length=10)
    sources: list[str] = Field(default=["semantic_scholar", "openalex", "arxiv"], max_length=3)

    @field_validator("sources", mode="before")
    @classmethod
    def _valid_sources(cls, v):
        bad = [s for s in (v or []) if s not in _ALLOWED_SOURCES]
        if bad:
            raise ValueError(f"Unknown sources: {bad}")
        return v


class MonitorRequest(Body):
    topics: list[_MonitorTopicInput] = Field(..., min_length=1, max_length=10)
    email: str | None = Field(None, max_length=320)
    relevance_threshold: float = Field(0.5, ge=0.0, le=1.0)
    max_per_source: int = Field(5, ge=1, le=20)


class MonitorTopicRequest(Body):
    name: str = Field(..., min_length=1, max_length=120)
    keywords: list[_Keyword] = Field(..., min_length=1, max_length=10)
    sources: list[str] = Field(
        default=["semantic_scholar", "openalex", "arxiv"],
        max_length=3,
    )
    cadence: str = Field("daily", pattern="^(daily|weekly|paused)$")

    @field_validator("sources", mode="before")
    @classmethod
    def _valid_sources(cls, v):
        bad = [s for s in (v or []) if s not in _ALLOWED_SOURCES]
        if bad:
            raise ValueError(f"Unknown sources: {bad}")
        return v


# ── Background task helper ───────────────────────────────────

# Slow work (AI calls, reading PDFs) has its own threads. In the shared ones, 40 slow jobs held
# every thread and nobody could even open their library.
_JOB_THREADS = anyio.CapacityLimiter(16)


async def _in_job_thread(fn, *args):
    return await anyio.to_thread.run_sync(fn, *args, limiter=_JOB_THREADS)


def _reanalyze_bg(job_id: str, paper_id: str, api_key: str | None, model: str):
    try:
        _analyze_paper_bg(paper_id, api_key, model, True)
    finally:
        _finish_job(job_id, None)


def _analyze_paper_bg(paper_id: str, api_key: str | None = None, model: str | None = None,
                      force: bool = False):
    """Background task for paper analysis. Runs on the caller's BYOK key when
    provided, else the server key; `model` is the resolved, tier-capped model.
    force=True regenerates every analysis (and re-embeds if the paper has no
    vectors) — what the Re-analyze button promises."""
    _analysis_failed.pop(paper_id, None)
    try:
        results = agent.analyze_paper(paper_id, api_key=api_key, model=model, force=force)
        errors = [r for r in results if r.get("status") == "error"]
        if not results:
            _record_analysis_failure(paper_id, "This paper has no extractable text to analyse.")
        elif errors:
            _record_analysis_failure(paper_id, f"{len(errors)} of {len(results)} analyses failed. "
                                               "Try Re-analyze.")
    except Exception as e:
        log.warning(f"Background analysis failed for {paper_id}: {e}")
        _record_analysis_failure(paper_id, "Analysis failed. Try Re-analyze.")
    finally:
        # New analyses (or none) change what the insight feed and Ask see.
        _invalidate_library_caches()


# paper_id -> why its last background analysis did not finish, so the status
# endpoint can say "failed" instead of leaving the UI polling until it times out.
# In memory and bounded: after a restart the UI falls back to its timeout.
_analysis_failed: dict[str, str] = {}
_ANALYSIS_FAILED_MAX = 1000


def _record_analysis_failure(paper_id: str, message: str) -> None:
    if len(_analysis_failed) >= _ANALYSIS_FAILED_MAX:
        _analysis_failed.pop(next(iter(_analysis_failed)), None)
    _analysis_failed[paper_id] = message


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


def _resolve_model_and_meter(user: User) -> str:
    """Resolve the model for this request and enforce the free-tier limits on
    the SERVER key (BYOK is uncapped):
      • a total of free_action_limit actions (Haiku + Sonnet combined), then 402
      • of those, at most free_sonnet_limit may be Sonnet, then 402 (Haiku stays
        available until the total is reached)
    The 402 is raised BEFORE any LLM call, so hitting a limit costs no tokens.
    Opus on the server key was already floored to Haiku by resolve_user_model."""
    # Checked for users with their own Claude key too: these actions also embed text with
    # the server's Voyage key, and would fail halfway after spending the user's money.
    require_paid_apis()
    model = authlib.resolve_user_model(user)
    if authlib.user_has_own_key(user):
        return model
    is_sonnet = authlib.model_tier(model) == "sonnet"
    if db.try_consume_free_action(user.id, is_sonnet,
                                  settings.free_action_limit, settings.free_sonnet_limit):
        return model
    # Refused: re-read the counters to say which limit was hit.
    fresh = db.get_user_by_id(user.id) or user
    if fresh.free_actions_used >= settings.free_action_limit:
        raise HTTPException(
            status_code=402,
            detail=(f"Free limit reached ({settings.free_action_limit} actions). "
                    "Add your own Anthropic API key in Settings to keep going."),
        )
    raise HTTPException(
        status_code=402,
        detail=(f"Free Sonnet limit reached ({settings.free_sonnet_limit}). "
                "Add your own Anthropic API key for more -- Haiku stays available."),
    )


def _require_owned_paper(paper_id: str, user: User) -> Paper:
    """Fetch a paper and enforce ownership. Returns 404 (not 403) on a missing
    paper OR one owned by someone else, so the API never reveals that a given
    paper id exists in another user's library."""
    paper = db.get_paper(paper_id)
    if not paper or paper.user_id != user.id:
        raise HTTPException(status_code=404, detail="Paper not found")
    return paper


def _owned_ids(user: User) -> list[str]:
    return db.list_paper_ids_for_user(user.id)


def _scope_ids(user: User, requested: list[str] | None) -> list[str]:
    """Effective paper scope for an aggregate request: the user's papers,
    narrowed to any requested subset. Empty means 'nothing accessible' — and
    callers MUST short-circuit on empty rather than pass it down, since the
    agents treat a falsy paper_ids as 'the whole library'."""
    owned = _owned_ids(user)
    if not requested:
        return owned
    owned_set = set(owned)
    return [pid for pid in requested if pid in owned_set]


def _require_password_auth():
    """Password register/login only exist in password mode. Under Clerk they
    would mint sessions the Clerk dependency never accepts, and an unverified
    password row would be adopted by Clerk's link-by-email step."""
    if settings.auth_provider == "clerk":
        raise HTTPException(status_code=404, detail="Not found")


@app.post("/api/auth/register", dependencies=[Depends(_require_password_auth)])
@limiter.limit(settings.rl_register)
def register(request: Request, response: Response, req: RegisterRequest):
    email = req.email.lower().strip()
    if email == settings.demo_email or db.get_user_by_email(email):
        raise HTTPException(status_code=409, detail="Unable to register with this email.")
    try:
        user = db.create_user(email, authlib.hash_password(req.password))
    except psycopg2.errors.UniqueViolation:
        # Lost a race with a concurrent registration for the same email.
        raise HTTPException(status_code=409, detail="Unable to register with this email.") from None
    # The very first account adopts any pre-auth (unowned) papers, so existing
    # test data isn't stranded once scoping turns on. Fires exactly once.
    if db.count_users() == 1:
        db.adopt_orphan_papers(user.id)
    token = authlib.new_session_token()
    db.create_session(user.id, token, authlib.session_expiry_iso())
    _set_session_cookie(response, token)
    return {**_public_user(user), "session_token": token}


@app.post("/api/auth/login", dependencies=[Depends(_require_password_auth)])
@limiter.limit(settings.rl_login)
def login(request: Request, response: Response, req: LoginRequest):
    email = req.email.lower().strip()
    user = db.get_user_by_email(email)
    # Always run bcrypt even when the email is unknown — same wall-clock time
    # as a wrong-password attempt, so timing can't distinguish the two cases.
    if not authlib.verify_password_constant_time(req.password, user.password_hash if user else None):
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    token = authlib.new_session_token()  # fresh token on every login (rotation)
    db.create_session(user.id, token, authlib.session_expiry_iso())
    _set_session_cookie(response, token)
    return {**_public_user(user), "session_token": token}


_demo_available_cache: dict[str, float | bool] = {"value": False, "checked": 0.0}


@app.get("/api/auth/demo")
@limiter.exempt
def demo_available():
    """Whether this server has a demo library, so the sign-in page only offers
    the button when it will work. Cached for a minute: the landing page asks
    on every visit and the answer almost never changes."""
    now = _time.time()
    if now - float(_demo_available_cache["checked"]) > 60:
        exists = (settings.auth_provider != "clerk" and bool(settings.demo_email)
                  and db.get_user_by_email(settings.demo_email) is not None)
        _demo_available_cache.update(value=exists, checked=now)
    return {"available": bool(_demo_available_cache["value"])}


@app.post("/api/auth/demo", dependencies=[Depends(_require_password_auth)])
@limiter.limit(settings.rl_demo)
def demo_login(request: Request, response: Response):
    """Sign the visitor into the shared, read-only demo library. Each visitor
    gets their own short-lived session; the account itself has an unusable
    password, so this is the only way in."""
    user = db.get_user_by_email(settings.demo_email) if settings.demo_email else None
    if not user:
        raise HTTPException(status_code=404, detail="The demo library isn't set up on this server.")
    token = authlib.new_session_token()
    db.create_session(user.id, token, authlib.session_expiry_iso(demo=True))
    _set_session_cookie(response, token)
    return {**_public_user(user), "session_token": token}


@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    # Cookie or Bearer header: the frontend sends the token as a header on
    # cross-origin deploys, and that session must be revoked too.
    token = authlib.session_token_from_request(request)
    if token:
        db.delete_session(token)
    response.delete_cookie(settings.session_cookie_name, path="/")
    return {"status": "logged_out"}


@app.post("/api/auth/logout-all")
def logout_all(response: Response, user: User = Depends(authlib.get_current_user)):
    """Invalidate every session for this user (e.g. after a suspected leak)."""
    db.delete_sessions_for_user(user.id)
    response.delete_cookie(settings.session_cookie_name, path="/")
    return {"status": "all_sessions_revoked"}


@app.get("/api/auth/me")
def auth_me(user: User = Depends(authlib.get_current_user)):
    return _public_user(user)


@app.get("/api/settings")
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


@app.put("/api/settings")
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

    db.update_user_settings(user.id, **updates)
    refreshed = db.get_user_by_id(user.id)
    return _public_user(refreshed)


@app.post("/api/settings/test-key")
@limiter.limit(settings.rl_test_key)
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


# ── Health Check ─────────────────────────────────────────────

@app.api_route("/health", methods=["GET", "HEAD"])
@limiter.exempt
async def health_root():
    """Is the process up? For Render's probe, which restarts the service when this fails, so it
    leaves the database out: a restart can't fix that. /api/ready checks it. `async`, so it needs
    no thread: with every thread busy it would answer late, and the restart would lose their work."""
    return {"status": "ok"}


@app.api_route("/api/ready", methods=["GET", "HEAD"])
@limiter.limit("60/minute", key_func=_client_ip)
def ready(request: Request):
    """Can the app do its job? For uptime checks: 503 when the database doesn't answer. Also
    says which commit is running, so a deploy can be confirmed."""
    version = os.getenv("RENDER_GIT_COMMIT", "")[:7] or "local"
    try:
        with db._cursor() as cur:
            cur.execute("SELECT 1")
    except Exception as e:
        log.error("not ready: the database did not answer (%s)", type(e).__name__)
        return JSONResponse(status_code=503, content={"status": "unavailable", "database": False, "version": version})
    return {"status": "ready", "database": True, "ai_paused": not paid_apis_on(), "version": version}


@app.get("/api/health")
@limiter.exempt
def health(request: Request):
    """Liveness for anyone; library stats only for the signed-in caller.

    The fingerprint ("<paper count>:<newest paper>") is per user — the frontend
    uses it to flag that *your* library changed since results were cached, so a
    global value would fire that banner whenever anyone uploaded anything, and
    would leak the size of everyone else's libraries to anonymous callers."""
    errors = settings.validate()
    status = "ok" if not errors else "degraded"
    try:
        user = authlib.get_current_user(request)
    except HTTPException:
        return {"status": status, "errors": [], "papers": 0, "embeddings": 0,
                "library_fingerprint": "", "ai_paused": not paid_apis_on()}
    paper_count, latest_paper = db.paper_stats(user.id)
    owned = db.list_paper_ids_for_user(user.id) if paper_count else []
    return {
        "status": status,
        "errors": errors,
        "papers": paper_count,
        "embeddings": agent.vector_store.count_for_papers(owned),
        "library_fingerprint": f"{paper_count}:{latest_paper}",
        "ai_paused": not paid_apis_on(),
    }


@app.get("/api/admin/llm-usage", dependencies=[Depends(require_admin)])
def llm_usage(days: int = 30):
    """What Claude calls cost, per purpose and model, over the last `days`.
    Read from the llm_usage ledger that utils/llm.create() writes."""
    days = max(1, min(days, 365))
    return {
        "days": days,
        "server_spend_today_usd": db.llm_spend_today("server"),
        "server_daily_budget_usd": llm_daily_budget_usd(),
        "by_purpose": db.llm_usage_summary(days),
    }


@app.post("/api/admin/fix-abstracts", dependencies=[Depends(require_admin)])
def fix_abstracts():
    """
    Re-fetch full abstracts for arXiv papers whose stored abstract is short
    (under 400 chars) — these were truncated at import time by the [:300] slice
    that previously existed in the search/lookup response serializers.

    Safe to run multiple times — only updates papers where the new abstract
    is longer than what's stored.
    """
    papers = db.list_papers(limit=200)
    updated = 0
    for p in papers:
        if p.source != "arxiv":
            continue
        if p.abstract and len(p.abstract) >= 400:
            continue
        # Re-fetch by the stored arXiv id (exact); title search only as a fallback,
        # since a fuzzy title match could overwrite the abstract of the wrong paper.
        try:
            result = importer.arxiv.fetch_by_id(p.arxiv_id) if p.arxiv_id else importer.lookup(p.title)
            if result and result.abstract and len(result.abstract) > len(p.abstract or ""):
                db.update_paper_abstract(p.id, _normalize_abstract(result.abstract))
                updated += 1
                log.info(f"Fixed abstract for: {p.title[:60]}")
        except Exception as e:
            log.warning(f"Failed to fix abstract for {p.title[:40]}: {e}")
    return {"updated": updated, "checked": sum(1 for p in papers if p.source == "arxiv")}



# ── Papers ───────────────────────────────────────────────────

@app.get("/api/papers")
def list_papers(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0, le=1_000_000),
                tag: str | None = Query(None),
                user: User = Depends(authlib.get_current_user)):
    papers = db.list_papers(limit=limit, offset=offset, user_id=user.id, tag=tag)
    if not papers:
        return []
    paper_ids = [p.id for p in papers]
    # Batch fetch — 3 DB calls instead of 3N (N+1 fix)
    analyses_map = db.get_analyses_for_papers(paper_ids)
    claim_counts = db.get_claim_counts_for_papers(paper_ids)
    tags_map = db.get_tags_for_papers(paper_ids)
    return [
        {
            "id": p.id,
            "title": p.title,
            "authors": p.authors,
            "abstract": p.abstract or "",
            "year": p.year,
            "source": p.source,
            "page_count": p.page_count,
            "created_at": p.created_at,
            "analysis_types": [a.analysis_type for a in analyses_map.get(p.id, [])],
            "claim_count": claim_counts.get(p.id, 0),
            "tags": tags_map.get(p.id, []),
        }
        for p in papers
    ]

import re as _re


def _strip_scaffolding(text: str) -> str:
    """Remove prompt-scaffolding labels and unrendered markdown syntax from
    stored analysis content. The UI renders this as plain text, so leftover
    ## headers and **bold** markers from the LLM's output show up raw."""
    # Strip lines that are purely uppercase labels (TITLE:, OBJECTIVE:, etc.)
    lines = text.split("\n")
    cleaned = []
    for line in lines:
        stripped = line.strip()
        # Skip standalone scaffolding header lines
        if _re.match(r"^(TITLE|OBJECTIVE|APPROACH|FINDINGS|METHODS|LIMITATIONS|KEY CLAIMS|RESEARCH GAPS"
                     r"|SUMMARY|SECTION)\s*:", stripped, _re.IGNORECASE):
            continue
        # Strip leading ## / ### markdown headers (keep the text after)
        line = _re.sub(r"^#{1,6}\s+", "", line)
        # Convert **bold** and *italic* markdown to plain text
        line = _re.sub(r"\*\*(.+?)\*\*", r"\1", line)
        line = _re.sub(r"(?<!\*)\*(?!\*)(.+?)\*(?!\*)", r"\1", line)
        cleaned.append(line)
    return "\n".join(cleaned).strip()


@app.get("/api/papers/{paper_id}")
def get_paper(paper_id: str, user: User = Depends(authlib.get_current_user)):
    paper = _require_owned_paper(paper_id, user)
    analyses = db.get_analyses_for_paper(paper_id)
    chunk_count = db.count_chunks_for_paper(paper_id)
    paper_tags = db.get_tags_for_paper(paper_id)
    return {
        "id": paper.id,
        "title": paper.title,
        "authors": paper.authors,
        "abstract": paper.abstract,
        "year": paper.year,
        "source": paper.source,
        "doi": paper.doi,
        "arxiv_id": paper.arxiv_id,
        "page_count": paper.page_count,
        "created_at": paper.created_at,
        "chunk_count": chunk_count,
        "tags": paper_tags,
        "analyses": [
            {
                "id": a.id,
                "type": a.analysis_type,
                "content": _strip_scaffolding(a.content),
                "created_at": a.created_at,
            }
            for a in analyses
        ],
    }


@app.delete("/api/papers/{paper_id}")
def delete_paper(paper_id: str, user: User = Depends(authlib.get_current_user)):
    _require_owned_paper(paper_id, user)
    # Capture this paper's claim IDs before the cascade removes them,
    # so we can also purge relationships that reference them.
    claim_ids = [c.id for c in db.get_claims_for_paper(paper_id)]
    # Remove from vector store first, then DB (cascade deletes chunks, analyses, claims)
    agent.vector_store.delete_paper_chunks(paper_id)
    db.delete_paper(paper_id)
    # Purge relationships referencing this paper's claims (no FK cascade on those)
    db.delete_relationships_for_claims(claim_ids)
    _invalidate_library_caches()
    return {"status": "deleted", "id": paper_id}


@app.get("/api/papers/{paper_id}/status")
def paper_status(paper_id: str, user: User = Depends(authlib.get_current_user)):
    """Check analysis completion status."""
    paper = _require_owned_paper(paper_id, user)
    analyses = db.get_analyses_for_paper(paper_id)
    analysis_types = [a.analysis_type for a in analyses]
    all_types = {"summary", "methods", "findings", "limitations", "key_claims", "research_gaps"}
    complete = all_types.issubset(set(analysis_types))
    error = None if complete else _analysis_failed.get(paper_id)
    return {
        "id": paper_id,
        "title": paper.title,
        "analysis_count": len(analyses),
        "analysis_types": analysis_types,
        "complete": complete,
        "missing": list(all_types - set(analysis_types)),
        "failed": error is not None,
        "error": error,
    }


# ── Upload & Analyze ─────────────────────────────────────────

class _UploadRejected(Exception):
    """A file in an upload failed validation (status code + client message)."""
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


async def _read_pdf_upload(file: UploadFile) -> bytes:
    """Bounded read + validation of one uploaded PDF. Raises _UploadRejected."""
    # Cheap first gate: extension.
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        raise _UploadRejected(400, "Only PDF files accepted")

    # Bounded read — never pull an unbounded upload into memory. Abort as soon
    # as the running total crosses the cap rather than reading the whole thing.
    max_bytes = settings.max_upload_bytes
    buf = bytearray()
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise _UploadRejected(413, f"File exceeds the {max_bytes // (1024 * 1024)} MB limit.")

    # Validate it is actually a PDF, not arbitrary bytes renamed .pdf.
    if b"%PDF-" not in bytes(buf[:1024]):
        raise _UploadRejected(400, "File is not a valid PDF.")
    # Pages, text size and "has any text at all", before the upload is metered.
    try:
        await run_in_threadpool(check_pdf_bytes, bytes(buf), max_pages=settings.max_pdf_pages,
                                max_chars=settings.max_pdf_text_chars,
                                min_chars=settings.min_pdf_text_chars)
    except PDFRejected as e:
        raise _UploadRejected(e.status_code, e.message) from None
    return bytes(buf)


def _ingest_upload(content: bytes, client_filename: str | None, user: User,
                   api_key: str | None, model: str) -> tuple[str, Paper]:
    """Write, ingest and dedup one validated PDF. Blocking (PDF parsing, an
    LLM metadata call, embedding) — callers run it in the threadpool so the
    event loop keeps serving other requests. Returns (status, paper) where
    status is "duplicate" (paper = the existing copy) or "analyzing"."""
    # NEVER trust the client filename for the on-disk path (path traversal:
    # "../../api.py" would escape the upload dir). Write under a generated name
    # and keep a sanitized original only as a display string.
    display_name = _safe_display_name(client_filename)
    save_path = UPLOAD_DIR / f"{uuid.uuid4().hex}.pdf"

    # Defense in depth: confirm the resolved path stays inside UPLOAD_DIR.
    if UPLOAD_DIR.resolve() not in save_path.resolve().parents:
        raise _UploadRejected(400, "Invalid upload path.")

    save_path.write_bytes(content)
    # Ingested already owned by the caller (and the file removed afterwards).
    try:
        paper = agent.ingest_pdf(save_path, filename=display_name, api_key=api_key,
                                 model=model, user_id=user.id)
    except PDFRejected as e:
        raise _UploadRejected(e.status_code, e.message) from None

    # Dedup is per-user: a paper already in THIS user's library is a duplicate;
    # the same paper in another user's library is not (each owner keeps a copy).
    existing = db.find_duplicate(paper.title, doi=paper.doi, arxiv_id=paper.arxiv_id,
                                 user_id=user.id, exclude_id=paper.id)
    if existing:
        agent.vector_store.delete_paper_chunks(paper.id)
        db.delete_paper(paper.id)
        return "duplicate", existing

    return "analyzing", paper


@app.post("/api/papers/upload")
@limiter.limit(settings.rl_upload)
async def upload_paper(
    request: Request,
    file: UploadFile = File(...),
    background_tasks: BackgroundTasks = BackgroundTasks(),
    user: User = Depends(authlib.get_current_user),
):
    try:
        content = await _read_pdf_upload(file)
    except _UploadRejected as e:
        raise HTTPException(status_code=e.status_code, detail=e.message) from None

    user_key = authlib.resolve_user_api_key(user)
    model = await run_in_threadpool(_resolve_model_and_meter, user)
    try:
        status, paper = await _in_job_thread(
            _ingest_upload, content, file.filename, user, user_key, model)
    except _UploadRejected as e:
        raise HTTPException(status_code=e.status_code, detail=e.message) from None

    if status == "duplicate":
        return {
            "id": paper.id,
            "title": paper.title,
            "status": "duplicate",
            "message": f"This paper is already in your library: \"{paper.title}\".",
        }

    # Analyze in background (parallel — ~5x faster than sequential loop)
    background_tasks.add_task(_in_job_thread, _analyze_paper_bg, paper.id, user_key, model)
    _invalidate_library_caches()

    return {
        "id": paper.id,
        "title": paper.title,
        "authors": paper.authors,
        "year": paper.year,
        "page_count": paper.page_count,
        "status": "analyzing",
        "message": "Paper uploaded and ingested. Analysis running in background. "
                   "Poll /api/papers/{id}/status to check progress.",
    }


@app.post("/api/papers/{paper_id}/reanalyze")
@limiter.limit(settings.rl_upload)
def reanalyze_paper(request: Request, paper_id: str, background_tasks: BackgroundTasks = BackgroundTasks(),
                    user: User = Depends(authlib.get_current_user)):
    """Re-run analysis on an already-ingested paper."""
    _require_owned_paper(paper_id, user)
    # Meter first: a 402 must not leave the paper with its claims wiped. As a job, so that asking
    # again while it runs joins it: three clicks used to pay for and store three analyses.
    job_id, created, prepared = _start_job(user.id, f"analysis:{paper_id}", None, lambda: _key_and_model(user))
    if not created:
        return {"id": paper_id, "status": "analyzing"}
    api_key, model = prepared
    # Invalidate cached claims + their relationships so they're freshly derived
    claim_ids = [c.id for c in db.get_claims_for_paper(paper_id)]
    db.delete_claims_for_paper(paper_id)
    db.delete_relationships_for_claims(claim_ids)
    background_tasks.add_task(_in_job_thread, _reanalyze_bg, job_id, paper_id, api_key, model)
    _invalidate_library_caches()
    return {"id": paper_id, "status": "analyzing"}


# ── Search & QA ──────────────────────────────────────────────

@app.post("/api/search")
@limiter.limit(settings.rl_search)
def search_papers(request: Request, req: SearchRequest,
                  user: User = Depends(authlib.get_current_user)):
    """
    Semantic search across the paper library.

    Relevance fields returned per result:
      relevance_tier  - "highly_relevant" | "related" | "tangential"
                        Defined thresholds on cosine distance, calibrated for
                        voyage-3.5-lite on narrow-domain academic text. Honest
                        and explainable; replaces the old fake-precise percentage.
      relevance_score - raw cosine distance in [0, 1] (lower = more similar).
                        Exposed so the frontend can sort or filter if needed,
                        but not intended for display to end users.

    Thresholds (from settings):
      < 0.35  -> highly_relevant
      < 0.55  -> related
      >= 0.55 -> tangential
    """
    owned_ids = db.list_paper_ids_for_user(user.id)
    if not owned_ids:
        return []

    if not settings.voyage_api_key:
        raise HTTPException(status_code=503, detail="Search is not configured on this server (missing VOYAGE_API_KEY).")

    require_paid_apis()  # the query itself has to be embedded

    indexed = agent.vector_store.count_for_papers(owned_ids)
    if indexed == 0:
        raise HTTPException(
            status_code=409,
            detail=("None of your papers have been indexed for search yet. "
                    "Open each paper and click 'Re-analyze' to enable search."),
        )

    try:
        results = agent.vector_store.search(
            query=req.query,
            n_results=req.n_results,
            paper_id=req.paper_id,
            paper_ids=owned_ids,
        )
    except Exception as exc:
        log.warning(f"[search] {exc}")
        raise HTTPException(status_code=503, detail="Search temporarily unavailable.") from exc

    paper_title_map = db.get_paper_titles(list({r.paper_id for r in results}))

    response = []
    for r in results:
        response.append({
            "paper_id": r.paper_id,
            "paper_title": paper_title_map.get(r.paper_id, "Unknown"),
            "section": r.section,
            "text": r.text[:800],
            "relevance_tier": settings.relevance_tier(r.score),
            "relevance_score": round(r.score, 4),
            # Cross-encoder relevance when the reranker ran; null on fallback.
            # Results are already ordered by this when present.
            "rerank_score": round(r.rerank_score, 4) if r.rerank_score is not None else None,
        })
    return response


import hashlib as _hashlib

_ask_cache: dict[str, dict] = {}
_ask_lock = threading.Lock()  # background asks write while requests read
_ASK_CACHE_TTL = 3600  # 1 hour
_ASK_CACHE_MAX = 500   # hard cap so the cache can't grow without bound


def _ask_cache_key(user_id: str, question: str, paper_id: str | None,
                   history: list[dict] | None) -> str:
    """The answer depends on the conversation too, so history is in the key —
    a follow-up must never be served an answer from a different thread."""
    raw = json.dumps([user_id, question.strip(), paper_id, history or []])
    return _hashlib.sha256(raw.encode()).hexdigest()[:24]


def _prune_ask_cache() -> None:
    """Evict expired entries, then cap total size (oldest first). Without this
    the in-memory ask cache grows by one entry per unique question for the life
    of the process — a slow leak on the 512MB tier. Caller holds _ask_lock."""
    now = _time.time()
    for k in [k for k, v in _ask_cache.items() if now - v.get("ts", 0) > _ASK_CACHE_TTL]:
        _ask_cache.pop(k, None)
    if len(_ask_cache) > _ASK_CACHE_MAX:
        oldest = sorted(_ask_cache, key=lambda k: _ask_cache[k].get("ts", 0))
        for k in oldest[: len(_ask_cache) - _ASK_CACHE_MAX]:
            _ask_cache.pop(k, None)

# ── Background job store ──────────────────────────────────────────────────
# Rows in Postgres (db/job_store.py), so a job survives a restart and one user
# can't run the same feature twice, however many workers there are.
_job_store = JobStore(db._cursor)


def _finish_job(job_id: str, result):
    _job_store.settle(job_id, "done", result=result)


def _fail_job(job_id: str, error: str):
    _job_store.settle(job_id, "error", error=error)


# Messages the agents raise on purpose for the user; anything else is internal
# (SQL, provider responses, file paths) and is logged, not returned by polling.
_PUBLIC_JOB_ERRORS = {
    "Search is temporarily unavailable. Please try again.",
    "Could not generate an answer right now. Please try again.",
}
_KEY_ERRORS = {"AuthenticationError", "PermissionDeniedError"}


def _fail_job_from(job_id: str, exc: Exception):
    """Fail a background job with a message that is safe to show the user."""
    message = str(exc)
    if message not in _PUBLIC_JOB_ERRORS:
        log.warning(f"[job {job_id}] {type(exc).__name__}: {exc}")
        if type(exc).__name__ in _KEY_ERRORS:
            message = "The model provider rejected the API key. Check it in Settings."
        elif isinstance(exc, APIError):
            message = "The AI provider didn't answer. Finished work is saved, so trying again continues from there."
        else:
            message = "Something went wrong while running this. Please try again."
    _fail_job(job_id, message)


def _job_fingerprint(*parts) -> str:
    """A stable hash of what a request asked for (body fields, resolved scope)."""
    blob = json.dumps(parts, sort_keys=True, default=str)
    return _hashlib.sha256(blob.encode()).hexdigest()


def _start_job(user_id: str, endpoint: str, fingerprint: str | None = None,
               prepare: Callable[[], object] | None = None) -> tuple[str, bool, object]:
    """Attach to the user's running job for this request, or start one.

    Returns (job_id, created, prepared). Only the request that created the job may
    schedule work for it.

    A running job for a different request is a 409: returning it would hand back
    answers to a question (or scope, or threshold) the caller didn't ask.

    `prepare` does what only the creator should do (resolve the key, charge the
    free action). If it raises, the job is settled as failed, so a 402 never
    leaves a phantom "running" job behind."""
    try:
        job_id, created = _job_store.start(user_id, endpoint, fingerprint)
    except DifferentRequestRunning:
        raise HTTPException(status_code=409,
                            detail="A different request of this kind is already running. "
                                   "Try again when it finishes.") from None
    if not created:
        return job_id, False, None
    try:
        prepared = prepare() if prepare else None
    except Exception as e:
        if isinstance(e, HTTPException):
            _fail_job(job_id, str(e.detail))
        else:
            _fail_job_from(job_id, e)
        raise
    return job_id, True, prepared


def _key_and_model(user: User) -> tuple[str | None, str]:
    """What a paid job needs from its creator: a key and a metered model."""
    return authlib.resolve_user_api_key(user), _resolve_model_and_meter(user)


def _ask_bg(job_id: str, question: str, paper_id: str | None,
             paper_ids: list[str], api_key: str | None, model: str,
             cache_key: str, history: list[dict] | None = None):
    """Background task for Ask — simple single-pass RAG, low memory footprint."""
    try:
        answer, sources = agent.ask(
            question,
            paper_id=paper_id,
            paper_ids=paper_ids,
            api_key=api_key,
            model=model,
            history=history,
            return_sources=True,
        )
        with _ask_lock:
            _ask_cache[cache_key] = {"answer": answer, "sources": sources, "ts": _time.time()}
            _prune_ask_cache()
        _finish_job(job_id, {"answer": answer, "sources": sources, "cached": False})
    except Exception as e:
        _fail_job_from(job_id, e)


@app.post("/api/ask")
@limiter.limit(settings.rl_ask)
def ask_question(request: Request, req: AskRequest,
                 background_tasks: BackgroundTasks,
                 user: User = Depends(authlib.get_current_user)):
    """Simple RAG Ask — one embed + one pgvector search + one LLM call.
    Runs as a background task to avoid blocking the main thread."""
    history = [{"role": m.role, "content": m.content} for m in req.history] if req.history else None
    _cache_key = _ask_cache_key(user.id, req.question, req.paper_id, history)
    with _ask_lock:
        entry = _ask_cache.get(_cache_key)
    if entry is not None and _time.time() - entry["ts"] < _ASK_CACHE_TTL:
        job_id = _job_store.add_finished(
            user.id, "ask", {"answer": entry["answer"], "sources": entry.get("sources", []), "cached": True})
        return {"job_id": job_id, "status": "done", "cached": True}
    fingerprint = _job_fingerprint(req.model_dump())
    job_id, created, prepared = _start_job(user.id, "ask", fingerprint, lambda: _key_and_model(user))
    if not created:
        return {"job_id": job_id, "status": "running"}
    api_key, model = prepared
    background_tasks.add_task(
        _in_job_thread, _ask_bg, job_id, req.question, req.paper_id,
        _owned_ids(user), api_key, model, _cache_key, history,
    )
    return {"job_id": job_id, "status": "running"}


# ── Contradictions ───────────────────────────────────────────

# ── Job polling ──────────────────────────────────────────────────────────

@app.get("/api/jobs/{job_id}")
def get_job(job_id: str, user: User = Depends(authlib.get_current_user)):
    """Poll a background job. Returns status + result when done."""
    job = _job_store.get(job_id, user.id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    return {
        "job_id": job_id,
        "status": job["status"],
        "result": job["result"],
        "error": job["error"],
        "endpoint": job["endpoint"],
    }


@app.get("/api/contradictions/count")
def contradiction_count(user: User = Depends(authlib.get_current_user)):
    """Lightweight endpoint — returns cached relationship counts with no LLM calls."""
    owned = _owned_ids(user)
    rels = db.list_relationships(paper_ids=owned, strict=True) if owned else []
    counts = {"contradiction": 0, "support": 0, "nuance": 0, "unrelated": 0}
    for r in rels:
        if r.relationship in counts:
            counts[r.relationship] += 1
    last = max((r.created_at for r in rels), default=None) if rels else None
    return {"counts": counts, "total": len(rels), "last_scanned": last}


@app.get("/api/contradictions")
def list_contradictions(user: User = Depends(authlib.get_current_user)):
    """
    Return the full persisted relationship set — every relationship ever
    judged, reconstructed into the same shape the scan POST returns.

    This is the source of truth for the conflict map: it shows accumulated
    knowledge across all scans, keeping it consistent with the dashboard's
    /api/contradictions/count (which reads the same table). Pure DB read,
    zero LLM calls. "unrelated" and "error" rows are excluded from the main
    view but still counted by the count endpoint.
    """
    owned = _owned_ids(user)
    if not owned:
        return []
    rels = db.list_relationships(paper_ids=owned, strict=True)

    # Build claim-id → claim map in two queries (one for titles, one for all claims)
    title_map = db.paper_title_map(user.id)
    claims_by_paper = db.get_claims_for_papers(list(title_map.keys()))
    claim_by_id = {}
    claim_paper_title = {}
    for pid, ptitle in title_map.items():
        for c in claims_by_paper.get(pid, []):
            claim_by_id[c.id] = c
            claim_paper_title[c.id] = ptitle

    out = []
    for r in rels:
        if r.relationship in ("error", "unrelated"):
            continue
        a = claim_by_id.get(r.claim_lo)
        b = claim_by_id.get(r.claim_hi)
        if not a or not b:
            continue  # claim was deleted; skip orphaned relationship
        es_a = score_claim(a.text, evidence=getattr(a, "evidence", None),
                           conditions=getattr(a, "conditions", None))
        es_b = score_claim(b.text, evidence=getattr(b, "evidence", None),
                           conditions=getattr(b, "conditions", None))
        out.append({
            "id": r.id,
            "relationship": r.relationship,
            "category": r.category,
            "explanation": r.explanation,
            "resolution": r.resolution,
            "stronger_evidence": r.stronger_evidence,
            # Computed second opinion on which side is better supported, derived
            # from the claims' own stated cues — independent of the LLM verdict.
            "evidence_gap": evidence_gap(es_a, es_b),
            "similarity": round(r.similarity or 0.0, 3),
            "user_feedback": r.user_feedback,
            "user_label": r.user_label,
            "user_note": r.user_note,
            "claim_a": {
                "paper_id": a.paper_id,
                "paper_title": claim_paper_title.get(a.id, "Unknown paper"),
                "text": a.text,
                "confidence": a.confidence,
                "evidence_strength": es_a.as_dict(),
            },
            "claim_b": {
                "paper_id": b.paper_id,
                "paper_title": claim_paper_title.get(b.id, "Unknown paper"),
                "text": b.text,
                "confidence": b.confidence,
                "evidence_strength": es_b.as_dict(),
            },
            "created_at": r.created_at,
        })

    # Sort: contradictions first, then nuance, then support; newest within each.
    order = {"contradiction": 0, "nuance": 1, "support": 2}
    out.sort(key=lambda x: x["created_at"] or "", reverse=True)
    out.sort(key=lambda x: order.get(x["relationship"], 9))  # stable: keeps newest-first
    return out


def _contradiction_bg(job_id: str, scope: list[str], similarity_threshold: float,
                       max_pairs: int, api_key: str | None, model: str, user_id: str | None = None):
    try:
        results = contradiction_agent.run_contradiction_scan(
            paper_ids=scope,
            similarity_threshold=similarity_threshold,
            max_pairs=max_pairs,
            api_key=api_key,
            model=model,
        )
        _invalidate_library_caches()
        # Saving clusters replaces all of the user's clusters, so only a scan of
        # the whole library may refresh them; a 3-paper scan must not wipe the
        # clusters of a 30-paper library.
        whole_library = bool(user_id) and set(scope) >= set(db.list_paper_ids_for_user(user_id))
        if whole_library:
            try:
                contradiction_agent.detect_clusters(
                    paper_ids=scope,
                    user_id=user_id,
                    api_key=api_key,
                    model=model,
                )
            except Exception as _ce:
                log.warning(f"[cluster detection] {_ce}")
        _finish_job(job_id, [
            {
                "id": r.id,
                "relationship": r.relationship,
                "category": r.category,
                "explanation": r.explanation,
                "resolution": r.resolution,
                "stronger_evidence": r.stronger_evidence,
                "evidence_gap": evidence_gap(
                    score_claim(r.claim_a.text), score_claim(r.claim_b.text)
                ),
                "similarity": round(r.similarity or 0.0, 3),
                "claim_a": {
                    "paper_id": r.claim_a.paper_id,
                    "paper_title": r.claim_a.paper_title,
                    "text": r.claim_a.text,
                    "confidence": r.claim_a.confidence,
                    "evidence_strength": score_claim(r.claim_a.text).as_dict(),
                },
                "claim_b": {
                    "paper_id": r.claim_b.paper_id,
                    "paper_title": r.claim_b.paper_title,
                    "text": r.claim_b.text,
                    "confidence": r.claim_b.confidence,
                    "evidence_strength": score_claim(r.claim_b.text).as_dict(),
                },
                "created_at": r.created_at,
            }
            for r in results
        ])
    except Exception as e:
        _fail_job_from(job_id, e)


@app.post("/api/contradictions")
@limiter.limit(settings.rl_contradictions)
def run_contradictions(request: Request, req: ContradictionRequest,
                       background_tasks: BackgroundTasks,
                       user: User = Depends(authlib.get_current_user)):
    scope = _scope_ids(user, req.paper_ids)
    if not scope:
        return {"job_id": None, "status": "done", "result": []}
    fingerprint = _job_fingerprint(req.model_dump(), sorted(scope))
    job_id, created, prepared = _start_job(user.id, "contradictions", fingerprint, lambda: _key_and_model(user))
    if not created:
        return {"job_id": job_id, "status": "running"}
    api_key, model = prepared
    background_tasks.add_task(
        _in_job_thread, _contradiction_bg, job_id, scope,
        req.similarity_threshold, req.max_pairs, api_key, model, user.id,
    )
    return {"job_id": job_id, "status": "running"}


# ── Hypotheses ───────────────────────────────────────────────

@app.get("/api/hypotheses")
def get_cached_hypotheses(user: User = Depends(authlib.get_current_user)):
    """
    Return the most recent hypothesis run's hypotheses for this user.
    Falls back to the legacy hypothesis_cache if no runs exist yet.
    Zero LLM calls — pure DB reads.
    """
    return _latest_hypotheses(user)


def _latest_hypotheses(user: User) -> list[dict]:
    """The user's most recent hypotheses: the latest saved run, falling back
    to the legacy hypothesis_cache rows written before runs existed."""
    runs = db.list_hypothesis_runs(user.id, limit=1)
    if runs:
        return runs[0].hypotheses
    entries = db.list_hypothesis_cache(_owned_ids(user), user_id=user.id)
    return entries[0]["hypotheses"] if entries else []


@app.get("/api/hypotheses/runs")
def list_hypothesis_runs(user: User = Depends(authlib.get_current_user)):
    """Return all hypothesis generation runs for this user, newest first."""
    runs = db.list_hypothesis_runs(user.id, limit=20)
    return [
        {
            "id": r.id,
            "paper_count": len(r.paper_ids),
            "paper_ids": r.paper_ids,
            "research_question": r.research_question,
            "hypothesis_count": len(r.hypotheses),
            "grounding": r.grounding,
            "created_at": r.created_at,
        }
        for r in runs
    ]


@app.get("/api/hypotheses/runs/{run_id}")
def get_hypothesis_run(run_id: str, user: User = Depends(authlib.get_current_user)):
    """Return the full hypotheses for a specific run."""
    run = db.get_hypothesis_run(run_id)
    if not run or run.user_id != user.id:
        raise HTTPException(status_code=404, detail="Run not found")
    return run.hypotheses


def _hypothesis_bg(job_id: str, research_question: str | None, scope: list[str],
                    num_hypotheses: int, refresh: bool, api_key: str | None, model: str,
                    user_id: str | None = None):
    try:
        hypotheses = hypothesis_agent.generate(
            research_question=research_question,
            paper_ids=scope,
            num_hypotheses=num_hypotheses,
            force_refresh=refresh,
            api_key=api_key,
            model=model,
            user_id=user_id,
        )
        _finish_job(job_id, [
            {
                "id": h.id,
                "statement": h.statement,
                "rationale": h.rationale,
                "source_conflicts": h.source_conflicts,
                "conflict_details": h.conflict_details,
                "supporting_papers": h.supporting_papers,
                "methodology": h.methodology,
                "challenges": h.challenges,
                "novelty_score": h.novelty_score,
                "novelty_tier": h.novelty_tier,
                "grounding": h.grounding,
                "research_question": h.research_question,
                "created_at": h.created_at,
            }
            for h in hypotheses
        ])
    except Exception as e:
        _fail_job_from(job_id, e)


@app.post("/api/hypotheses")
@limiter.limit(settings.rl_hypotheses)
def generate_hypotheses(request: Request, req: HypothesisRequest,
                        background_tasks: BackgroundTasks,
                        user: User = Depends(authlib.get_current_user)):
    """Generate testable hypotheses — runs as a background task, returns job_id."""
    scope = _scope_ids(user, req.paper_ids)
    if not scope:
        return {"job_id": None, "status": "done", "result": []}
    fingerprint = _job_fingerprint(req.model_dump(), sorted(scope))
    job_id, created, prepared = _start_job(user.id, "hypotheses", fingerprint, lambda: _key_and_model(user))
    if not created:
        return {"job_id": job_id, "status": "running"}
    api_key, model = prepared
    background_tasks.add_task(
        _in_job_thread, _hypothesis_bg, job_id, req.research_question, scope,
        req.num_hypotheses, req.refresh, api_key, model, user.id,
    )
    return {"job_id": job_id, "status": "running"}


# ── Import ───────────────────────────────────────────────────

@app.post("/api/import/search")
@limiter.limit(settings.rl_import_search)
def import_search(request: Request, req: ImportSearchRequest,
                  user: User = Depends(authlib.get_current_user)):
    results = importer.search(
        query=req.query,
        sources=req.sources,
        max_per_source=req.max_per_source,
    )

    return [
        {
            "title": r.title,
            "authors": r.authors,
            "abstract": r.abstract or "",
            "year": r.year,
            "source": r.source,
            "source_id": r.source_id,
            "doi": r.doi,
            "pdf_url": r.pdf_url,
            "citation_count": r.citation_count,
            "url": r.url,
        }
        for r in results
    ]


@app.post("/api/import/lookup")
@limiter.limit(settings.rl_import_lookup)
def import_lookup(request: Request, req: ImportLookupRequest, user: User = Depends(authlib.get_current_user)):
    """Look up a paper by arXiv ID, DOI, or URL."""
    result = importer.lookup(req.identifier)
    if not result:
        raise HTTPException(status_code=404, detail="Paper not found")
    return {
        "title": result.title,
        "authors": result.authors,
        "abstract": result.abstract or "",
        "year": result.year,
        "source": result.source,
        "source_id": result.source_id,
        "doi": result.doi,
        "pdf_url": result.pdf_url,
        "citation_count": result.citation_count,
        "url": result.url,
    }


def _normalize_abstract(text: str | None) -> str:
    """
    Clean abstracts from arXiv / Semantic Scholar before storing.

    External APIs return abstracts with:
    - Embedded newlines mid-sentence (arXiv wraps at ~80 chars)
    - Multiple consecutive spaces
    - Leading/trailing whitespace

    We replace newlines with spaces and collapse runs so the abstract reads
    as a single clean paragraph. This fixes mid-word truncation in the UI
    that occurred when the truncation point landed on a newline.
    """
    if not text:
        return ""
    text = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


@app.post("/api/import/add")
@limiter.limit(settings.rl_import_add)
def import_add(
    request: Request,
    req: ImportAddRequest,
    background_tasks: BackgroundTasks = BackgroundTasks(),
    user: User = Depends(authlib.get_current_user),
):
    result = ImportResult(
        title=req.title,
        authors=req.authors,
        abstract=req.abstract,
        year=req.year,
        source=req.source,
        source_id=req.source_id,
        doi=req.doi,
        pdf_url=req.pdf_url,
        citation_count=None,
        url=req.url,
    )

    # Dedup BEFORE downloading — per user (same paper in another user's library
    # is not a duplicate for this user).
    arxiv_id = req.source_id if req.source == "arxiv" else None
    existing = db.find_duplicate(req.title, doi=req.doi, arxiv_id=arxiv_id, user_id=user.id)
    if existing:
        return {
            "id": existing.id,
            "title": existing.title,
            "status": "duplicate",
            "message": f"This paper is already in your library: \"{existing.title}\".",
        }

    # Meter before downloading, so a 402 never leaves a fetched file behind.
    user_key = authlib.resolve_user_api_key(user)
    model = _resolve_model_and_meter(user)

    pdf_path = importer.download_pdf(result)
    if not pdf_path:
        raise HTTPException(
            status_code=400,
            detail="PDF download failed. The paper may not have an open-access PDF.",
        )

    # Ingest into library (removes the downloaded file when done)
    try:
        paper = agent.ingest_pdf(pdf_path, filename=pdf_path.name, api_key=user_key,
                                 model=model, user_id=user.id)
    except PDFRejected as e:
        raise HTTPException(status_code=e.status_code, detail=e.message) from None

    # Update metadata from the source (better than what PDF extraction finds),
    # and stamp ownership in the same write.
    db.update_imported_paper(
        paper.id, title=req.title, authors=req.authors,
        abstract=_normalize_abstract(req.abstract), year=req.year,
        source=req.source, doi=req.doi, arxiv_id=arxiv_id, user_id=user.id,
    )

    # Analyze in background
    background_tasks.add_task(_in_job_thread, _analyze_paper_bg, paper.id, user_key, model)
    _invalidate_library_caches()

    return {
        "id": paper.id,
        "title": req.title,
        "status": "analyzing",
        "message": "Paper imported and queued for analysis.",
    }


# ── Monitor ──────────────────────────────────────────────────

def _persisted_digests(user_id: str, topic_names: set[str]) -> list[dict]:
    """Read the persisted monitor_results rows for the given topics and shape
    them into the MonitorDigest payload the frontend expects. Pure DB read."""
    digests = []
    for r in db.get_monitor_results(user_id):
        if r["topic"] not in topic_names:
            continue
        digests.append({
            "topic": r["topic"],
            "papers_found": r["papers_found"],
            "papers_relevant": r["papers_relevant"],
            "scan_time": r["scan_time"],
            "papers": r["scored_papers"],  # already title/authors/url/score/reason
        })
    return digests


def _monitor_scan_bg(job_id: str, topics: list, recipient: str | None,
                      max_per_source: int, relevance_threshold: float,
                      user_id: str, api_key: str | None, model: str):
    try:
        # Memory-bounded path: persists each topic as it goes, so the scan never
        # holds every topic's results at once. We then read the persisted rows
        # back (a cheap DB read) to build the UI payload — this shows results
        # whether or not an email digest was requested.
        _kept, email_sent, email_error, sources_failed = monitor.run_scan_persisted(
            topics=topics,
            user_id=user_id,
            recipient=recipient,
            max_per_source=max_per_source,
            relevance_threshold=relevance_threshold,
            api_key=api_key,
            model=model,
        )
        digests = _persisted_digests(user_id, {t.name for t in topics})
        _finish_job(job_id, {
            "digests": digests,
            "email_requested": bool(recipient),
            "email_sent": email_sent,
            "email_error": email_error,
            "sources_failed": sources_failed,
        })
    except Exception as e:
        _fail_job_from(job_id, e)


@app.post("/api/monitor/scan")
@limiter.limit(settings.rl_monitor)
def monitor_scan(request: Request, req: MonitorRequest,
                 background_tasks: BackgroundTasks,
                 user: User = Depends(authlib.get_current_user)):
    """Run monitoring scan — returns job_id immediately, scans in background."""
    # The digest is sent from the server's mail account, so it may only go to
    # the caller's own addresses — never an arbitrary recipient.
    recipient = (req.email or "").strip() or None
    if recipient:
        if recipient.lower() != user.email.lower():
            raise HTTPException(status_code=400,
                                detail="Digests can only be sent to your account email.")

    topics = [
        MonitorTopic(
            name=t.name,
            keywords=[str(k) for k in t.keywords],
            sources=t.sources,
        )
        for t in req.topics
    ]
    fingerprint = _job_fingerprint(req.model_dump())
    job_id, created, prepared = _start_job(user.id, "monitor_scan", fingerprint, lambda: _key_and_model(user))
    if not created:
        return {"job_id": job_id, "status": "running"}
    api_key, model = prepared
    background_tasks.add_task(
        _in_job_thread, _monitor_scan_bg, job_id, topics, recipient,
        req.max_per_source, req.relevance_threshold,
        user.id, api_key, model,
    )
    return {"job_id": job_id, "status": "running"}


@app.get("/api/monitor/results")
def get_monitor_results(user: User = Depends(authlib.get_current_user)):
    """Latest persisted scan results across all topics — a pure DB read, zero
    external calls. Lets the monitor page render instantly on load and survive
    restarts, instead of re-running a scan every visit."""
    rows = db.get_monitor_results(user.id)
    return {
        "digests": [
            {
                "topic": r["topic"],
                "papers_found": r["papers_found"],
                "papers_relevant": r["papers_relevant"],
                "scan_time": r["scan_time"],
                "papers": r["scored_papers"],
            }
            for r in rows
        ]
    }


@app.get("/api/monitor/topics")
def list_monitor_topics(user: User = Depends(authlib.get_current_user)):
    """Return all saved monitor topics for the current user."""
    topics = db.list_monitor_topics(user.id)
    return [
        {
            "id": t.id,
            "name": t.name,
            "keywords": t.keywords,
            "sources": t.sources,
            "is_active": t.is_active,
            "cadence": t.cadence,
            "last_scanned_at": t.last_scanned_at,
            "created_at": t.created_at,
        }
        for t in topics
    ]


@app.post("/api/monitor/topics")
def create_monitor_topic(
    req: MonitorTopicRequest,
    user: User = Depends(authlib.get_current_user),
):
    """Save a new monitor topic for the current user."""
    valid_sources = {"semantic_scholar", "openalex", "arxiv"}
    sources = [s for s in req.sources if s in valid_sources]
    if not sources:
        sources = ["semantic_scholar", "openalex", "arxiv"]
    keywords = [k.strip() for k in req.keywords if k.strip()]
    if not keywords:
        raise HTTPException(status_code=400, detail="At least one keyword is required.")
    cadence = req.cadence if req.cadence in ("daily", "weekly", "paused") else "daily"
    name = req.name.strip()
    # Scan results are stored per (user, topic name), so a second topic with
    # the same name would silently overwrite the first one's results.
    if any(t.name.strip().lower() == name.lower() for t in db.list_monitor_topics(user.id)):
        raise HTTPException(status_code=409, detail="You already have a topic with this name.")
    topic = db.create_monitor_topic(
        user_id=user.id,
        name=name,
        keywords=keywords,
        sources=sources,
        cadence=cadence,
    )
    return {
        "id": topic.id,
        "name": topic.name,
        "keywords": topic.keywords,
        "sources": topic.sources,
        "is_active": topic.is_active,
        "cadence": topic.cadence,
        "last_scanned_at": topic.last_scanned_at,
        "created_at": topic.created_at,
    }


class TopicUpdateRequest(Body):
    cadence: str | None = Field(None, pattern="^(daily|weekly|paused)$")
    is_active: bool | None = None


@app.patch("/api/monitor/topics/{topic_id}")
def update_monitor_topic(
    topic_id: str, req: TopicUpdateRequest,
    user: User = Depends(authlib.get_current_user),
):
    """Update a topic's scan cadence (daily/weekly/paused) and/or active state."""
    ok = db.update_monitor_topic(topic_id, user.id, cadence=req.cadence, is_active=req.is_active)
    if not ok:
        raise HTTPException(status_code=404, detail="Topic not found.")
    return {"status": "updated", "id": topic_id}


@app.delete("/api/monitor/topics/{topic_id}")
def delete_monitor_topic(
    topic_id: str,
    user: User = Depends(authlib.get_current_user),
):
    """Delete a saved monitor topic. Returns 404 if not found or not owned."""
    deleted = db.delete_monitor_topic(topic_id, user.id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Topic not found.")
    return {"status": "deleted", "id": topic_id}


# ── Followed authors + citation/author alerts ─────────────────────────────────

class FollowAuthorRequest(Body):
    name: str = Field(..., min_length=1, max_length=120)


@app.get("/api/monitor/authors")
def list_followed_authors(user: User = Depends(authlib.get_current_user)):
    return {"authors": db.list_followed_authors(user.id)}


@app.post("/api/monitor/authors")
def follow_author(req: FollowAuthorRequest, user: User = Depends(authlib.get_current_user)):
    created = db.add_followed_author(user.id, req.name)
    return {"name": req.name.strip(), "created": created}


@app.delete("/api/monitor/authors/{name:path}")
def unfollow_author(name: str, user: User = Depends(authlib.get_current_user)):
    deleted = db.remove_followed_author(user.id, name)
    if not deleted:
        raise HTTPException(status_code=404, detail="Author not followed.")
    return {"status": "removed", "name": name}


def _citations_bg(job_id: str, user_id: str):
    try:
        groups = monitor.scan_citations(user_id)
        _finish_job(job_id, {"groups": groups})
    except Exception as e:  # noqa: BLE001
        _fail_job_from(job_id, e)


@app.post("/api/monitor/citations")
@limiter.limit(settings.rl_monitor)
def scan_citations(request: Request, background_tasks: BackgroundTasks,
                   user: User = Depends(authlib.get_current_user)):
    """Find recent papers citing the user's library — background job."""
    job_id, created, _ = _start_job(user.id, "citations")
    if not created:
        return {"job_id": job_id, "status": "running"}
    background_tasks.add_task(_in_job_thread, _citations_bg, job_id, user.id)
    return {"job_id": job_id, "status": "running"}


def _author_scan_bg(job_id: str, user_id: str):
    try:
        groups = monitor.scan_authors(user_id)
        _finish_job(job_id, {"groups": groups})
    except Exception as e:  # noqa: BLE001
        _fail_job_from(job_id, e)


@app.post("/api/monitor/author-scan")
@limiter.limit(settings.rl_monitor)
def scan_authors(request: Request, background_tasks: BackgroundTasks,
                 user: User = Depends(authlib.get_current_user)):
    """Find new papers by followed authors — background job."""
    job_id, created, _ = _start_job(user.id, "author_scan")
    if not created:
        return {"job_id": job_id, "status": "running"}
    background_tasks.add_task(_in_job_thread, _author_scan_bg, job_id, user.id)
    return {"job_id": job_id, "status": "running"}


@app.post("/api/monitor/test-digest")
@limiter.limit(settings.rl_test_digest)
def test_digest(request: Request, user: User = Depends(authlib.get_current_user)):
    """
    Immediately trigger the scheduled digest for the current user.
    Sends to the account email when digests are on (digest_email set).
    Returns 400 if digests are off or no active topics exist.
    Used to verify Gmail SMTP is working without waiting for 9am UTC.
    """
    if not user.digest_email:
        raise HTTPException(
            status_code=400,
            detail="No digest email set. Go to Settings and add your email first."
        )
    topics_rows = db.list_monitor_topics(user.id)
    active = [t for t in topics_rows if t.is_active]
    if not active:
        raise HTTPException(
            status_code=400,
            detail="No active monitor topics. Add a topic on the Monitor page first."
        )
    monitor_topics = [
        MonitorTopic(name=t.name, keywords=t.keywords, sources=t.sources)
        for t in active
    ]
    try:
        results, email_sent, email_error, sources_failed = monitor.run_full_scan(
            topics=monitor_topics,
            recipient=user.digest_recipient,
            user_id=user.id,
            api_key=authlib.resolve_user_api_key(user),
            model=_resolve_model_and_meter(user),
        )
        for t in active:
            db.update_topic_scanned_at(t.id)
        return {
            "status": "ok",
            "email_sent": email_sent,
            "email_error": email_error,
            "topics_scanned": len(active),
            "papers_found": sum(r.papers_found for r in results),
            "papers_relevant": sum(r.papers_relevant for r in results),
            "sources_failed": sources_failed,
        }
    except Exception as e:
        log.warning(f"[test-digest] {e}")
        raise HTTPException(status_code=500, detail="Digest failed. Check server logs.") from e


@app.get("/api/monitor/email")
def monitor_email(user: User = Depends(authlib.get_current_user)):
    """Whether digests can be sent from here, so the page doesn't promise one that won't come."""
    return {"problem": email_problem()}


# ── Knowledge Graph ──────────────────────────────────────────

class GraphRequest(Body):
    paper_ids: list[str] | None = Field(None, max_length=MAX_SCOPE_IDS)
    similarity_threshold: float = Field(0.40, ge=0.0, le=1.0)
    max_pairs: int = Field(120, ge=1, le=500)
    compute: bool = False


class _PaperRef(NamedTuple):
    id: str
    title: str


def _build_graph_readonly(papers: list[_PaperRef]):
    """
    Assemble the graph from the persisted relationships table — no agent
    calls, no LLM, no writes. This is the same data the conflict map and
    hypothesis grounding read, so all three stay consistent.

    Claims come from db.get_claims_for_paper (pure DB read). Edges come from
    db.list_relationships scoped to the selected papers. Every paper that has
    a relationship is represented; papers with no detected relationships
    simply have no nodes (same as before — isolated claims are hidden).
    """
    scope_ids = [p.id for p in papers]
    titles = {p.id: p.title for p in papers}

    # Claim lookup: id -> (claim object, paper title). One batched DB read.
    claim_by_id = {}
    for pid, claims in db.get_claims_for_papers(scope_ids).items():
        for c in claims:
            claim_by_id[c.id] = (c, titles.get(pid, "Unknown paper"))

    # strict: both endpoints must be in scope (checked again below per claim).
    rels = db.list_relationships(paper_ids=scope_ids, strict=True)

    edges = []
    connected_claim_ids = set()
    for r in rels:
        if r.relationship in ("error", "unrelated"):
            continue
        # Both endpoints must resolve to claims inside our scope.
        if r.claim_lo not in claim_by_id or r.claim_hi not in claim_by_id:
            continue
        edges.append({
            "source": r.claim_lo,
            "target": r.claim_hi,
            "relationship": r.relationship,
            "category": r.category,
            "similarity": round(r.similarity or 0.0, 3),
            "explanation": r.explanation,
        })
        connected_claim_ids.add(r.claim_lo)
        connected_claim_ids.add(r.claim_hi)

    degree: dict[str, int] = {}
    for e in edges:
        degree[e["source"]] = degree.get(e["source"], 0) + 1
        degree[e["target"]] = degree.get(e["target"], 0) + 1

    nodes = []
    for cid in connected_claim_ids:
        c, title = claim_by_id[cid]
        nodes.append({
            "id": c.id,
            "claim": c.text,
            "paper_id": c.paper_id,
            "paper_title": title,
            "section": c.section,
            "confidence": c.confidence,
            "degree": degree.get(c.id, 0),
        })

    return {
        "nodes": nodes,
        "edges": edges,
        "papers": [{"id": p.id, "title": p.title} for p in papers],
    }


def _build_graph_compute(req, papers, api_key: str | None = None, model: str | None = None):
    """
    Live pipeline: judge pairs and write them through to the relationships
    table. This is the original behaviour, preserved behind compute=true.

    Coverage guarantee: after selecting the top-N pairs by similarity, we
    check which papers have zero representation and inject their single best
    pair regardless of score, so every paper with claims appears.

    Cost note: judge_pair() reads from the DB cache first. Pairs already
    judged by a previous scan are cache hits; only genuinely new pairs fire
    the LLM judge (and get persisted, moving the relationships watermark).
    """
    # Claims: cached rows in one query; LLM extraction (concurrent) only for
    # papers that have none yet.
    all_claims = contradiction_agent.claims_for_papers([p.id for p in papers], api_key, model)

    if len(all_claims) < 2:
        return {"nodes": [], "edges": [], "papers": [{"id": p.id, "title": p.title} for p in papers]}

    # Find cross-paper pairs sorted by similarity descending
    all_pairs = contradiction_agent.find_claim_pairs(all_claims, req.similarity_threshold)

    # Select top-N pairs, then apply per-paper fairness guarantee:
    # any paper not yet represented gets its single best pair added back in.
    selected = list(all_pairs[: req.max_pairs])
    represented_papers = set()
    for pair in selected:
        represented_papers.add(pair.claim_a.paper_id)
        represented_papers.add(pair.claim_b.paper_id)

    # All pairs sorted by similarity (best first) for fairness injection
    all_pairs_by_paper: dict[str, list] = {}
    for pair in all_pairs:
        for pid in [pair.claim_a.paper_id, pair.claim_b.paper_id]:
            all_pairs_by_paper.setdefault(pid, []).append(pair)

    # Inject the best pair for any unrepresented paper — only if a cross-paper
    # pair exists for it at all (some papers may have no similar claims to others)
    for paper in papers:
        if paper.id not in represented_papers:
            candidates = all_pairs_by_paper.get(paper.id, [])
            if candidates:
                best = candidates[0]
                if best not in selected:
                    selected.append(best)
                    represented_papers.add(best.claim_a.paper_id)
                    represented_papers.add(best.claim_b.paper_id)

    # Judge each selected pair (DB cache hit for most; LLM only for new pairs)
    edges = []
    connected_claim_ids = set()
    for pair in selected:
        result = contradiction_agent.judge_pair(pair, api_key=api_key, model=model)
        if result.relationship == "error":
            continue
        edges.append({
            "source": pair.claim_a.id,
            "target": pair.claim_b.id,
            "relationship": result.relationship,
            "category": result.category,
            "similarity": round(pair.similarity, 3),
            "explanation": result.explanation,
        })
        connected_claim_ids.add(pair.claim_a.id)
        connected_claim_ids.add(pair.claim_b.id)

    # The compute path may have written new relationships via judge_pair.
    # Invalidate the insight cache so the dashboard and research wire reflect
    # them immediately — same contract as the contradiction scan endpoint.
    # Without this, expanding the graph can surface contradictions that the
    # dashboard's "top contradiction" card never sees (stale cache).
    _invalidate_library_caches()

    # Degree count for node sizing
    degree: dict[str, int] = {}
    for e in edges:
        degree[e["source"]] = degree.get(e["source"], 0) + 1
        degree[e["target"]] = degree.get(e["target"], 0) + 1

    nodes = [
        {
            "id": c.id,
            "claim": c.text,
            "paper_id": c.paper_id,
            "paper_title": c.paper_title,
            "section": c.section,
            "confidence": c.confidence,
            "degree": degree.get(c.id, 0),
        }
        for c in all_claims
        if c.id in connected_claim_ids
    ]

    return {
        "nodes": nodes,
        "edges": edges,
        "papers": [{"id": p.id, "title": p.title} for p in papers],
    }


@app.post("/api/graph")
@limiter.limit(settings.rl_graph)
def build_graph(request: Request, req: GraphRequest, user: User = Depends(authlib.get_current_user)):
    """
    Assemble a claim-level knowledge graph.

    Nodes  = claims extracted from papers (the atomic unit).
    Edges  = relationships between claims (contradiction/support/nuance).

    Read-only by default (compute=false): edges come straight from the
    persisted relationships table — zero LLM calls, no writes, and the
    relationships watermark never moves, so viewing the graph will not
    invalidate the hypothesis cache. This keeps the graph, the conflict
    map, and the hypothesis grounding consistent with one another.

    Pass compute=true to run the live two-stage pipeline (judges new pairs,
    writes them through, applies the per-paper fairness guarantee). Use that
    only when deliberately expanding coverage.
    """
    scope = _scope_ids(user, req.paper_ids)
    if len(scope) < 2:
        return {"nodes": [], "edges": [], "papers": []}
    # Only ids + titles are needed here — don't load every paper's full text.
    titles = db.get_paper_titles(scope)
    papers = [_PaperRef(pid, titles[pid]) for pid in scope if pid in titles]

    if len(papers) < 2:
        return {"nodes": [], "edges": [], "papers": []}

    if req.compute and not authlib.is_demo_user(user):  # the demo never spends tokens
        return _build_graph_compute(req, papers, authlib.resolve_user_api_key(user), _resolve_model_and_meter(user))
    return _build_graph_readonly(papers)


# ── Clusters ──────────────────────────────────────────────────────────────────

class ClusterRequest(Body):
    paper_ids: list[str] | None = Field(None, max_length=MAX_SCOPE_IDS)


def _cluster_bg(job_id: str, scope: list[str], api_key: str | None, model: str, user_id: str):
    try:
        clusters = contradiction_agent.detect_clusters(
            paper_ids=scope,
            user_id=user_id,
            api_key=api_key,
            model=model,
        )
        _finish_job(job_id, [
            {
                "id": c.id,
                "name": c.name,
                "research_question": c.research_question,
                "description": c.description,
                "claim_ids": c.claim_ids,
                "relationship_ids": c.relationship_ids,
                "contradiction_count": c.contradiction_count,
                "support_count": c.support_count,
                "nuance_count": c.nuance_count,
                "paper_count": c.paper_count,
                "created_at": c.created_at,
            }
            for c in clusters
        ])
    except Exception as e:
        _fail_job_from(job_id, e)


@app.get("/api/graph/clusters")
def list_clusters(user: User = Depends(authlib.get_current_user)):
    """Return detected debate clusters for this user — pure DB read."""
    clusters = db.list_clusters(user.id)
    return [
        {
            "id": c.id,
            "name": c.name,
            "research_question": c.research_question,
            "description": c.description,
            "claim_ids": c.claim_ids,
            "relationship_ids": c.relationship_ids,
            "contradiction_count": c.contradiction_count,
            "support_count": c.support_count,
            "nuance_count": c.nuance_count,
            "paper_count": c.paper_count,
            "created_at": c.created_at,
        }
        for c in clusters
    ]


@app.post("/api/graph/clusters")
@limiter.limit(settings.rl_contradictions)
def detect_clusters(request: Request, req: ClusterRequest,
                    background_tasks: BackgroundTasks,
                    user: User = Depends(authlib.get_current_user)):
    """Detect and name debate clusters from existing relationships. Background job."""
    scope = _scope_ids(user, req.paper_ids)
    if not scope:
        return {"job_id": None, "status": "done", "result": []}
    fingerprint = _job_fingerprint(req.model_dump(), sorted(scope))
    job_id, created, prepared = _start_job(user.id, "clusters", fingerprint, lambda: _key_and_model(user))
    if not created:
        return {"job_id": job_id, "status": "running"}
    api_key, model = prepared
    background_tasks.add_task(_in_job_thread, _cluster_bg, job_id, scope, api_key, model, user.id)
    return {"job_id": job_id, "status": "running"}



# ── Insight Feed ─────────────────────────────────────────────

class InsightRequest(Body):
    paper_ids: list[str] | None = Field(None, max_length=MAX_SCOPE_IDS)
    limit: int = Field(30, ge=1, le=200)


@app.post("/api/insights")
@limiter.limit(settings.rl_insights)
def insight_feed(request: Request, req: InsightRequest, user: User = Depends(authlib.get_current_user)):
    """
    Synthesize a stream of typed insights from existing agent outputs.

    Sources:
      - newest papers         → new_paper insights
      - research_gaps analyses → gap insights
      - relationships table   → contradiction / consensus insights (zero LLM calls)

    Cache: assembled list is cached in-process for _INSIGHT_CACHE_TTL seconds
    (default 2 hours). Invalidated immediately on any paper add or delete so
    the feed always reflects the current library state after writes.
    """

    # ── Cache read ────────────────────────────────────────────
    now = _time.time()
    _entry = _insight_cache.get(user.id)
    if _entry is not None and (now - _entry["ts"]) < _INSIGHT_CACHE_TTL:
        return _entry["payload"][: req.limit]

    owned = _owned_ids(user)

    # ── Assemble insights (all DB reads, zero LLM calls) ─────
    insights = []

    # Newest papers
    papers = db.list_papers(limit=10, user_id=user.id)
    for p in papers[:5]:
        insights.append({
            "id": str(uuid.uuid4()),
            "type": "new_paper",
            "headline": p.title,
            "claim": "",
            "detail": (p.abstract or "")[:400],
            "papers": [p.title],
            "created_at": p.created_at,
        })

    def _truncate(s: str, n: int) -> str:
        """Word-boundary truncation — avoids cutting headlines mid-word."""
        if len(s) <= n:
            return s
        cut = s[:n].rsplit(" ", 1)[0]
        return cut + "…"


    # Contradiction / consensus / nuance insights — from the relationships table.
    try:
        cached_rels = db.list_relationships(paper_ids=owned) if owned else []
        # Build paper ID → title map in one DB call.
        # Relationships store paper_a/paper_b as paper IDs so we use
        # title_map directly instead of the old claim_id → title loop
        # which opened N DB connections (one per paper).
        title_map = db.paper_title_map(user.id)

        def _strip_paper_prefix(sentence: str, title_a: str, title_b: str) -> str:
            """
            The explanation's first sentence usually leads with a paper title
            ("<Paper> reports that ..."). The paper names are already shown in
            the papers chip, so repeating them in the headline is redundant.
            Strip a leading paper-title prefix (plus a reporting verb) so the
            headline leads with the actual finding.
            """
            s = sentence
            for title in (title_a, title_b):
                if title and title != "Unknown paper" and s.startswith(title):
                    s = s[len(title):].lstrip(" :-—")
                    # Drop a leading reporting verb so it reads cleanly.
                    for verb in ("reports that ", "documents that ", "establishes that ",
                                 "finds that ", "shows that ", "demonstrates that ",
                                 "identifies that ", "reports ", "documents ", "finds ",
                                 "shows ", "establishes "):
                        if s.lower().startswith(verb):
                            s = s[len(verb):]
                            break
                    break
            # Capitalise first letter if we stripped into a lowercase start.
            return s[:1].upper() + s[1:] if s else sentence

        for rel in cached_rels:
            if rel.relationship in ("error", "unrelated"):
                continue

            ta = title_map.get(rel.paper_a, "Unknown paper")
            tb = title_map.get(rel.paper_b, "Unknown paper")
            explanation = rel.explanation or ""
            first_sentence = explanation.split(".")[0].strip() if explanation else ""
            first_sentence = _strip_paper_prefix(first_sentence, ta, tb)

            if rel.relationship == "contradiction":
                headline = (_truncate(first_sentence, 120) if first_sentence
                            else f"Conflicting findings between {ta[:40]} and {tb[:40]}")
                insights.append({
                    "id": rel.id, "type": "contradiction", "headline": headline,
                    "claim": "", "detail": explanation,
                    "papers": [ta, tb], "created_at": rel.created_at,
                })
            elif rel.relationship == "support":
                headline = (_truncate(first_sentence, 120) if first_sentence
                            else f"Converging evidence across {ta[:40]} and {tb[:40]}")
                insights.append({
                    "id": rel.id, "type": "consensus", "headline": headline,
                    "claim": "", "detail": explanation,
                    "papers": [ta, tb], "created_at": rel.created_at,
                })
            elif rel.relationship == "nuance":
                if len(explanation) > 80:
                    headline = (_truncate(first_sentence, 120) if first_sentence
                                else f"Boundary condition between {ta[:40]} and {tb[:40]}")
                    insights.append({
                        "id": rel.id, "type": "gap", "headline": headline,
                        "claim": "", "detail": explanation,
                        "papers": [ta, tb], "created_at": rel.created_at,
                    })
    except Exception as e:
        log.warning(f"Insight relationship read skipped: {e}")

    # Gap insights from research_gaps analyses (one batched DB call). These are
    # deliberately NOT deduped against papers already in relationship cards:
    # once a library has been scanned nearly every paper is in some
    # relationship, so that dedup left the dashboard with no gap insight at all.
    gap_paper_ids = [p.id for p in papers[:8]]
    gap_analyses_map = db.get_analyses_for_papers(gap_paper_ids)
    gap_paper_map = {p.id: p for p in papers[:8]}
    for pid, analyses in gap_analyses_map.items():
        p = gap_paper_map.get(pid)
        if not p:
            continue
        for a in analyses:
            if a.analysis_type == "research_gaps" and a.content:
                lines = [ln.strip() for ln in a.content.strip().split("\n") if ln.strip()]
                first = lines[0][:180] if lines else ""
                # Fix Windows-1252 mojibake stored by older pipeline runs
                first = (first
                         .replace('\u00e2\u20ac\u00a6', '\u2026')  # ae... -> ...
                         .replace('\u00e2\u20ac\u2122', '\u2019')  # ae(tm) -> '
                         .replace('\u00e2\u20ac\u0153', '\u201c')  # aeoelig -> ldquo
                         .replace('\u00e2\u20ac\u201d', '\u2014')  # ae'' -> mdash
                         )
                insights.append({
                    "id": str(uuid.uuid4()),
                    "type": "gap",
                    "headline": first,
                    "claim": "",
                    "detail": a.content[:600],
                    "papers": [p.title],
                    "created_at": p.created_at,
                })
                break

    # Order the feed by signal priority, newest-first within each type.
    # Contradictions are the highest-value signal and must never be buried by a
    # large volume of lower-signal nuance/gap insights — otherwise a limit-
    # capped consumer (e.g. the dashboard's top-contradiction card) misses them.
    #
    # Two stable sorts: first by recency (newest first), then by type priority.
    # Python's sort is stable, so the recency order is preserved within each
    # priority group.
    _TYPE_PRIORITY = {
        "contradiction": 0,
        "gap": 1,
        "consensus": 2,
        "hypothesis": 3,
        "new_paper": 4,
    }
    insights.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    insights.sort(key=lambda x: _TYPE_PRIORITY.get(x.get("type", ""), 9))

    # ── Cache write ──────────────────────────────────────────────────────────
    _insight_cache[user.id] = {"payload": insights, "ts": _time.time()}

    return insights[: req.limit]


# ── Batch upload ──────────────────────────────────────────────────────────────

@app.post("/api/papers/upload-batch")
@limiter.limit(settings.rl_upload_batch)
async def upload_papers_batch(
    request: Request,
    files: list[UploadFile] = File(...),
    background_tasks: BackgroundTasks = BackgroundTasks(),
    user: User = Depends(authlib.get_current_user),
):
    """Upload multiple PDFs in one request. Each file is ingested and queued
    for analysis. Returns a per-file result list with status and paper id."""
    if not files:
        raise HTTPException(status_code=400, detail="No files provided.")
    if len(files) > MAX_BATCH_FILES:
        raise HTTPException(status_code=400, detail=f"Maximum {MAX_BATCH_FILES} files per batch.")

    results = []
    user_key = authlib.resolve_user_api_key(user)

    for file in files:
        name = file.filename or "unknown"
        try:
            content = await _read_pdf_upload(file)
            model = await run_in_threadpool(_resolve_model_and_meter, user)
            status, paper = await _in_job_thread(
                _ingest_upload, content, file.filename, user, user_key, model)
        except _UploadRejected as e:
            results.append({"filename": name, "status": "error", "message": e.message})
            continue
        except HTTPException as e:
            results.append({"filename": name, "status": "error", "message": str(e.detail)})
            continue
        except Exception as e:  # noqa: BLE001 — one bad file mustn't sink the batch
            log.warning(f"[upload-batch] {name}: {type(e).__name__}: {e}")
            results.append({"filename": name, "status": "error",
                            "message": "Could not process this file."})
            continue

        if status == "duplicate":
            results.append({"filename": name, "status": "duplicate",
                            "id": paper.id, "title": paper.title,
                            "message": f"Already in library: \"{paper.title}\""})
            continue
        background_tasks.add_task(_in_job_thread, _analyze_paper_bg, paper.id, user_key, model)
        results.append({"filename": name, "status": "analyzing",
                        "id": paper.id, "title": paper.title})

    _invalidate_library_caches()
    return {"results": results, "total": len(results),
            "queued": sum(1 for r in results if r["status"] == "analyzing")}


# ── Tags ──────────────────────────────────────────────────────────────────────

class TagRequest(Body):
    tag: str = Field(..., min_length=1, max_length=50)


@app.get("/api/tags")
def list_tags(user: User = Depends(authlib.get_current_user)):
    """Return all distinct tags used by this user."""
    return {"tags": db.get_all_user_tags(user.id)}


@app.post("/api/papers/{paper_id}/tags")
def add_tag(paper_id: str, req: TagRequest,
            user: User = Depends(authlib.get_current_user)):
    _require_owned_paper(paper_id, user)
    created = db.add_paper_tag(paper_id, user.id, req.tag)
    return {"tag": req.tag.strip().lower(), "created": created}


@app.delete("/api/papers/{paper_id}/tags/{tag}")
def remove_tag(paper_id: str, tag: str,
               user: User = Depends(authlib.get_current_user)):
    _require_owned_paper(paper_id, user)
    deleted = db.remove_paper_tag(paper_id, user.id, tag)
    return {"tag": tag, "deleted": deleted}


# ── Citation export ───────────────────────────────────────────────────────────

from fastapi.responses import PlainTextResponse


def _bib(text: str) -> str:
    """Plain text for a BibTeX field: LaTeX's special characters escaped, and braces dropped,
    since one without its partner breaks every entry after it."""
    text = " ".join(text.replace("\\", " ").replace("{", "").replace("}", "").split())
    return re.sub(r"([&%$#_])", r"\\\1", text)


def _format_bibtex(paper) -> str:
    # split() of a blank author or title is [], so fall back instead of indexing it.
    surname = (paper.authors[0].split() or ["Unknown"])[-1] if paper.authors else "Unknown"
    key = re.sub(r"[^a-zA-Z0-9]", "", surname)
    key += str(paper.year or "")
    key += re.sub(r"[^a-zA-Z0-9]", "", ((paper.title or "").split() or [""])[0])
    authors_str = " and ".join(_bib(a) for a in paper.authors) if paper.authors else "Unknown"
    lines = [
        f"@article{{{key},",
        f'  title = {{{_bib(paper.title or "")}}},',
        f'  author = {{{authors_str}}},',
    ]
    if paper.year:
        lines.append(f'  year = {{{paper.year}}},')
    if paper.doi:
        lines.append(f'  doi = {{{paper.doi}}},')
    if paper.arxiv_id:
        lines.append(f'  eprint = {{{paper.arxiv_id}}},')
        lines.append('  archivePrefix = {arXiv},')
    if paper.abstract:
        lines.append(f'  abstract = {{{_bib(paper.abstract[:400])}}},')
    lines.append("}")
    return "\n".join(lines)


def _format_ris(paper) -> str:
    lines = ["TY  - JOUR"]
    lines.append(f"TI  - {paper.title or ''}")
    for a in (paper.authors or []):
        lines.append(f"AU  - {a}")
    if paper.year:
        lines.append(f"PY  - {paper.year}")
    if paper.doi:
        lines.append(f"DO  - {paper.doi}")
    if paper.arxiv_id:
        lines.append(f"AN  - {paper.arxiv_id}")
    if paper.abstract:
        lines.append(f"AB  - {paper.abstract[:400]}")
    lines.append("ER  - ")
    return "\n".join(lines)


def _author_last_first(name: str) -> str:
    parts = name.strip().split()
    if len(parts) <= 1:
        return name
    return f"{parts[-1]}, {' '.join(parts[:-1])}"


def _format_apa(paper) -> str:
    authors = paper.authors or []
    if not authors:
        author_str = "Unknown Author"
    elif len(authors) == 1:
        author_str = _author_last_first(authors[0])
    elif len(authors) <= 6:
        parts = [_author_last_first(a) for a in authors]
        author_str = ", ".join(parts[:-1]) + ", & " + parts[-1]
    else:
        parts = [_author_last_first(a) for a in authors[:6]]
        author_str = ", ".join(parts) + ", ... " + _author_last_first(authors[-1])

    year = f"({paper.year})" if paper.year else "(n.d.)"
    title = paper.title or "Untitled"
    doi_part = f" https://doi.org/{paper.doi}" if paper.doi else (
        f" https://arxiv.org/abs/{paper.arxiv_id}" if paper.arxiv_id else ""
    )
    return f"{author_str}. {year}. {title}.{doi_part}"


def _format_chicago(paper) -> str:
    authors = paper.authors or []
    if not authors:
        author_str = "Unknown Author"
    elif len(authors) == 1:
        author_str = _author_last_first(authors[0])
    elif len(authors) <= 3:
        first = _author_last_first(authors[0])
        rest = ", ".join(authors[1:])
        author_str = f"{first}, {rest}"
    else:
        author_str = _author_last_first(authors[0]) + " et al."

    year = paper.year or "n.d."
    title = paper.title or "Untitled"
    doi_part = f" https://doi.org/{paper.doi}." if paper.doi else (
        f" https://arxiv.org/abs/{paper.arxiv_id}." if paper.arxiv_id else "."
    )
    return f'{author_str}. "{title}." {year}.{doi_part}'


def _format_mla(paper) -> str:
    authors = paper.authors or []
    if not authors:
        author_str = "Unknown Author"
    elif len(authors) == 1:
        author_str = _author_last_first(authors[0])
    elif len(authors) == 2:
        author_str = f"{_author_last_first(authors[0])}, and {authors[1]}"
    else:
        author_str = _author_last_first(authors[0]) + ", et al."

    title = paper.title or "Untitled"
    year = paper.year or "n.d."
    doi_part = f" {paper.doi}." if paper.doi else (
        f" arxiv.org/abs/{paper.arxiv_id}." if paper.arxiv_id else "."
    )
    return f'{author_str}. "{title}." {year}.{doi_part}'


@app.get("/api/papers/{paper_id}/export")
def export_paper_citation(
    paper_id: str,
    fmt: str = Query("bibtex", alias="format", pattern="^(bibtex|ris|apa|chicago|mla)$"),
    user: User = Depends(authlib.get_current_user),
):
    paper = _require_owned_paper(paper_id, user)
    safe_title = re.sub(r"[^a-zA-Z0-9_-]", "_", paper.title[:40])
    if fmt == "ris":
        content = _format_ris(paper)
        media_type = "application/x-research-info-systems"
        filename = f"{safe_title}.ris"
    elif fmt == "apa":
        content = _format_apa(paper)
        media_type = "text/plain; charset=utf-8"
        filename = f"{safe_title}_apa.txt"
    elif fmt == "chicago":
        content = _format_chicago(paper)
        media_type = "text/plain; charset=utf-8"
        filename = f"{safe_title}_chicago.txt"
    elif fmt == "mla":
        content = _format_mla(paper)
        media_type = "text/plain; charset=utf-8"
        filename = f"{safe_title}_mla.txt"
    else:
        content = _format_bibtex(paper)
        media_type = "application/x-bibtex"
        filename = f"{safe_title}.bib"
    return PlainTextResponse(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── Contradiction feedback ────────────────────────────────────────────────────

class FeedbackRequest(Body):
    verdict: str = Field(..., pattern="^(agree|disagree|flag)$")


@app.post("/api/contradictions/{rel_id}/feedback")
@limiter.limit(settings.rl_feedback)
def contradiction_feedback(
    request: Request, rel_id: str, req: FeedbackRequest,
    user: User = Depends(authlib.get_current_user),
):
    updated = db.set_relationship_feedback(rel_id, user.id, req.verdict)
    if not updated:
        raise HTTPException(status_code=404, detail="Relationship not found.")
    return {"id": rel_id, "verdict": req.verdict}


# ── Hypothesis feedback ───────────────────────────────────────────────────────

class HypFeedbackRequest(Body):
    # None clears the vote (toggle off); otherwise up/down.
    verdict: str | None = Field(None, pattern="^(up|down)$")


@app.get("/api/hypotheses/feedback")
def list_hypothesis_feedback(user: User = Depends(authlib.get_current_user)):
    """Return the user's 👍/👎 votes as {hypothesis_id: verdict}. Pure DB read."""
    return db.get_hypothesis_feedback(user.id)


@app.post("/api/hypotheses/{hyp_id}/feedback")
@limiter.limit(settings.rl_feedback)
def hypothesis_feedback(
    request: Request, hyp_id: str, req: HypFeedbackRequest,
    user: User = Depends(authlib.get_current_user),
):
    """Persist (or clear) a vote on a hypothesis, server-side per user."""
    db.set_hypothesis_feedback(user.id, hyp_id, req.verdict)
    return {"id": hyp_id, "verdict": req.verdict}


# ── Export reports ────────────────────────────────────────────────────────────

@app.get("/api/contradictions/export")
def export_contradictions(
    fmt: str = Query("markdown", alias="format", pattern="^(markdown|json)$"),
    user: User = Depends(authlib.get_current_user),
):
    """Export the full contradiction report as Markdown or JSON."""
    owned = _owned_ids(user)
    if not owned:
        raise HTTPException(status_code=404, detail="No papers in library.")
    rels = db.list_relationships(paper_ids=owned, strict=True)
    title_map = db.paper_title_map(user.id)
    claims_by_paper = db.get_claims_for_papers(list(title_map.keys()))
    claim_by_id = {}
    claim_paper_title = {}
    for pid, ptitle in title_map.items():
        for c in claims_by_paper.get(pid, []):
            claim_by_id[c.id] = c
            claim_paper_title[c.id] = ptitle

    entries = []
    for r in rels:
        if r.relationship in ("error", "unrelated"):
            continue
        a = claim_by_id.get(r.claim_lo)
        b = claim_by_id.get(r.claim_hi)
        if not a or not b:
            continue
        entries.append({
            "id": r.id, "relationship": r.relationship, "category": r.category,
            "explanation": r.explanation, "resolution": r.resolution,
            "stronger_evidence": r.stronger_evidence,
            "paper_a": claim_paper_title.get(a.id, ""), "claim_a": a.text,
            "paper_b": claim_paper_title.get(b.id, ""), "claim_b": b.text,
            "your_label": r.user_label, "your_note": r.user_note, "your_feedback": r.user_feedback,
            "created_at": r.created_at,
        })

    if fmt == "json":
        return JSONResponse(content=entries)

    # Markdown
    lines = ["# ScholarLens — Contradiction Report", ""]
    rel_order = {"contradiction": "Contradictions", "nuance": "Nuances", "support": "Supporting Pairs"}
    for rel_type, heading in rel_order.items():
        group = [e for e in entries if e["relationship"] == rel_type]
        if not group:
            continue
        lines += [f"## {heading}", ""]
        for i, e in enumerate(group, 1):
            lines += [
                f"### {i}. {e['paper_a']} ↔ {e['paper_b']}",
                f"**Category:** {e['category'] or 'N/A'}",
                "",
                *([f"**Your label:** {e['your_label']}", ""] if e["your_label"] else []),
                *([f"**Your note:** {e['your_note']}", ""] if e["your_note"] else []),
                f"**Claim A ({e['paper_a']}):** {e['claim_a']}",
                "",
                f"**Claim B ({e['paper_b']}):** {e['claim_b']}",
                "",
                f"**Analysis:** {e['explanation']}",
                "",
                f"**Resolution:** {e['resolution'] or 'N/A'}",
                "",
                f"**Stronger evidence:** {e['stronger_evidence'] or 'N/A'}",
                "",
                "---",
                "",
            ]
    md = "\n".join(lines)
    return PlainTextResponse(
        content=md, media_type="text/markdown",
        headers={"Content-Disposition": 'attachment; filename="contradictions.md"'},
    )


@app.get("/api/hypotheses/export")
def export_hypotheses(
    fmt: str = Query("markdown", alias="format", pattern="^(markdown|json)$"),
    user: User = Depends(authlib.get_current_user),
):
    """Export the hypothesis report as Markdown or JSON."""
    hypotheses = _latest_hypotheses(user)
    if not hypotheses:
        raise HTTPException(status_code=404, detail="No hypotheses generated yet.")

    if fmt == "json":
        return JSONResponse(content=hypotheses)

    lines = ["# ScholarLens — Hypothesis Report", ""]
    for i, h in enumerate(hypotheses, 1):
        lines += [
            f"## Hypothesis {i}",
            "",
            f"**Statement:** {h.get('statement', '')}",
            "",
            f"**Rationale:** {h.get('rationale', '')}",
            "",
            f"**Novelty:** {h.get('novelty_tier', 'unknown')} (score: {round(h.get('novelty_score') or 0, 3)})",
            "",
            f"**Methodology:** {h.get('methodology', '')}",
            "",
        ]
        challenges = h.get("challenges", [])
        if challenges:
            lines.append("**Challenges:**")
            for c in challenges:
                lines.append(f"- {c}")
            lines.append("")
        papers = h.get("supporting_papers", [])
        if papers:
            lines.append("**Supporting papers:**")
            for p in papers:
                lines.append(f"- {p.get('title', '')} — {p.get('relevant_finding', '')}")
            lines.append("")
        lines += ["---", ""]
    md = "\n".join(lines)
    return PlainTextResponse(
        content=md, media_type="text/markdown",
        headers={"Content-Disposition": 'attachment; filename="hypotheses.md"'},
    )


# ── Reviews, shared reports, library export, account ──────────

app.include_router(library_routes.build(
    db, limiter, _job_store, _format_bibtex, _format_ris, _invalidate_library_caches))
