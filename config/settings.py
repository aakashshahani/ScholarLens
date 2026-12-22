"""
ScholarLens configuration — all secrets via env vars.
Copy .env.example to .env and fill in your keys.
"""

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

# Auto-load .env file if it exists
BASE_DIR = Path(__file__).resolve().parent.parent
_env_file = BASE_DIR / ".env"
if _env_file.exists():
    from dotenv import load_dotenv
    load_dotenv(_env_file)

# Upload directory for PDF files. Still local/ephemeral on Render free tier
# (uploads are transient — only used during analysis, not stored long-term).
# `or`: an empty UPLOAD_DIR= line must not mean "the current directory".
UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR") or str(BASE_DIR / "data" / "uploads"))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)


def _env_int(name: str, default: int) -> int:
    """Parse an int env var, falling back to default on missing/garbage."""
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _env_str(name: str, default: str) -> str:
    """A string env var where an empty value (`NAME=` in .env) means unset."""
    return (os.getenv(name) or "").strip() or default


def _env_samesite() -> str:
    """Starlette's set_cookie() raises on anything but strict/lax/none, which
    would break every login — so validate here and fall back to lax."""
    value = _env_str("COOKIE_SAMESITE", "lax").lower()
    return value if value in {"strict", "lax", "none"} else "lax"


