"""Health checks, admin maintenance and job polling."""

import logging
import os

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

import auth as authlib
from config import settings
from db.database import User
from server import access, background, services
from utils import abstracts
from utils.llm import daily_budget_usd as llm_daily_budget_usd
from utils.llm import paid_apis_on

log = logging.getLogger(__name__)
router = APIRouter()


# ── Health Check ─────────────────────────────────────────────

@router.api_route("/health", methods=["GET", "HEAD"])
@services.limiter.exempt
async def health_root():
    """Is the process up? For Render's probe, which restarts the service when this fails, so it
    leaves the database out: a restart can't fix that. /api/ready checks it. `async`, so it needs
    no thread: with every thread busy it would answer late, and the restart would lose their work."""
    return {"status": "ok"}


@router.api_route("/api/ready", methods=["GET", "HEAD"])
@services.limiter.limit("60/minute", key_func=services.client_ip)
def ready(request: Request):
    """Can the app do its job? For uptime checks: 503 when the database doesn't answer. Also
    says which commit is running, so a deploy can be confirmed."""
    version = os.getenv("RENDER_GIT_COMMIT", "")[:7] or "local"
    try:
        with services.db._cursor() as cur:
            cur.execute("SELECT 1")
    except Exception as e:
        log.error("not ready: the database did not answer (%s)", type(e).__name__)
        return JSONResponse(status_code=503, content={"status": "unavailable", "database": False, "version": version})
    return {"status": "ready", "database": True, "ai_paused": not paid_apis_on(), "version": version}


@router.get("/api/health")
@services.limiter.exempt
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
    paper_count, latest_paper = services.db.paper_stats(user.id)
    owned = services.db.list_paper_ids_for_user(user.id) if paper_count else []
    return {
        "status": status,
        "errors": errors,
        "papers": paper_count,
        "embeddings": services.agent.vector_store.count_for_papers(owned),
        "library_fingerprint": f"{paper_count}:{latest_paper}",
        "ai_paused": not paid_apis_on(),
    }


@router.get("/api/admin/llm-usage", dependencies=[Depends(access.require_admin)])
def llm_usage(days: int = 30):
    """What Claude calls cost, per purpose and model, over the last `days`.
    Read from the llm_usage ledger that utils/llm.create() writes."""
    days = max(1, min(days, 365))
    return {
        "days": days,
        "server_spend_today_usd": services.db.llm_spend_today("server"),
        "server_daily_budget_usd": llm_daily_budget_usd(),
        "by_purpose": services.db.llm_usage_summary(days),
    }


@router.post("/api/admin/fix-abstracts", dependencies=[Depends(access.require_admin)])
def fix_abstracts():
    """
    Re-fetch full abstracts for arXiv papers whose stored abstract is short
    (under 400 chars) — these were truncated at import time by the [:300] slice
    that previously existed in the search/lookup response serializers.

    Safe to run multiple times — only updates papers where the new abstract
    is longer than what's stored.
    """
    papers = services.db.list_papers(limit=200)
    updated = 0
    for p in papers:
        if p.source != "arxiv":
            continue
        if p.abstract and len(p.abstract) >= 400:
            continue
        # Re-fetch by the stored arXiv id (exact); title search only as a fallback,
        # since a fuzzy title match could overwrite the abstract of the wrong paper.
        try:
            result = (services.importer.arxiv.fetch_by_id(p.arxiv_id) if p.arxiv_id
                      else services.importer.lookup(p.title))
            if result and result.abstract and len(result.abstract) > len(p.abstract or ""):
                services.db.update_paper_abstract(p.id, abstracts.normalize_abstract(result.abstract))
                updated += 1
                log.info(f"Fixed abstract for: {p.title[:60]}")
        except Exception as e:
            log.warning(f"Failed to fix abstract for {p.title[:40]}: {e}")
    return {"updated": updated, "checked": sum(1 for p in papers if p.source == "arxiv")}


# ── Contradictions ───────────────────────────────────────────

# ── Job polling ──────────────────────────────────────────────────────────

@router.get("/api/jobs/{job_id}")
def get_job(job_id: str, user: User = Depends(authlib.get_current_user)):
    """Poll a background job. Returns status + result when done."""
    job = background.job_store.get(job_id, user.id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    return {
        "job_id": job_id,
        "status": job["status"],
        "result": job["result"],
        "error": job["error"],
        "endpoint": job["endpoint"],
    }
