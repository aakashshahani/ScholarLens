"""The database, the agents and the rate limiter, created once and shared by every route."""

import logging

from fastapi import Request
from slowapi import Limiter
from slowapi.util import get_remote_address

import auth as authlib
from agents import ContradictionAgent, HypothesisAgent, MonitoringAgent, PaperImporter, PDFAnalysisAgent
from config import settings
from db import Database

log = logging.getLogger(__name__)


# ── Rate limiting ────────────────────────────────────────────
# Per-IP, keyed on the remote address. Storage is in-memory by default
# (correct for a single instance); set RATE_LIMIT_STORAGE_URI=redis://...
# in settings to share counters across instances. The global default is a
# coarse backstop — the meaningful limits are per-endpoint decorators below.
def rate_key(request: Request) -> str:
    """Use authenticated user ID as the rate-limit key when available,
    falling back to IP for unauthenticated endpoints (login, register).
    This prevents users behind shared NAT from consuming each other's quota."""
    user = getattr(request.state, "user", None)
    # Every demo visitor shares one account, so keying them by it would let
    # one visitor use up everyone's quota: they're limited per IP instead.
    if user and hasattr(user, "id") and not authlib.is_demo_user(user):
        return f"user:{user.id}"
    return client_ip(request)


def client_ip(request: Request) -> str:
    header = settings.client_ip_header
    return (header and request.headers.get(header)) or get_remote_address(request)


limiter = Limiter(
    key_func=rate_key,
    default_limits=[settings.rl_default],
    storage_uri=settings.rate_limit_storage_uri,
)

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