def _env_bool(name: str, default: bool) -> bool:
    """Parse a boolean env var ('1','true','yes','on' -> True)."""
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    anthropic_api_key: str = field(
        default_factory=lambda: os.getenv("ANTHROPIC_API_KEY", "")
    )
    anthropic_model: str = "claude-haiku-4-5-20251001"

    # BYOK model allowlist. `tier` drives the free-tier ceiling: on the SERVER
    # key, Haiku is unlimited, Sonnet is metered (free_sonnet_limit), and Opus
    # is never run (floored to Haiku). With their OWN key, a user may pick any
    # of these. Validated on settings update so an arbitrary string can't slip
    # through and break every call.
    ALLOWED_MODELS = {
        "claude-haiku-4-5-20251001": {"label": "Haiku (fastest, cheapest)", "tier": "haiku"},
        "claude-sonnet-4-6":         {"label": "Sonnet (balanced)",         "tier": "sonnet"},
        "claude-opus-4-8":           {"label": "Opus (most capable)",       "tier": "opus"},
    }
    # Free Sonnet actions allowed on the SERVER key before BYOK is required.
    free_sonnet_limit: int = field(default_factory=lambda: _env_int("FREE_SONNET_LIMIT", 2))
    # Total free actions (Haiku + Sonnet) on the SERVER key before BYOK required.
    free_action_limit: int = field(default_factory=lambda: _env_int("FREE_ACTION_LIMIT", 15))
    # Claims whose quote is not found in their paper stay out of contradiction
    # scans (agents/contradiction_agent.py, scannable()).
    require_verified_quotes: bool = field(
        default_factory=lambda: _env_bool("REQUIRE_VERIFIED_QUOTES", True)
    )

    # Voyage AI embedding model — voyage-3.5-lite (1024-dim).
    # Replaces local MiniLM to eliminate torch RAM overhead on Render free tier.
    # voyage-3.5-lite: improved retrieval quality over voyage-3-lite at the
    # same price ($0.02/M tokens). 1024 dims, 200M tokens/month free tier.
    voyage_api_key: str = field(
        default_factory=lambda: os.getenv("VOYAGE_API_KEY", "")
    )
    embedding_model: str = "voyage-3.5-lite"

    # Voyage reranker — a second relevance pass over the candidates that the
    # vector search returns. A cross-encoder reads (query, passage) jointly and
    # scores true relevance, which pure cosine distance approximates poorly for
    # narrow, jargon-dense academic text. This runs as an API call, so it adds
    # no local model weights — deliberately NOT a torch cross-encoder, which
    # would reintroduce the RAM overhead the Voyage migration removed.
    # Disable with SEARCH_RERANK=false; falls back to pure vector ordering.
    rerank_model: str = field(default_factory=lambda: _env_str("RERANK_MODEL", "rerank-2.5-lite"))
    search_rerank_enabled: bool = field(default_factory=lambda: _env_bool("SEARCH_RERANK", True))
    # How many vector candidates to pull before reranking down to n_results.
    # A wider pool lets the reranker recover relevant passages the embedding
    # ranked just out of the top-k; too wide wastes rerank tokens.
    search_rerank_fetch: int = field(default_factory=lambda: _env_int("SEARCH_RERANK_FETCH", 30))

    # Chunking params
    chunk_size: int = 500          # tokens per chunk
    chunk_overlap: int = 50        # overlap tokens

    # Semantic search relevance tiers (cosine distance, lower = more similar).
    # Recalibrated for voyage-3.5-lite on narrow-domain academic text.
    # Voyage embeddings cluster tighter than MiniLM — similar content lands
    # in the 0.1–0.5 range rather than MiniLM's wider spread, so thresholds
    # are shifted up to match the new distribution.
    relevance_highly_relevant: float = 0.35   # distance < 0.35
    relevance_related: float = 0.55           # 0.35 <= distance < 0.55
    # distance >= 0.55 → "tangential"

    # External APIs
    semantic_scholar_key: str = field(
        default_factory=lambda: os.getenv("SEMANTIC_SCHOLAR_KEY", "")
    )

    # ── Database ────────────────────────────────────────
    # Supabase Postgres URI. Required in production.
    database_url: str = field(default_factory=lambda: os.getenv("DATABASE_URL", ""))

    # ── Security / deploy config ─────────────────────────────
    # Admin token guards expensive maintenance endpoints. When unset they are
    # LOCKED (403) — the safe default for prod. Compared in constant time.
    admin_token: str = field(default_factory=lambda: os.getenv("ADMIN_TOKEN", ""))

    # Production frontend origin for CORS. allow_credentials=True forbids "*",
    # so the deployed Vercel URL must be listed explicitly.
    frontend_origin: str = field(default_factory=lambda: os.getenv("FRONTEND_ORIGIN", ""))

    # Upload hard cap, enforced by a bounded read before validation runs.
    max_upload_bytes: int = field(default_factory=lambda: _env_int("MAX_UPLOAD_MB", 25) * 1024 * 1024)

    # PDF content caps, checked before an upload is metered or embedded: a
    # 25 MB file can still hold thousands of pages, and a scanned PDF has no
    # text to analyse at all.
    max_pdf_pages: int = field(default_factory=lambda: _env_int("MAX_PDF_PAGES", 300))
    max_pdf_text_chars: int = field(default_factory=lambda: _env_int("MAX_PDF_TEXT_CHARS", 1_500_000))
    min_pdf_text_chars: int = field(default_factory=lambda: _env_int("MIN_PDF_TEXT_CHARS", 200))

    # Free-text input ceiling (defense against oversized prompt payloads).
    max_query_len: int = 2000

    # ── Rate limiting (slowapi) ──────────────────────────────
    # Per-IP limits. PRE-AUTH defaults — revisit once BYOK shifts model cost
    # onto tenant keys. Empty storage -> in-memory (single instance). Set
    # RATE_LIMIT_STORAGE_URI=redis://host:6379 to share across instances.
    rate_limit_storage_uri: str = field(
        default_factory=lambda: os.getenv("RATE_LIMIT_STORAGE_URI", "") or "memory://"
    )
    # The header holding the visitor's address, which the limits before sign-in are keyed on.
    # X-Forwarded-For can't be used: Render keeps whatever the visitor put in it, so a new made-up
    # address per request meant no limit at all. Cloudflare, in front of Render, sets this one.
    client_ip_header: str = field(default_factory=lambda: _env_str(
        "CLIENT_IP_HEADER", "CF-Connecting-IP" if os.getenv("RENDER") else ""))
    rl_default: str = field(default_factory=lambda: _env_str("RL_DEFAULT", "1000/hour"))
    rl_upload: str = field(default_factory=lambda: _env_str("RL_UPLOAD", "10/hour"))
    rl_contradictions: str = field(default_factory=lambda: _env_str("RL_CONTRADICTIONS", "20/hour"))
    rl_hypotheses: str = field(default_factory=lambda: _env_str("RL_HYPOTHESES", "20/hour"))
    rl_ask: str = field(default_factory=lambda: _env_str("RL_ASK", "60/hour"))
    rl_search: str = field(default_factory=lambda: _env_str("RL_SEARCH", "120/hour"))
    rl_monitor: str = field(default_factory=lambda: _env_str("RL_MONITOR", "10/hour"))
    rl_import_search: str = field(default_factory=lambda: _env_str("RL_IMPORT_SEARCH", "30/hour"))
    rl_import_lookup: str = field(default_factory=lambda: _env_str("RL_IMPORT_LOOKUP", "20/hour"))
    rl_import_add: str = field(default_factory=lambda: _env_str("RL_IMPORT_ADD", "20/hour"))
    rl_test_key: str = field(default_factory=lambda: _env_str("RL_TEST_KEY", "5/minute"))
    rl_test_digest: str = field(default_factory=lambda: _env_str("RL_TEST_DIGEST", "3/hour"))
    rl_graph: str = field(default_factory=lambda: _env_str("RL_GRAPH", "30/hour"))
    rl_insights: str = field(default_factory=lambda: _env_str("RL_INSIGHTS", "60/hour"))
    rl_feedback: str = field(default_factory=lambda: _env_str("RL_FEEDBACK", "60/minute"))
    rl_upload_batch: str = field(default_factory=lambda: _env_str("RL_UPLOAD_BATCH", "3/hour"))

    # ── Auth / sessions / BYOK ───────────────────────────────
    # Fernet key for encrypting tenant Anthropic keys at rest. MUST be stable
    # across restarts or stored keys become undecryptable. Generate once:
    #   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    # then set FERNET_KEY in .env.
    fernet_key: str = field(default_factory=lambda: os.getenv("FERNET_KEY", ""))

    # ── Auth provider ────────────────────────────────────────
    # "password" (built-in bcrypt + sessions, default) or "clerk" (verify a
    # Clerk session JWT and resolve/link the internal user). Switching to clerk
    # requires CLERK_JWKS_URL + CLERK_ISSUER; CLERK_SECRET_KEY is optional and
    # only used to look up an email when the JWT has no email claim.
    auth_provider: str = field(default_factory=lambda: _env_str("AUTH_PROVIDER", "password").lower())
    clerk_jwks_url: str = field(default_factory=lambda: os.getenv("CLERK_JWKS_URL", ""))
    clerk_issuer: str = field(default_factory=lambda: os.getenv("CLERK_ISSUER", ""))
    clerk_secret_key: str = field(default_factory=lambda: os.getenv("CLERK_SECRET_KEY", ""))

    session_cookie_name: str = "session"
    session_ttl_days: int = field(default_factory=lambda: _env_int("SESSION_TTL_DAYS", 7))
    # Secure flag MUST be False on localhost (http) or the browser drops the
    # cookie. Set COOKIE_SECURE=true in production (https).
    cookie_secure: bool = field(default_factory=lambda: _env_bool("COOKIE_SECURE", True))
    cookie_samesite: str = field(default_factory=_env_samesite)

    # ── Read-only demo library ───────────────────────────────
    # The account `python -m jobs.seed_demo` fills with a sample library.
    # POST /api/auth/demo signs a visitor into it read-only; when the account
    # doesn't exist the endpoint is a 404, so a fresh deploy has no demo.
    demo_email: str = field(default_factory=lambda: _env_str("DEMO_EMAIL", "demo@scholarlens.app").lower())
    demo_session_hours: int = field(default_factory=lambda: _env_int("DEMO_SESSION_HOURS", 24))
    rl_demo: str = field(default_factory=lambda: _env_str("RL_DEMO", "30/hour"))

    rl_login: str = field(default_factory=lambda: _env_str("RL_LOGIN", "10/minute"))
    rl_register: str = field(default_factory=lambda: _env_str("RL_REGISTER", "5/hour"))

    @property
    def allowed_origins(self) -> list[str]:
        """Browser origins allowed to call the API with credentials: localhost
        for dev plus every origin in FRONTEND_ORIGIN (comma-separated, e.g.
        production plus a preview deploy). Browsers send Origin without a
        trailing slash, so one in the env value is stripped. Used by CORS and
        by the Origin check on cookie-authenticated writes, so they can't drift."""
        origins = ["http://localhost:3000", "http://127.0.0.1:3000"]
        for origin in self.frontend_origin.split(","):
            origin = origin.strip().rstrip("/")
            if origin and origin not in origins:
                origins.append(origin)
        return origins

    @property
    def local_run_on_remote_database(self) -> bool:
        """COOKIE_SECURE is only ever false on http://localhost."""
        host = urlparse(self.database_url).hostname
        return not self.cookie_secure and host not in (None, "localhost", "127.0.0.1", "::1", "db")

    def validate(self) -> list[str]:
        errors = []
        if not self.anthropic_api_key:
            errors.append("ANTHROPIC_API_KEY not set")
        if not self.database_url:
            errors.append("DATABASE_URL not set")
        if not self.voyage_api_key:
            errors.append("VOYAGE_API_KEY not set")
        if not self.fernet_key:
            errors.append("FERNET_KEY not set — BYOK key storage disabled")
        return errors

    def relevance_tier(self, cosine_distance: float) -> str:
        """
        Map a cosine distance to a human-readable relevance tier.

        Args:
            cosine_distance: pgvector `<=>` distance (lower = more similar).

        Returns:
            "highly_relevant", "related", or "tangential"
        """
        if cosine_distance < self.relevance_highly_relevant:
            return "highly_relevant"
        if cosine_distance < self.relevance_related:
            return "related"
        return "tangential"


settings = Settings()
