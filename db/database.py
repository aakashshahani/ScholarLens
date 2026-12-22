"""
PostgreSQL data layer for ScholarLens (migrated from SQLite).

Uses psycopg2 with a connection-per-call pattern: every method borrows a
pooled connection through `pooled_connection()`, which commits on success,
rolls back on error and always hands the connection back. Connection string
read from DATABASE_URL env var (set to Supabase URI in production).
"""

import hashlib
import json
import re
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

import psycopg2
import psycopg2.extras
import psycopg2.pool
from psycopg2.extras import RealDictCursor

from config import settings
from db import job_store, library_store
from db.clean_text import storable


def _token_digest(token: str) -> str:
    """What the sessions table stores instead of the token itself. A copy of
    the table (a leaked backup, a stray SELECT) then holds nothing that can be
    replayed as a cookie. Tokens are 256 random bits, so a plain SHA-256 is
    enough; slow password hashing exists for guessable secrets."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# ── Shared connection pool ────────────────────────────────────────────────────
# ThreadedConnectionPool is safe for concurrent use across FastAPI's threadpool.
# maxconn=10: cap at 10 simultaneous connections — Supabase free tier allows 60
# through the session pooler, but we only need a small slice. Keeps TCP buffer
# overhead low on Render's 512MB free tier.
# ThreadedConnectionPool raises (rather than waits) when every connection is
# checked out, so a semaphore sized to maxconn makes callers queue instead —
# a burst of parallel analysis threads waits a moment rather than erroring.
# Initialised lazily on first use so import doesn't fail if DATABASE_URL is unset.
_POOL_MAX = 10
_POOL_WAIT_SECONDS = 30
_pool: psycopg2.pool.ThreadedConnectionPool | None = None
_pool_lock = threading.Lock()
_pool_slots = threading.BoundedSemaphore(_POOL_MAX)


def _get_pool() -> psycopg2.pool.ThreadedConnectionPool:
    global _pool
    if _pool is None or _pool.closed:
        with _pool_lock:
            if _pool is None or _pool.closed:
                _pool = psycopg2.pool.ThreadedConnectionPool(
                    minconn=1,
                    maxconn=_POOL_MAX,
                    dsn=settings.database_url,
                    # Without these a database that has gone away holds a request for minutes.
                    connect_timeout=10,
                    keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3,
                    application_name="scholarlens",
                )
    return _pool


# A pooled connection can die while nobody uses it: poolers close idle ones, and a database
# restart closes them all. The next request would then fail for no reason of its own, so one
# that has sat idle, or was last used before some other connection broke, is tried first.
_IDLE_CHECK_S = 30
_last_used: dict[int, float] = {}
_last_failure = 0.0


def _alive(conn) -> bool:
    if conn.closed:
        return False
    used = _last_used.get(id(conn))
    if used is None or (time.monotonic() - used < _IDLE_CHECK_S and used > _last_failure):
        return True
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
        conn.rollback()
        return True
    except psycopg2.Error:
        return False


@contextmanager
def pooled_connection():
    """Borrow a pooled connection for one unit of work.

    Commits when the block exits normally, rolls back when it raises, and
    always returns the connection to the pool — so a failed query can neither
    leak a connection nor leave one stuck in an aborted transaction. A
    connection the server dropped (idle timeout, pooler restart) is discarded
    instead of being handed to the next caller."""
    global _last_failure
    if not _pool_slots.acquire(timeout=_POOL_WAIT_SECONDS):
        raise psycopg2.pool.PoolError("Timed out waiting for a database connection")
    pool = None
    conn = None
    discard = False
    try:
        pool = _get_pool()
        while not _alive(conn := pool.getconn()):
            _last_used.pop(id(conn), None)
            pool.putconn(conn, close=True)
        conn.cursor_factory = RealDictCursor
        yield conn
        conn.commit()
    except Exception as exc:
        if isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError)):
            discard = True
            _last_failure = time.monotonic()
        if conn is not None and not conn.closed:
            try:
                conn.rollback()
            except Exception:
                discard = True
        raise
    finally:
        if conn is not None and pool is not None:
            discard = discard or bool(conn.closed)
            if discard:
                _last_used.pop(id(conn), None)
            else:
                _last_used[id(conn)] = time.monotonic()
            try:
                pool.putconn(conn, close=discard)
            except Exception:
                pass
        _pool_slots.release()


# ── Data Models ──────────────────────────────────────────────────────────────

def _clean(val):
    """Strip NUL bytes from strings — Postgres rejects them in string literals.
    PDFs often contain embedded NUL bytes from binary data or encoding artifacts."""
    return storable(val)


@dataclass
class Paper:
    id: str
    title: str
    authors: list[str]
    abstract: str
    year: int | None
    source: str
    doi: str | None = None
    arxiv_id: str | None = None
    filename: str | None = None
    full_text: str | None = None
    page_count: int | None = None
    user_id: str | None = None
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())


@dataclass
class Chunk:
    id: str
    paper_id: str
    text: str
    chunk_index: int
    section: str | None = None
    page_number: int | None = None
    embedding_id: str | None = None

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())


@dataclass
class AnalysisResult:
    id: str
    paper_id: str
    analysis_type: str
    content: str
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())


@dataclass
class StoredClaim:
    id: str
    paper_id: str
    text: str
    section: str | None = None
    confidence: str | None = None
    evidence: str | None = None
    conditions: str | None = None
    source_quote: str | None = None
    # True when source_quote was found verbatim in the paper text, False when
    # the model gave a quote that is not there (or none), None for claims
    # extracted before quotes were required.
    quote_verified: bool | None = None
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    @property
    def grounded(self) -> bool:
        return self.evidence is not None

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())


@dataclass
class StoredRelationship:
    id: str
    claim_lo: str
    claim_hi: str
    paper_a: str
    paper_b: str
    relationship: str
    category: str | None = None
    explanation: str | None = None
    stronger_evidence: str | None = None
    resolution: str | None = None
    similarity: float | None = None
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    user_feedback: str | None = None  # agree / disagree / flag, set by the owner
    user_label: str | None = None  # what the owner says the pair is
    user_note: str | None = None

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())

    def canonical(self) -> "StoredRelationship":
        """The same judgment with claim_lo < claim_hi. paper_a/paper_b and
        stronger_evidence are swapped along with the claims, so paper_a is always
        claim_lo's paper and "paper_a" in stronger_evidence always means claim_lo."""
        if self.claim_lo <= self.claim_hi:
            return self
        return replace(
            self,
            claim_lo=self.claim_hi, claim_hi=self.claim_lo,
            paper_a=self.paper_b, paper_b=self.paper_a,
            stronger_evidence=flip_side(self.stronger_evidence),
        )


def flip_side(side: str | None) -> str | None:
    """"paper_a" <-> "paper_b"; anything else ("neither", None) is unchanged."""
    return {"paper_a": "paper_b", "paper_b": "paper_a"}.get(side, side)


@dataclass
class User:
    id: str
    email: str
    password_hash: str
    api_key_encrypted: str | None = None
    model: str = "claude-haiku-4-5-20251001"
    digest_email: str | None = None
    library_name: str = "My Library"
    free_actions_used: int = 0
    free_sonnet_used: int = 0
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    # External identity (Clerk) when auth is delegated. The internal `id` stays
    # the durable key everything else (papers, claims) references — clerk_user_id
    # is just the link, so swapping auth providers never re-keys user data.
    clerk_user_id: str | None = None

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())

    @property
    def digest_recipient(self) -> str | None:
        """Where the digest goes: the account email, when digests are on.
        digest_email is only the on switch for now. Digests are sent from the
        server's mail account, so an address nobody confirmed (a third party's)
        must never receive them; a confirmation flow would lift this."""
        return self.email if self.digest_email else None


@dataclass
class HypothesisRun:
    id: str
    user_id: str | None
    paper_ids: list[str]
    research_question: str | None
    hypotheses: list[dict]
    grounding: str
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())


@dataclass
class Cluster:
    id: str
    user_id: str | None
    name: str
    research_question: str | None
    description: str | None
    claim_ids: list[str]
    relationship_ids: list[str]
    contradiction_count: int
    support_count: int
    nuance_count: int
    paper_count: int
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())


