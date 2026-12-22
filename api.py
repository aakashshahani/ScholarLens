"""ScholarLens API: puts the app together. The endpoints are in `routes/`, what they share is in `server/`.

Run: uvicorn api:app --reload --port 8000
"""

import logging
import os
import time
import uuid

import psycopg2
import psycopg2.errors
import psycopg2.pool
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

from config import settings
from routes import auth, contradictions, graph, hypotheses, imports, insights, library, monitor, papers, search, system
from server import background, caches, middleware, scheduler, services
from utils import citations
from utils.llm import LLMBudgetExceeded, LLMBudgetUnavailable, PaidApisPaused
from utils.log import configure as configure_logging
from utils.log import request_id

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

app.state.limiter = services.limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Middleware order note: add_middleware prepends, so the LAST added runs
# outermost. SlowAPI is added first and CORS last, so CORS wraps SlowAPI and
# preflight OPTIONS requests get CORS headers without being rate-limited.
app.add_middleware(SlowAPIMiddleware)
app.add_middleware(middleware.ServerErrors)
app.add_middleware(middleware.BodySizeLimit)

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
    route = middleware.route_of(request.scope)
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
# Anything not handled here ends in middleware.ServerErrors.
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


# ── Endpoints ────────────────────────────────────────────────
for routes in (system, auth, papers, search, contradictions, hypotheses, imports, monitor, graph, insights):
    app.include_router(routes.router)
app.include_router(library.build(services.db, services.limiter, background.job_store, citations.format_bibtex,
                                 citations.format_ris, caches.invalidate_library_caches))

app.state.scheduler = scheduler.start()
