"""Test setup: a real Postgres with pgvector, fake LLM and embedding clients.

The database is the one piece not faked, because ownership checks, the
relationship upsert and vector search are all SQL. Point TEST_DATABASE_URL at
any throwaway Postgres with the pgvector extension available, for example:

    docker run -d -p 55432:5432 -e POSTGRES_PASSWORD=test \
        -e POSTGRES_DB=scholarlens_test pgvector/pgvector:pg16

Every table is truncated between tests.
"""

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

TEST_DB = os.getenv("TEST_DATABASE_URL", "postgresql://postgres:test@localhost:55432/scholarlens_test")

# Configure before anything imports config.settings. Never let a developer's
# .env point the suite at a real database or real API keys.
os.environ.update({
    "DATABASE_URL": TEST_DB,
    "ENV": "development",
    "ANTHROPIC_API_KEY": "sk-ant-test",
    "VOYAGE_API_KEY": "pa-test",
    "SERVER_PAID_APIS": "on",  # both APIs are fakes here
    "FERNET_KEY": "Rk9yVGVzdHNPbmx5Tm90QVJlYWxLZXlfXzEyMzQ1Njc=",
    "COOKIE_SECURE": "false",
    "ENABLE_INPROCESS_MONITOR": "false",
    "AUTH_PROVIDER": "password",
    "FREE_ACTION_LIMIT": "1000",
    "FREE_SONNET_LIMIT": "2",
    "MIN_PDF_TEXT_CHARS": "20",  # the fake PDFs are a few lines long
    "RL_DEFAULT": "100000/hour",
    "RL_REGISTER": "100000/hour",
    "RL_LOGIN": "100000/minute",
    "RL_UPLOAD": "100000/hour",
    "RL_SEARCH": "100000/hour",
    "RL_CONTRADICTIONS": "100000/hour",
    "RL_DEMO": "100000/hour",
    "ADMIN_TOKEN": "",
    "GMAIL_USER": "",
    "GMAIL_APP_PASSWORD": "",
})
os.environ["UPLOAD_DIR"] = str(ROOT / "tests" / ".uploads")

import anthropic  # noqa: E402
import voyageai  # noqa: E402
from fakes import FakeAnthropic, FakeVoyage  # noqa: E402

LLM = FakeAnthropic()
VOYAGE = FakeVoyage()
anthropic.Anthropic = lambda *a, **k: LLM  # agents import the name at module load
voyageai.Client = lambda *a, **k: VOYAGE

from fastapi.testclient import TestClient  # noqa: E402

import api  # noqa: E402
from utils import llm as metered  # noqa: E402

TABLES = [
    "hypothesis_feedback", "followed_authors", "monitor_results", "paper_tags",
    "monitor_topics", "sessions", "clusters", "hypothesis_runs", "hypothesis_cache",
    "relationships", "claims", "analysis_results", "chunks", "embeddings", "papers", "users",
    "llm_usage", "background_jobs", "shared_reports",
]


def _truncate():
    with api.db._cursor() as cur:
        cur.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        existing = {r["tablename"] for r in cur.fetchall()}
        tables = [t for t in TABLES if t in existing]
        cur.execute("TRUNCATE " + ", ".join(tables) + " CASCADE")


def scalar(sql: str, params: tuple = ()):
    """First column of the first row (the app's cursors return dict rows)."""
    with api.db._cursor() as cur:
        cur.execute(sql, params)
        row = cur.fetchone()
        return next(iter(row.values())) if row else None


def column(sql: str, params: tuple = ()) -> list:
    with api.db._cursor() as cur:
        cur.execute(sql, params)
        return [next(iter(r.values())) for r in cur.fetchall()]


@pytest.fixture(autouse=True)
def clean_state():
    _truncate()
    LLM.calls.clear()
    metered._reserved_usd = metered._unlogged_usd = 0.0
    LLM.stronger_evidence = "neither"
    api.limiter.reset()
    api._demo_available_cache.update(value=False, checked=0.0)
    for cache in ("_insight_cache", "_ask_cache"):
        obj = getattr(api, cache, None)
        if hasattr(obj, "clear"):
            obj.clear()
    yield


@pytest.fixture
def llm():
    return LLM


@pytest.fixture
def client():
    with TestClient(api.app) as c:
        yield c


def _signup(c: TestClient, email: str, password: str = "correct horse battery") -> TestClient:
    r = c.post("/api/auth/register", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return c


@pytest.fixture
def alice():
    with TestClient(api.app) as c:
        yield _signup(c, "alice@example.com")


@pytest.fixture
def bob():
    with TestClient(api.app) as c:
        yield _signup(c, "bob@example.com")