@dataclass
class MonitorTopicRow:
    """Persisted monitor topic (DB representation)."""
    id: str
    user_id: str
    name: str
    keywords: list[str]
    sources: list[str]
    is_active: bool
    last_scanned_at: str | None
    created_at: str
    cadence: str = "daily"

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())


@dataclass
class Session:
    token: str
    user_id: str
    created_at: str
    expires_at: str


_ALLOWED_SETTING_COLS = {"model", "digest_email", "library_name", "api_key_encrypted"}


# Schema setup (CREATE/ALTER ... IF NOT EXISTS, RLS) is idempotent but not
# free — ENABLE ROW LEVEL SECURITY takes an exclusive lock per table, and every
# agent builds its own Database(). Run it once per process.
_schema_ready = False
_schema_lock = threading.Lock()


class Database:
    def __init__(self):
        global _schema_ready
        if not _schema_ready:
            with _schema_lock:
                if not _schema_ready:
                    self._init_db()
                    _schema_ready = True

    @contextmanager
    def _cursor(self):
        """A dict cursor on a pooled connection; commits on clean exit."""
        with pooled_connection() as conn:
            cur = conn.cursor()
            try:
                yield cur
            finally:
                cur.close()

    def _init_db(self):
        with self._cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id                TEXT PRIMARY KEY,
                    email             TEXT NOT NULL UNIQUE,
                    password_hash     TEXT NOT NULL,
                    api_key_encrypted TEXT,
                    model             TEXT NOT NULL DEFAULT 'claude-haiku-4-5-20251001',
                    digest_email      TEXT,
                    library_name      TEXT NOT NULL DEFAULT 'My Library',
                    free_actions_used INTEGER NOT NULL DEFAULT 0,
                    free_sonnet_used  INTEGER NOT NULL DEFAULT 0,
                    created_at        TEXT NOT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS papers (
                    id              TEXT PRIMARY KEY,
                    title           TEXT NOT NULL,
                    authors         TEXT NOT NULL,
                    abstract        TEXT NOT NULL DEFAULT '',
                    year            INTEGER,
                    source          TEXT NOT NULL,
                    doi             TEXT,
                    arxiv_id        TEXT,
                    filename        TEXT,
                    full_text       TEXT,
                    page_count      INTEGER,
                    user_id         TEXT REFERENCES users(id) ON DELETE CASCADE,
                    created_at      TEXT NOT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS chunks (
                    id              TEXT PRIMARY KEY,
                    paper_id        TEXT NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
                    text            TEXT NOT NULL,
                    chunk_index     INTEGER NOT NULL,
                    section         TEXT,
                    page_number     INTEGER,
                    embedding_id    TEXT
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS analysis_results (
                    id              TEXT PRIMARY KEY,
                    paper_id        TEXT NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
                    analysis_type   TEXT NOT NULL,
                    content         TEXT NOT NULL,
                    created_at      TEXT NOT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS claims (
                    id              TEXT PRIMARY KEY,
                    paper_id        TEXT NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
                    text            TEXT NOT NULL,
                    section         TEXT,
                    confidence      TEXT,
                    evidence        TEXT,
                    conditions      TEXT,
                    source_quote    TEXT,
                    created_at      TEXT NOT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS relationships (
                    id              TEXT PRIMARY KEY,
                    claim_lo        TEXT NOT NULL,
                    claim_hi        TEXT NOT NULL,
                    paper_a         TEXT NOT NULL,
                    paper_b         TEXT NOT NULL,
                    relationship    TEXT NOT NULL,
                    category        TEXT,
                    explanation     TEXT,
                    stronger_evidence TEXT,
                    resolution      TEXT,
                    similarity      REAL,
                    created_at      TEXT NOT NULL,
                    UNIQUE(claim_lo, claim_hi)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS hypothesis_cache (
                    cache_key       TEXT PRIMARY KEY,
                    payload         TEXT NOT NULL,
                    grounding       TEXT NOT NULL,
                    created_at      TEXT NOT NULL
                )
            """)
            # Migration: add user_id column if upgrading from older schema
            cur.execute(
                "ALTER TABLE hypothesis_cache ADD COLUMN IF NOT EXISTS user_id TEXT"
            )
            cur.execute("""
                CREATE TABLE IF NOT EXISTS hypothesis_runs (
                    id              TEXT PRIMARY KEY,
                    user_id         TEXT REFERENCES users(id) ON DELETE CASCADE,
                    paper_ids       TEXT NOT NULL,
                    research_question TEXT,
                    hypotheses      TEXT NOT NULL,
                    grounding       TEXT NOT NULL,
                    created_at      TEXT NOT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS clusters (
                    id                  TEXT PRIMARY KEY,
                    user_id             TEXT REFERENCES users(id) ON DELETE CASCADE,
                    name                TEXT NOT NULL,
                    research_question   TEXT,
                    description         TEXT,
                    claim_ids           TEXT NOT NULL,
                    relationship_ids    TEXT NOT NULL,
                    contradiction_count INTEGER NOT NULL DEFAULT 0,
                    support_count       INTEGER NOT NULL DEFAULT 0,
                    nuance_count        INTEGER NOT NULL DEFAULT 0,
                    paper_count         INTEGER NOT NULL DEFAULT 0,
                    created_at          TEXT NOT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS sessions (
                    token       TEXT PRIMARY KEY,
                    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    created_at  TEXT NOT NULL,
                    expires_at  TEXT NOT NULL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS monitor_topics (
                    id              TEXT PRIMARY KEY,
                    user_id         TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    name            TEXT NOT NULL,
                    keywords        JSONB NOT NULL DEFAULT '[]',
                    sources         JSONB NOT NULL DEFAULT '["arxiv","semantic_scholar"]',
                    is_active       BOOLEAN NOT NULL DEFAULT true,
                    created_at      TEXT NOT NULL,
                    last_scanned_at TEXT
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS paper_tags (
                    id          TEXT PRIMARY KEY,
                    paper_id    TEXT NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
                    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    tag         TEXT NOT NULL,
                    created_at  TEXT NOT NULL,
                    UNIQUE(paper_id, tag)
                )
            """)
            # Latest monitor scan per (user, topic). The scan worker upserts one row
            # per topic and moves on, so peak memory never holds every topic's
            # results at once. Reading these is a pure DB read — the monitor page
            # renders instantly and results survive restarts, the same persistence
            # contract the rest of the app follows.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS monitor_results (
                    id              TEXT PRIMARY KEY,
                    user_id         TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    topic_name      TEXT NOT NULL,
                    payload         JSONB NOT NULL DEFAULT '[]',
                    papers_found    INTEGER NOT NULL DEFAULT 0,
                    papers_relevant INTEGER NOT NULL DEFAULT 0,
                    scanned_at      TEXT NOT NULL,
                    UNIQUE(user_id, topic_name)
                )
            """)
            # Per-hypothesis 👍/👎 feedback, one row per (user, hypothesis). Persisted
            # server-side (not localStorage) so votes survive devices and can inform
            # future generation — matching how contradiction feedback is stored.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS hypothesis_feedback (
                    id            TEXT PRIMARY KEY,
                    user_id       TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    hypothesis_id TEXT NOT NULL,
                    verdict       TEXT NOT NULL,
                    created_at    TEXT NOT NULL,
                    UNIQUE(user_id, hypothesis_id)
                )
            """)
            # Authors the user follows — the monitor surfaces their new papers.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS followed_authors (
                    id          TEXT PRIMARY KEY,
                    user_id     TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    name        TEXT NOT NULL,
                    created_at  TEXT NOT NULL,
                    UNIQUE(user_id, name)
                )
            """)
            # One row per Claude call: what it was for, what it cost, whose key.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS llm_usage (
                    id                  BIGSERIAL PRIMARY KEY,
                    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
                    purpose             TEXT NOT NULL,
                    model               TEXT NOT NULL,
                    key_source          TEXT NOT NULL,
                    input_tokens        INTEGER NOT NULL DEFAULT 0,
                    output_tokens       INTEGER NOT NULL DEFAULT 0,
                    cache_write_tokens  INTEGER NOT NULL DEFAULT 0,
                    cache_read_tokens   INTEGER NOT NULL DEFAULT 0,
                    cost_usd            DOUBLE PRECISION NOT NULL DEFAULT 0,
                    ok                  BOOLEAN NOT NULL
                )
            """)
            for statement in job_store.SCHEMA:
                cur.execute(statement)
            # Migrations: add columns to existing tables
            cur.execute(
                "ALTER TABLE relationships ADD COLUMN IF NOT EXISTS user_feedback TEXT"
            )
            cur.execute("ALTER TABLE claims ADD COLUMN IF NOT EXISTS quote_verified BOOLEAN")
            for statement in library_store.SCHEMA:
                cur.execute(statement)
            # Per-topic scan cadence (daily / weekly / paused), honored by the worker.
            cur.execute(
                "ALTER TABLE monitor_topics ADD COLUMN IF NOT EXISTS cadence TEXT NOT NULL DEFAULT 'daily'"
            )
            # External identity link for Clerk auth. Nullable so password-auth rows
            # are untouched; partial unique index lets many NULLs coexist while
            # guaranteeing one internal user per Clerk id.
            cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS clerk_user_id TEXT")
            cur.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_clerk "
                "ON users(clerk_user_id) WHERE clerk_user_id IS NOT NULL"
            )
            # Sessions used to be stored as the raw token; they are now stored as
            # a SHA-256 digest (64 hex chars). Raw tokens are 43-char base64, so
            # any such row is a pre-migration session: drop it, which signs those
            # users out once instead of leaving replayable tokens in the table.
            cur.execute("DELETE FROM sessions WHERE token !~ '^[0-9a-f]{64}$'")
            # Enable RLS on all tables so PostgREST has no public access.
            # The app connects as the postgres superuser via psycopg2, which bypasses
            # RLS entirely, so these statements have no effect on app behaviour.
            for tbl in [
                "users", "papers", "chunks", "analysis_results", "claims",
                "relationships", "hypothesis_cache", "sessions",
                "monitor_topics", "paper_tags", "monitor_results",
                "hypothesis_feedback", "followed_authors",
                "hypothesis_runs", "clusters", "llm_usage", "background_jobs",
            ]:
                cur.execute(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY")
            # Indexes
            for idx_sql in [
                "CREATE INDEX IF NOT EXISTS idx_chunks_paper ON chunks(paper_id)",
                "CREATE INDEX IF NOT EXISTS idx_analysis_paper ON analysis_results(paper_id)",
                "CREATE INDEX IF NOT EXISTS idx_papers_source ON papers(source)",
                "CREATE INDEX IF NOT EXISTS idx_claims_paper ON claims(paper_id)",
                "CREATE INDEX IF NOT EXISTS idx_rel_lo ON relationships(claim_lo)",
                "CREATE INDEX IF NOT EXISTS idx_rel_hi ON relationships(claim_hi)",
                "CREATE INDEX IF NOT EXISTS idx_rel_paper_a ON relationships(paper_a)",
                "CREATE INDEX IF NOT EXISTS idx_rel_paper_b ON relationships(paper_b)",
                "CREATE INDEX IF NOT EXISTS idx_rel_created ON relationships(created_at DESC)",
                "CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id)",
                "CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at)",
                "CREATE INDEX IF NOT EXISTS idx_papers_user ON papers(user_id)",
                "CREATE INDEX IF NOT EXISTS idx_monitor_topics_user ON monitor_topics(user_id)",
                "CREATE INDEX IF NOT EXISTS idx_paper_tags_paper ON paper_tags(paper_id)",
                "CREATE INDEX IF NOT EXISTS idx_paper_tags_user ON paper_tags(user_id)",
                "CREATE INDEX IF NOT EXISTS idx_hyp_runs_user ON hypothesis_runs(user_id)",
                "CREATE INDEX IF NOT EXISTS idx_hyp_runs_created ON hypothesis_runs(created_at DESC)",
                "CREATE INDEX IF NOT EXISTS idx_clusters_user ON clusters(user_id)",
                "CREATE INDEX IF NOT EXISTS idx_llm_usage_created ON llm_usage(created_at DESC)",
            ]:
                cur.execute(idx_sql)

    # ── Paper CRUD ────────────────────────────────────────────────────────────

    def insert_paper(self, paper: Paper) -> str:
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO papers
                   (id, title, authors, abstract, year, source, doi, arxiv_id,
                    filename, full_text, page_count, user_id, created_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (_clean(paper.id), _clean(paper.title), json.dumps(paper.authors),
                 _clean(paper.abstract), paper.year, _clean(paper.source), _clean(paper.doi),
                 _clean(paper.arxiv_id), _clean(paper.filename), _clean(paper.full_text),
                 paper.page_count, paper.user_id, paper.created_at),
            )
            return paper.id

    def get_paper(self, paper_id: str) -> Paper | None:
        with self._cursor() as cur:
            cur.execute("SELECT * FROM papers WHERE id = %s", (paper_id,))
            row = cur.fetchone()
            return self._row_to_paper(row) if row else None

    # Every paper column except full_text, which can be megabytes per paper and
    # is only needed by analysis (get_paper), never by listings.
    _PAPER_LIST_COLS = ("p.id, p.title, p.authors, p.abstract, p.year, p.source, p.doi, "
                        "p.arxiv_id, p.filename, p.page_count, p.user_id, p.created_at")

    def list_papers(self, limit: int = 50, offset: int = 0,
                    user_id: str | None = None, tag: str | None = None) -> list[Paper]:
        """Newest-first page of papers, without full_text. `tag` filters in SQL
        so pagination applies to the filtered set, not before it."""
        conds, params = [], []
        join = ""
        if user_id is not None:
            conds.append("p.user_id = %s")
            params.append(user_id)
        if tag:
            join = " JOIN paper_tags t ON t.paper_id = p.id"
            conds.append("t.tag = %s")
            params.append(tag.strip().lower())
        where = (" WHERE " + " AND ".join(conds)) if conds else ""
        with self._cursor() as cur:
            cur.execute(
                f"SELECT {self._PAPER_LIST_COLS} FROM papers p{join}{where} "
                "ORDER BY p.created_at DESC LIMIT %s OFFSET %s",
                params + [limit, offset],
            )
            return [self._row_to_paper(r) for r in cur.fetchall()]

    def paper_title_map(self, user_id: str | None = None) -> dict[str, str]:
        """Return {paper_id: title} for papers owned by user_id (or all papers if None).
        Cheaper than list_papers() — fetches only id and title columns."""
        with self._cursor() as cur:
            if user_id is not None:
                cur.execute(
                    "SELECT id, title FROM papers WHERE user_id = %s",
                    (user_id,),
                )
            else:
                cur.execute("SELECT id, title FROM papers")
            rows = cur.fetchall()
            return {r["id"]: r["title"] for r in rows}

    def paper_stats(self, user_id: str | None = None) -> tuple[int, str]:
        """Return (count, latest_created_at) without loading paper content.
        Used by the health endpoint to avoid fetching full_text for 1000 rows."""
        with self._cursor() as cur:
            if user_id is not None:
                cur.execute(
                    "SELECT COUNT(*) AS cnt, MAX(created_at) AS latest FROM papers WHERE user_id = %s",
                    (user_id,),
                )
            else:
                cur.execute("SELECT COUNT(*) AS cnt, MAX(created_at) AS latest FROM papers")
            row = cur.fetchone()
            return (int(row["cnt"]), row["latest"] or "")

    def delete_paper(self, paper_id: str) -> bool:
        with self._cursor() as cur:
            cur.execute("DELETE FROM papers WHERE id = %s", (paper_id,))
            deleted = cur.rowcount > 0
            return deleted

    # ── Ownership helpers ─────────────────────────────────────────────────────

    def update_paper_abstract(self, paper_id: str, abstract: str) -> None:
        with self._cursor() as cur:
            cur.execute("UPDATE papers SET abstract = %s WHERE id = %s",
                        (_clean(abstract), paper_id))

    def update_imported_paper(self, paper_id: str, *, title: str, authors: list[str],
                              abstract: str, year: int | None, source: str,
                              doi: str | None, arxiv_id: str | None, user_id: str) -> None:
        """Overwrite PDF-extracted metadata with the (better) source metadata
        and stamp ownership in the same write."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE papers SET title=%s, authors=%s, abstract=%s, year=%s, "
                "source=%s, doi=%s, arxiv_id=%s, user_id=%s WHERE id=%s",
                (_clean(title), json.dumps(authors), _clean(abstract), year,
                 _clean(source), _clean(doi), _clean(arxiv_id), user_id, paper_id),
            )

    def list_paper_ids_for_user(self, user_id: str) -> list[str]:
        with self._cursor() as cur:
            cur.execute("SELECT id FROM papers WHERE user_id = %s", (user_id,))
            rows = cur.fetchall()
            return [r["id"] for r in rows]

    def count_users(self) -> int:
        with self._cursor() as cur:
            cur.execute("SELECT COUNT(*) as count FROM users")
            n = cur.fetchone()["count"]
            return int(n)

    def adopt_orphan_papers(self, user_id: str) -> int:
        with self._cursor() as cur:
            cur.execute("UPDATE papers SET user_id = %s WHERE user_id IS NULL", (user_id,))
            n = cur.rowcount
            return n

    # ── Chunk CRUD ────────────────────────────────────────────────────────────

    def insert_chunks(self, chunks: list[Chunk]):
        with self._cursor() as cur:
            psycopg2.extras.execute_batch(
                cur,
                """INSERT INTO chunks
                   (id, paper_id, text, chunk_index, section, page_number, embedding_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                [(c.id, c.paper_id, _clean(c.text), c.chunk_index, _clean(c.section),
                  c.page_number, c.embedding_id) for c in chunks],
            )

    def count_chunks_for_paper(self, paper_id: str) -> int:
        with self._cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM chunks WHERE paper_id = %s", (paper_id,))
            return int(cur.fetchone()["cnt"])

    def get_chunks_for_paper(self, paper_id: str) -> list[Chunk]:
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM chunks WHERE paper_id = %s ORDER BY chunk_index", (paper_id,)
            )
            rows = cur.fetchall()
            return [
                Chunk(id=r["id"], paper_id=r["paper_id"], text=r["text"],
                      chunk_index=r["chunk_index"], section=r["section"],
                      page_number=r["page_number"], embedding_id=r["embedding_id"])
                for r in rows
            ]

    # ── Analysis CRUD ─────────────────────────────────────────────────────────

    def insert_analysis(self, result: AnalysisResult) -> str:
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO analysis_results (id, paper_id, analysis_type, content, created_at)
                   VALUES (%s, %s, %s, %s, %s)""",
                (result.id, result.paper_id, result.analysis_type,
                 _clean(result.content), result.created_at),
            )
            return result.id

    def delete_analyses_for_paper(self, paper_id: str) -> None:
        with self._cursor() as cur:
            cur.execute("DELETE FROM analysis_results WHERE paper_id = %s", (paper_id,))

    def get_analyses_for_paper(self, paper_id: str) -> list[AnalysisResult]:
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM analysis_results WHERE paper_id = %s ORDER BY created_at",
                (paper_id,),
            )
            rows = cur.fetchall()
            return [
                AnalysisResult(id=r["id"], paper_id=r["paper_id"],
                               analysis_type=r["analysis_type"],
                               content=r["content"], created_at=r["created_at"])
                for r in rows
            ]

    # ── Dedup ─────────────────────────────────────────────────────────────────

    def get_analyses_for_papers(self, paper_ids: list[str]) -> dict[str, list]:
        """Batch fetch analyses for multiple papers — one DB call instead of N.
        Returns dict: paper_id → list of AnalysisResult."""
        if not paper_ids:
            return {}
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM analysis_results WHERE paper_id = ANY(%s) ORDER BY created_at",
                (paper_ids,),
            )
            rows = cur.fetchall()
            result: dict[str, list] = {pid: [] for pid in paper_ids}
            for r in rows:
                result[r["paper_id"]].append(
                    AnalysisResult(id=r["id"], paper_id=r["paper_id"],
                                   analysis_type=r["analysis_type"],
                                   content=r["content"], created_at=r["created_at"])
                )
            return result

    def get_claim_counts_for_papers(self, paper_ids: list[str]) -> dict[str, int]:
        """Batch fetch claim counts for multiple papers — one DB call instead of N.
        Returns dict: paper_id → claim count."""
        if not paper_ids:
            return {}
        with self._cursor() as cur:
            cur.execute(
                "SELECT paper_id, COUNT(*) as cnt FROM claims WHERE paper_id = ANY(%s) GROUP BY paper_id",
                (paper_ids,),
            )
            rows = cur.fetchall()
            result = {pid: 0 for pid in paper_ids}
            for r in rows:
                result[r["paper_id"]] = int(r["cnt"])
            return result


    @staticmethod
    def _title_key(title: str) -> str:
        """Letters and digits of any alphabet: keeping only a to z made every Chinese title
        about BERT the same paper."""
        return re.sub(r"[\W_]+", "", (title or "").lower())[:80]

    def find_duplicate(self, title: str, doi: str | None = None,
                       arxiv_id: str | None = None, *, user_id: str,
                       exclude_id: str | None = None) -> Paper | None:
        """A paper already in `user_id`'s library with the same DOI, arXiv id (ignoring the
        version) or title. Scoped to one user: the same paper in someone else's library is not a
        duplicate. `exclude_id` is a paper just added: only ones added before it count, so of two
        identical uploads at the same moment one stays (they used to delete each other)."""
        same_doi = (doi or "").strip().lower()
        version = re.compile(r"v\d+$")
        same_arxiv = version.sub("", (arxiv_id or "").strip())
        key = self._title_key(title)
        with self._cursor() as cur:
            cur.execute("SELECT id, title, doi, arxiv_id FROM papers WHERE user_id = %(user)s "
                        "AND (%(me)s::text IS NULL OR (created_at, id) < "
                        "(SELECT created_at, id FROM papers WHERE id = %(me)s)) "
                        "ORDER BY created_at, id", {"user": user_id, "me": exclude_id})
            for row in cur.fetchall():
                if ((same_doi and same_doi == (row["doi"] or "").lower())
                        or (same_arxiv and same_arxiv == version.sub("", row["arxiv_id"] or ""))
                        or (key and key == self._title_key(row["title"]))):
                    cur.execute("SELECT * FROM papers WHERE id = %s", (row["id"],))
                    return self._row_to_paper(cur.fetchone())
        return None

    @staticmethod
    def _row_to_paper(row) -> Paper:
        return Paper(
            id=row["id"], title=row["title"],
            authors=json.loads(row["authors"]),
            abstract=row["abstract"], year=row["year"],
            source=row["source"], doi=row["doi"],
            arxiv_id=row["arxiv_id"], filename=row["filename"],
            full_text=row.get("full_text"), page_count=row["page_count"],
            user_id=row.get("user_id"), created_at=row["created_at"],
        )

    # ── LLM usage ledger ──────────────────────────────────────────────────────

    def record_llm_usage(self, *, purpose: str, model: str, key_source: str,
                         input_tokens: int, output_tokens: int, cache_write_tokens: int,
                         cache_read_tokens: int, cost_usd: float, ok: bool) -> None:
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO llm_usage
                   (purpose, model, key_source, input_tokens, output_tokens,
                    cache_write_tokens, cache_read_tokens, cost_usd, ok)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (purpose, model, key_source, input_tokens, output_tokens,
                 cache_write_tokens, cache_read_tokens, cost_usd, ok),
            )

    def llm_spend_today(self, key_source: str = "server") -> float:
        """Dollars spent on one key source since 00:00 UTC."""
        with self._cursor() as cur:
            cur.execute(
                """SELECT COALESCE(SUM(cost_usd), 0) AS spent FROM llm_usage
                   WHERE key_source = %s
                     AND created_at >= date_trunc('day', now(), 'UTC')""",
                (key_source,),
            )
            return float(cur.fetchone()["spent"])

    def llm_usage_summary(self, days: int = 30) -> list[dict]:
        """Per purpose and model: calls, failures, total and median cost."""
        with self._cursor() as cur:
            cur.execute(
                """SELECT purpose, model, COUNT(*) AS calls,
                          COUNT(*) FILTER (WHERE NOT ok) AS failed,
                          SUM(cost_usd) AS total_usd,
                          percentile_cont(0.5) WITHIN GROUP (ORDER BY cost_usd) AS median_usd,
                          SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens
                   FROM llm_usage
                   WHERE created_at >= now() - make_interval(days => %s)
                   GROUP BY purpose, model ORDER BY total_usd DESC""",
                (days,),
            )
            return [dict(r) for r in cur.fetchall()]

    # ── Claims cache ──────────────────────────────────────────────────────────

    def insert_claims(self, claims: list[StoredClaim]):
        with self._cursor() as cur:
            psycopg2.extras.execute_batch(
                cur,
                """INSERT INTO claims
                   (id, paper_id, text, section, confidence,
                    evidence, conditions, source_quote, quote_verified, created_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                [(c.id, c.paper_id, _clean(c.text), _clean(c.section), _clean(c.confidence),
                  _clean(c.evidence), _clean(c.conditions), _clean(c.source_quote),
                  c.quote_verified, c.created_at)
                 for c in claims],
            )

    def get_claims_for_paper(self, paper_id: str) -> list[StoredClaim]:
        with self._cursor() as cur:
            cur.execute("SELECT * FROM claims WHERE paper_id = %s", (paper_id,))
            rows = cur.fetchall()
            return [
                StoredClaim(id=r["id"], paper_id=r["paper_id"], text=r["text"],
                            section=r["section"], confidence=r["confidence"],
                            evidence=r["evidence"], conditions=r["conditions"],
                            source_quote=r["source_quote"], quote_verified=r.get("quote_verified"),
                            created_at=r["created_at"])
                for r in rows
            ]

    def get_claims_for_papers(self, paper_ids: list[str]) -> dict[str, list]:
        """Batch fetch: returns {paper_id: [StoredClaim, ...]} in one query."""
        if not paper_ids:
            return {}
        with self._cursor() as cur:
            cur.execute("SELECT * FROM claims WHERE paper_id = ANY(%s)", (list(paper_ids),))
            rows = cur.fetchall()
            result: dict[str, list] = {}
            for r in rows:
                c = StoredClaim(id=r["id"], paper_id=r["paper_id"], text=r["text"],
                                section=r["section"], confidence=r["confidence"],
                                evidence=r["evidence"], conditions=r["conditions"],
                                source_quote=r["source_quote"], quote_verified=r.get("quote_verified"),
                                created_at=r["created_at"])
                result.setdefault(r["paper_id"], []).append(c)
            return result

    def get_paper_titles(self, paper_ids: list[str]) -> dict[str, str]:
        """Return {paper_id: title} for the given IDs in one query."""
        if not paper_ids:
            return {}
        with self._cursor() as cur:
            cur.execute("SELECT id, title FROM papers WHERE id = ANY(%s)", (list(paper_ids),))
            rows = cur.fetchall()
            return {r["id"]: r["title"] for r in rows}

    def delete_relationships_for_claims(self, claim_ids: list[str]):
        """Remove all relationships that reference any of the given claim IDs."""
        if not claim_ids:
            return
        with self._cursor() as cur:
            cur.execute(
                "DELETE FROM relationships WHERE claim_lo = ANY(%s) OR claim_hi = ANY(%s)",
                (list(claim_ids), list(claim_ids)),
            )

    def delete_claims_for_paper(self, paper_id: str):
        with self._cursor() as cur:
            cur.execute("DELETE FROM claims WHERE paper_id = %s", (paper_id,))

    # ── Relationships cache ───────────────────────────────────────────────────

    def upsert_relationship(self, rel: "StoredRelationship"):
        rel = rel.canonical()
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO relationships
                   (id, claim_lo, claim_hi, paper_a, paper_b, relationship, category,
                    explanation, stronger_evidence, resolution, similarity, created_at)
                   SELECT %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                   -- a paper deleted while its pair was being judged takes its claims with it
                   WHERE (SELECT count(*) FROM (SELECT 1 FROM claims WHERE id IN (%s, %s) FOR KEY SHARE) c) = 2
                   ON CONFLICT(claim_lo, claim_hi) DO UPDATE SET
                     paper_a=EXCLUDED.paper_a, paper_b=EXCLUDED.paper_b,
                     relationship=EXCLUDED.relationship, category=EXCLUDED.category,
                     explanation=EXCLUDED.explanation,
                     stronger_evidence=EXCLUDED.stronger_evidence,
                     resolution=EXCLUDED.resolution, similarity=EXCLUDED.similarity,
                     created_at=EXCLUDED.created_at""",
                (rel.id, rel.claim_lo, rel.claim_hi, rel.paper_a, rel.paper_b, rel.relationship, rel.category,
                 rel.explanation, rel.stronger_evidence, rel.resolution, rel.similarity,
                 rel.created_at, rel.claim_lo, rel.claim_hi),
            )

    def get_relationship(self, claim_a: str, claim_b: str) -> "StoredRelationship | None":
        lo, hi = sorted([claim_a, claim_b])
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM relationships WHERE claim_lo = %s AND claim_hi = %s", (lo, hi)
            )
            row = cur.fetchone()
            return self._row_to_rel(row) if row else None

    def list_relationships(
        self,
        paper_ids: list[str] | None = None,
        relationships: list[str] | None = None,
        strict: bool = False,
        exclude_feedback: list[str] | None = None,
    ) -> list["StoredRelationship"]:
        """
        Fetch stored relationships, optionally scoped to a set of papers.

        strict=False (default): OR logic — return relationships where either
            paper is in paper_ids. Used by graph/insights where you want all
            edges touching any selected paper.
        strict=True: AND logic — return relationships where BOTH papers are in
            paper_ids. Used by hypothesis generation and contradiction scan
            result fetching, where pulling in out-of-scope papers causes
            hypotheses to reference papers the user never selected.

        exclude_feedback: skip rows whose user_feedback is in this list.
            Pass ["disagree"] when building hypothesis context to exclude
            contradictions the user marked as mislabeled.

        An empty paper_ids list is an empty scope and returns nothing; only
        None means "every relationship" (never pass None for a user request).
        """
        if paper_ids is not None and len(paper_ids) == 0:
            return []
        with self._cursor() as cur:
            conditions: list[str] = []
            params: list = []
            if paper_ids:
                pid_arr = list(paper_ids)
                if strict:
                    conditions.append("(paper_a = ANY(%s) AND paper_b = ANY(%s))")
                    params.extend([pid_arr, pid_arr])
                else:
                    conditions.append("(paper_a = ANY(%s) OR paper_b = ANY(%s))")
                    params.extend([pid_arr, pid_arr])
            if relationships:
                conditions.append("relationship = ANY(%s)")
                params.append(list(relationships))
            if exclude_feedback:
                conditions.append("(user_feedback IS NULL OR user_feedback != ALL(%s))")
                params.append(list(exclude_feedback))
            where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
            cur.execute(
                f"SELECT * FROM relationships {where} ORDER BY created_at DESC",
                params or None,
            )
            rows = cur.fetchall()
            return [self._row_to_rel(r) for r in rows]

    @staticmethod
    def _row_to_rel(r) -> "StoredRelationship":
        return StoredRelationship(
            id=r["id"], claim_lo=r["claim_lo"], claim_hi=r["claim_hi"],
            paper_a=r["paper_a"], paper_b=r["paper_b"], relationship=r["relationship"],
            category=r["category"], explanation=r["explanation"],
            stronger_evidence=r["stronger_evidence"], resolution=r["resolution"],
            similarity=r["similarity"], created_at=r["created_at"],
            user_feedback=r.get("user_feedback"),
            user_label=r.get("user_label"), user_note=r.get("user_note"),
        )

    # ── Hypothesis cache ──────────────────────────────────────────────────────

    def list_hypothesis_cache(self, user_paper_ids: list[str],
                              user_id: str | None = None) -> list[dict]:
        """Return hypothesis cache entries for this user, most recent first."""
        with self._cursor() as cur:
            import json as _json

            results = []
            pid_set = set(user_paper_ids)

            if user_id:
                # Primary path: entries saved after user_id column was added
                cur.execute(
                    "SELECT cache_key, payload, grounding, created_at FROM hypothesis_cache "
                    "WHERE user_id = %s ORDER BY created_at DESC",
                    (user_id,),
                )
                for r in cur.fetchall():
                    try:
                        results.append({
                            "cache_key": r["cache_key"],
                            "hypotheses": _json.loads(r["payload"]),
                            "grounding": r["grounding"],
                            "created_at": r["created_at"],
                        })
                    except Exception:
                        continue

            # Legacy path: entries saved before user_id column was added — match by paper_id.
            # Only include if at least one source paper is positively in this user's library.
            # Entries with 0 source papers are excluded — we cannot verify ownership.
            if pid_set:
                cur.execute(
                    "SELECT cache_key, payload, grounding, created_at FROM hypothesis_cache "
                    "WHERE user_id IS NULL ORDER BY created_at DESC"
                )
                for r in cur.fetchall():
                    try:
                        hyps = _json.loads(r["payload"])
                        for h in hyps:
                            papers = [sp.get("paper_id", "") for sp in h.get("supporting_papers", [])]
                            non_empty = [p for p in papers if p]
                            if non_empty and any(p in pid_set for p in non_empty):
                                results.append({
                                    "cache_key": r["cache_key"],
                                    "hypotheses": hyps,
                                    "grounding": r["grounding"],
                                    "created_at": r["created_at"],
                                })
                                break
                    except Exception:
                        continue

            # Sort combined results newest-first
            results.sort(key=lambda x: x.get("created_at") or "", reverse=True)
            return results

    # ── Hypothesis runs (permanent, never invalidated) ────────────────────────

    def save_hypothesis_run(self, run) -> str:
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO hypothesis_runs
                   (id, user_id, paper_ids, research_question, hypotheses, grounding, created_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                (run.id, run.user_id, json.dumps(run.paper_ids), run.research_question,
                 json.dumps(run.hypotheses), run.grounding, run.created_at),
            )
            return run.id

    def list_hypothesis_runs(self, user_id: str, limit: int = 20) -> list:
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM hypothesis_runs WHERE user_id = %s ORDER BY created_at DESC LIMIT %s",
                (user_id, limit),
            )
            rows = cur.fetchall()
            return [self._row_to_hypothesis_run(r) for r in rows]

    def get_hypothesis_run(self, run_id: str):
        with self._cursor() as cur:
            cur.execute("SELECT * FROM hypothesis_runs WHERE id = %s", (run_id,))
            row = cur.fetchone()
            return self._row_to_hypothesis_run(row) if row else None

    def get_recent_hypothesis_run(self, user_id: str, question_hash: str, paper_ids_hash: str,
                                  max_age_minutes: int = 5):
        """Return most recent matching run within max_age_minutes, or None."""
        import hashlib as _hl
        from datetime import timedelta
        cutoff = (datetime.now(UTC) - timedelta(minutes=max_age_minutes)).isoformat()
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM hypothesis_runs WHERE user_id = %s AND created_at > %s "
                "ORDER BY created_at DESC LIMIT 10",
                (user_id, cutoff),
            )
            rows = cur.fetchall()
            for row in rows:
                run = self._row_to_hypothesis_run(row)
                rph = _hl.sha256(json.dumps(sorted(run.paper_ids)).encode()).hexdigest()[:12]
                rqh = _hl.sha256((run.research_question or "").strip().lower().encode()).hexdigest()[:8]
                if rph == paper_ids_hash and rqh == question_hash:
                    return run
            return None

    @staticmethod
    def _row_to_hypothesis_run(r):
        return HypothesisRun(
            id=r["id"], user_id=r["user_id"],
            paper_ids=json.loads(r["paper_ids"]) if r["paper_ids"] else [],
            research_question=r["research_question"],
            hypotheses=json.loads(r["hypotheses"]) if r["hypotheses"] else [],
            grounding=r["grounding"],
            created_at=r["created_at"],
        )

    # ── Clusters ──────────────────────────────────────────────────────────────

    def save_clusters(self, user_id: str, clusters: list) -> None:
        """Replace the user's clusters with `clusters` (an empty list clears
        them, so components that dissolved don't linger)."""
        with self._cursor() as cur:
            cur.execute("DELETE FROM clusters WHERE user_id = %s", (user_id,))
            if not clusters:
                return
            psycopg2.extras.execute_batch(
                cur,
                """INSERT INTO clusters
                   (id, user_id, name, research_question, description, claim_ids,
                    relationship_ids, contradiction_count, support_count, nuance_count,
                    paper_count, created_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                [(c.id, c.user_id, c.name, c.research_question, c.description,
                  json.dumps(c.claim_ids), json.dumps(c.relationship_ids),
                  c.contradiction_count, c.support_count, c.nuance_count,
                  c.paper_count, c.created_at)
                 for c in clusters],
            )

    def list_clusters(self, user_id: str) -> list:
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM clusters WHERE user_id = %s ORDER BY contradiction_count DESC, paper_count DESC",
                (user_id,),
            )
            rows = cur.fetchall()
            return [self._row_to_cluster(r) for r in rows]

    @staticmethod
    def _row_to_cluster(r):
        return Cluster(
            id=r["id"], user_id=r["user_id"], name=r["name"],
            research_question=r["research_question"], description=r["description"],
            claim_ids=json.loads(r["claim_ids"]) if r["claim_ids"] else [],
            relationship_ids=json.loads(r["relationship_ids"]) if r["relationship_ids"] else [],
            contradiction_count=r["contradiction_count"],
            support_count=r["support_count"],
            nuance_count=r["nuance_count"],
            paper_count=r["paper_count"],
            created_at=r["created_at"],
        )


    # ── Users / Auth ──────────────────────────────────────────────────────────

    def _row_to_user(self, row) -> User:
        return User(
            id=row["id"], email=row["email"], password_hash=row["password_hash"],
            api_key_encrypted=row["api_key_encrypted"], model=row["model"],
            digest_email=row["digest_email"], library_name=row["library_name"],
            free_actions_used=row["free_actions_used"],
            free_sonnet_used=row["free_sonnet_used"], created_at=row["created_at"],
            clerk_user_id=row.get("clerk_user_id"),
        )

    def create_user(self, email: str, password_hash: str) -> User:
        """Raises psycopg2.errors.UniqueViolation if email already exists."""
        user = User(id=User.new_id(), email=email, password_hash=password_hash)
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO users
                   (id, email, password_hash, api_key_encrypted, model,
                    digest_email, library_name, free_actions_used, free_sonnet_used, created_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (user.id, user.email, user.password_hash, user.api_key_encrypted,
                 user.model, user.digest_email, user.library_name,
                 user.free_actions_used, user.free_sonnet_used, user.created_at),
            )
            return user

    def get_user_by_email(self, email: str) -> User | None:
        with self._cursor() as cur:
            cur.execute("SELECT * FROM users WHERE email = %s", (email,))
            row = cur.fetchone()
            return self._row_to_user(row) if row else None

    def get_user_by_id(self, user_id: str) -> User | None:
        with self._cursor() as cur:
            cur.execute("SELECT * FROM users WHERE id = %s", (user_id,))
            row = cur.fetchone()
            return self._row_to_user(row) if row else None

    # ── Clerk identity linking ────────────────────────────────
    # The internal `id` stays the durable key for all user data; clerk_user_id
    # is only the link. This is what lets the migration preserve existing papers
    # — we attach Clerk to the existing row rather than re-keying anything.

    def get_user_by_clerk_id(self, clerk_id: str) -> User | None:
        with self._cursor() as cur:
            cur.execute("SELECT * FROM users WHERE clerk_user_id = %s", (clerk_id,))
            row = cur.fetchone()
            return self._row_to_user(row) if row else None

    def update_user_email(self, user_id: str, email: str) -> None:
        with self._cursor() as cur:
            cur.execute("UPDATE users SET email = %s WHERE id = %s", (email, user_id))

    def link_clerk_id(self, user_id: str, clerk_id: str) -> None:
        """Attach a Clerk id to an existing internal user (link-by-email path)."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE users SET clerk_user_id = %s WHERE id = %s",
                (clerk_id, user_id),
            )

    def create_user_for_clerk(self, email: str, clerk_id: str) -> User:
        """Create a fresh internal user backed by Clerk (no local password).
        password_hash is an unusable sentinel so the password path can never
        authenticate this row."""
        user = User(id=User.new_id(), email=email, password_hash="!clerk-managed",
                    clerk_user_id=clerk_id)
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO users
                   (id, email, password_hash, api_key_encrypted, model,
                    digest_email, library_name, free_actions_used, free_sonnet_used,
                    created_at, clerk_user_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (user.id, user.email, user.password_hash, user.api_key_encrypted,
                 user.model, user.digest_email, user.library_name,
                 user.free_actions_used, user.free_sonnet_used, user.created_at,
                 user.clerk_user_id),
            )
            return user

    def try_consume_free_action(self, user_id: str, is_sonnet: bool,
                                action_limit: int, sonnet_limit: int) -> bool:
        """Atomically spend one free action (and one free Sonnet action when
        `is_sonnet`), but only while the user is under both limits. Check and
        increment are a single UPDATE, so concurrent requests can't overshoot."""
        sonnet = 1 if is_sonnet else 0
        with self._cursor() as cur:
            cur.execute(
                "UPDATE users SET free_actions_used = free_actions_used + 1, "
                "free_sonnet_used = free_sonnet_used + %s "
                "WHERE id = %s AND free_actions_used < %s "
                "AND (%s = 0 OR free_sonnet_used < %s) RETURNING id",
                (sonnet, user_id, action_limit, sonnet, sonnet_limit),
            )
            return cur.fetchone() is not None

    def update_user_settings(self, user_id: str, **fields) -> None:
        cols = {k: v for k, v in fields.items() if k in _ALLOWED_SETTING_COLS}
        if not cols:
            return
        set_clause = ", ".join(f"{c} = %s" for c in cols)
        values = list(cols.values()) + [user_id]
        with self._cursor() as cur:
            cur.execute(f"UPDATE users SET {set_clause} WHERE id = %s", values)

    # ── Sessions ──────────────────────────────────────────────────────────────

    def create_session(self, user_id: str, token: str, expires_at: str) -> Session:
        sess = Session(
            token=token, user_id=user_id,
            created_at=datetime.now(UTC).isoformat(),
            expires_at=expires_at,
        )
        with self._cursor() as cur:
            cur.execute(
                "DELETE FROM sessions WHERE user_id = %s AND expires_at < %s",
                (user_id, datetime.now(UTC).isoformat()),
            )
            cur.execute(
                "INSERT INTO sessions (token, user_id, created_at, expires_at) "
                "VALUES (%s, %s, %s, %s)",
                (_token_digest(sess.token), sess.user_id, sess.created_at, sess.expires_at),
            )
            return sess

    def get_session_user(self, token: str) -> tuple[str, User] | None:
        """(expires_at, user) for a session token in ONE query — this runs on
        every authenticated request. None when the token is unknown (sessions
        cascade-delete with their user, so a live row always has a user)."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT s.expires_at AS session_expires_at, u.* "
                "FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token = %s",
                (_token_digest(token),),
            )
            row = cur.fetchone()
            return (row["session_expires_at"], self._row_to_user(row)) if row else None

    def delete_session(self, token: str) -> None:
        with self._cursor() as cur:
            cur.execute("DELETE FROM sessions WHERE token = %s", (_token_digest(token),))

    def delete_sessions_for_user(self, user_id: str) -> None:
        with self._cursor() as cur:
            cur.execute("DELETE FROM sessions WHERE user_id = %s", (user_id,))

    def delete_expired_sessions(self) -> int:
        with self._cursor() as cur:
            cur.execute("DELETE FROM sessions WHERE expires_at < %s",
                        (datetime.now(UTC).isoformat(),))
            return cur.rowcount

    # ── Monitor topics ────────────────────────────────────────────────────────

    def _row_to_monitor_topic(self, r) -> MonitorTopicRow:
        return MonitorTopicRow(
            id=r["id"],
            user_id=r["user_id"],
            name=r["name"],
            keywords=json.loads(r["keywords"]) if isinstance(r["keywords"], str) else r["keywords"],
            sources=json.loads(r["sources"]) if isinstance(r["sources"], str) else r["sources"],
            is_active=r["is_active"],
            last_scanned_at=r.get("last_scanned_at"),
            created_at=r["created_at"],
            cadence=r.get("cadence", "daily"),
        )

    def create_monitor_topic(
        self,
        user_id: str,
        name: str,
        keywords: list[str],
        sources: list[str],
        cadence: str = "daily",
        limit: int = 50,
    ) -> MonitorTopicRow | None:
        """The new topic, or None when the user has one by that name (results are stored by
        name, so a second would overwrite the first's) or already has `limit` of them."""
        topic_id = MonitorTopicRow.new_id()
        now = datetime.now(UTC).isoformat()
        with self._cursor() as cur:
            # One at a time per user, so two requests can't both find the name free.
            cur.execute("SELECT 1 FROM users WHERE id = %s FOR NO KEY UPDATE", (user_id,))
            cur.execute("SELECT count(*) AS n, count(*) FILTER (WHERE lower(trim(name)) = lower(trim(%s))) AS same "
                        "FROM monitor_topics WHERE user_id = %s", (name, user_id))
            have = cur.fetchone()
            if have["same"] or have["n"] >= limit:
                return None
            cur.execute(
                """INSERT INTO monitor_topics
                   (id, user_id, name, keywords, sources, is_active, created_at, cadence)
                   VALUES (%s, %s, %s, %s::jsonb, %s::jsonb, true, %s, %s)
                   RETURNING *""",
                (topic_id, user_id, name,
                 json.dumps(keywords), json.dumps(sources), now, cadence),
            )
            row = cur.fetchone()
            return self._row_to_monitor_topic(row)

    def list_monitor_topics(self, user_id: str) -> list[MonitorTopicRow]:
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM monitor_topics WHERE user_id = %s ORDER BY created_at ASC",
                (user_id,),
            )
            rows = cur.fetchall()
            return [self._row_to_monitor_topic(r) for r in rows]

    def delete_monitor_topic(self, topic_id: str, user_id: str) -> bool:
        """Delete a topic. Checks ownership — returns False if not found/owned."""
        with self._cursor() as cur:
            cur.execute(
                "DELETE FROM monitor_topics WHERE id = %s AND user_id = %s RETURNING id",
                (topic_id, user_id),
            )
            deleted = cur.fetchone() is not None
            return deleted

    def update_monitor_topic(self, topic_id: str, user_id: str,
                             cadence: str | None = None, is_active: bool | None = None) -> bool:
        """Update a topic's cadence and/or active state. Ownership-checked."""
        sets, params = [], []
        if cadence is not None:
            sets.append("cadence = %s")
            params.append(cadence)
        if is_active is not None:
            sets.append("is_active = %s")
            params.append(is_active)
        if not sets:
            return False
        params += [topic_id, user_id]
        with self._cursor() as cur:
            cur.execute(
                f"UPDATE monitor_topics SET {', '.join(sets)} WHERE id = %s AND user_id = %s RETURNING id",
                params,
            )
            ok = cur.fetchone() is not None
            return ok

    # ── Citation-trackable papers + followed authors ──────────────────────────

    def papers_with_external_refs(self, user_id: str) -> list[dict]:
        """Library papers that carry a DOI or arXiv id — the ones the citation
        monitor can resolve on Semantic Scholar."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT id, title, doi, arxiv_id FROM papers "
                "WHERE user_id = %s AND (doi IS NOT NULL OR arxiv_id IS NOT NULL)",
                (user_id,),
            )
            rows = cur.fetchall()
            return [{"id": r["id"], "title": r["title"], "doi": r["doi"], "arxiv_id": r["arxiv_id"]} for r in rows]

    def add_followed_author(self, user_id: str, name: str) -> bool:
        name = name.strip()[:120]
        if not name:
            return False
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO followed_authors (id, user_id, name, created_at)
                   VALUES (%s, %s, %s, %s) ON CONFLICT (user_id, name) DO NOTHING
                   RETURNING id""",
                (str(uuid.uuid4()), user_id, name, datetime.now(UTC).isoformat()),
            )
            created = cur.fetchone() is not None
            return created

    def list_followed_authors(self, user_id: str) -> list[str]:
        with self._cursor() as cur:
            cur.execute("SELECT name FROM followed_authors WHERE user_id = %s ORDER BY name ASC", (user_id,))
            rows = cur.fetchall()
            return [r["name"] for r in rows]

    def remove_followed_author(self, user_id: str, name: str) -> bool:
        with self._cursor() as cur:
            cur.execute(
                "DELETE FROM followed_authors WHERE user_id = %s AND name = %s RETURNING id",
                (user_id, name),
            )
            deleted = cur.fetchone() is not None
            return deleted

    def update_topic_scanned_at(self, topic_id: str) -> None:
        """Record when a topic was last scanned by the scheduler."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE monitor_topics SET last_scanned_at = %s WHERE id = %s",
                (datetime.now(UTC).isoformat(), topic_id),
            )

    def save_monitor_result(
        self,
        user_id: str,
        topic_name: str,
        payload: list,
        papers_found: int,
        papers_relevant: int,
    ) -> None:
        """Upsert the latest scan for one topic. Replaces the previous row for
        this (user, topic) so storage stays bounded to one row per topic and
        the worker can persist-then-release as it streams through topics."""
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO monitor_results
                     (id, user_id, topic_name, payload, papers_found,
                      papers_relevant, scanned_at)
                   VALUES (%s, %s, %s, %s::jsonb, %s, %s, %s)
                   ON CONFLICT (user_id, topic_name) DO UPDATE SET
                     payload=EXCLUDED.payload,
                     papers_found=EXCLUDED.papers_found,
                     papers_relevant=EXCLUDED.papers_relevant,
                     scanned_at=EXCLUDED.scanned_at""",
                (str(uuid.uuid4()), user_id, topic_name, json.dumps(payload),
                 papers_found, papers_relevant,
                 datetime.now(UTC).isoformat()),
            )

    def get_monitor_results(self, user_id: str) -> list[dict]:
        """Return the latest persisted scan results for every topic, newest
        first. Pure DB read — no external calls, no recompute."""
        with self._cursor() as cur:
            cur.execute(
                """SELECT topic_name, payload, papers_found, papers_relevant, scanned_at
                   FROM monitor_results WHERE user_id = %s
                   ORDER BY scanned_at DESC""",
                (user_id,),
            )
            rows = cur.fetchall()
            out = []
            for r in rows:
                payload = r["payload"]
                if isinstance(payload, str):
                    payload = json.loads(payload)
                out.append({
                    "topic": r["topic_name"],
                    "scored_papers": payload,
                    "papers_found": r["papers_found"],
                    "papers_relevant": r["papers_relevant"],
                    "scan_time": r["scanned_at"],
                })
            return out

    def list_users_with_active_topics(self) -> list[User]:
        """Return all users who have at least one active monitor topic.
        Used by the monitor worker to know who to scan for."""
        with self._cursor() as cur:
            cur.execute(
                """SELECT DISTINCT u.*
                   FROM users u
                   INNER JOIN monitor_topics mt ON mt.user_id = u.id
                   WHERE mt.is_active = true"""
            )
            rows = cur.fetchall()
            return [self._row_to_user(r) for r in rows]

    # ── Paper tags ────────────────────────────────────────────────────────────

    def add_paper_tag(self, paper_id: str, user_id: str, tag: str) -> bool:
        """Add a tag to a paper. Returns True if new, False if already existed."""
        tag = tag.strip().lower()[:50]
        if not tag:
            return False
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO paper_tags (id, paper_id, user_id, tag, created_at)
                   VALUES (%s, %s, %s, %s, %s)
                   ON CONFLICT(paper_id, tag) DO NOTHING""",
                (str(uuid.uuid4()), paper_id, user_id, tag,
                 datetime.now(UTC).isoformat()),
            )
            return cur.rowcount > 0

    def remove_paper_tag(self, paper_id: str, user_id: str, tag: str) -> bool:
        with self._cursor() as cur:
            cur.execute(
                "DELETE FROM paper_tags WHERE paper_id = %s AND user_id = %s AND tag = %s",
                (paper_id, user_id, tag.strip().lower()),
            )
            return cur.rowcount > 0

    def get_tags_for_paper(self, paper_id: str) -> list[str]:
        with self._cursor() as cur:
            cur.execute(
                "SELECT tag FROM paper_tags WHERE paper_id = %s ORDER BY tag",
                (paper_id,),
            )
            rows = cur.fetchall()
            return [r["tag"] for r in rows]

    def get_tags_for_papers(self, paper_ids: list[str]) -> dict[str, list[str]]:
        """Batch fetch tags: returns {paper_id: [tag, ...]}."""
        if not paper_ids:
            return {}
        with self._cursor() as cur:
            cur.execute(
                "SELECT paper_id, tag FROM paper_tags WHERE paper_id = ANY(%s) ORDER BY tag",
                (list(paper_ids),),
            )
            rows = cur.fetchall()
            result: dict[str, list[str]] = {pid: [] for pid in paper_ids}
            for r in rows:
                result[r["paper_id"]].append(r["tag"])
            return result

    def get_all_user_tags(self, user_id: str) -> list[str]:
        """Return all distinct tags used by a user, sorted alphabetically."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT DISTINCT tag FROM paper_tags WHERE user_id = %s ORDER BY tag",
                (user_id,),
            )
            rows = cur.fetchall()
            return [r["tag"] for r in rows]

    # ── Relationship feedback ─────────────────────────────────────────────────

    def set_relationship_feedback(self, rel_id: str, user_id: str, verdict: str) -> bool:
        """Store user feedback on a relationship (agree/disagree/flag).
        Returns False if the relationship doesn't exist or isn't owned."""
        with self._cursor() as cur:
            cur.execute(
                """UPDATE relationships SET user_feedback = %(verdict)s,
                       user_label = CASE WHEN %(verdict)s = 'agree' THEN relationship END
                   WHERE id = %(id)s AND (paper_a = ANY(
                       SELECT id FROM papers WHERE user_id = %(user)s
                   ))""",
                {"verdict": verdict, "id": rel_id, "user": user_id},
            )
            updated = cur.rowcount > 0
            return updated

    def set_hypothesis_feedback(self, user_id: str, hyp_id: str, verdict: str | None) -> None:
        """Upsert a 👍/👎 vote on a hypothesis. verdict=None clears the vote
        (toggling the same button off)."""
        with self._cursor() as cur:
            if verdict is None:
                cur.execute(
                    "DELETE FROM hypothesis_feedback WHERE user_id = %s AND hypothesis_id = %s",
                    (user_id, hyp_id),
                )
            else:
                cur.execute(
                    """INSERT INTO hypothesis_feedback (id, user_id, hypothesis_id, verdict, created_at)
                       VALUES (%s, %s, %s, %s, %s)
                       ON CONFLICT (user_id, hypothesis_id) DO UPDATE SET
                         verdict = EXCLUDED.verdict, created_at = EXCLUDED.created_at""",
                    (str(uuid.uuid4()), user_id, hyp_id, verdict,
                     datetime.now(UTC).isoformat()),
                )

    def get_hypothesis_feedback(self, user_id: str) -> dict[str, str]:
        """Return {hypothesis_id: verdict} for all of a user's votes."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT hypothesis_id, verdict FROM hypothesis_feedback WHERE user_id = %s",
                (user_id,),
            )
            rows = cur.fetchall()
            return {r["hypothesis_id"]: r["verdict"] for r in rows}

