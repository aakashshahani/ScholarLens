"""Semantic search and Ask."""

import logging
import time

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import Field

import auth as authlib
from config import settings
from db.clean_text import Body
from db.database import User
from server import access, background, caches, services
from utils.llm import require_paid_apis

log = logging.getLogger(__name__)
router = APIRouter()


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


# ── Search & QA ──────────────────────────────────────────────

@router.post("/api/search")
@services.limiter.limit(settings.rl_search)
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
    owned_ids = services.db.list_paper_ids_for_user(user.id)
    if not owned_ids:
        return []

    if not settings.voyage_api_key:
        raise HTTPException(status_code=503, detail="Search is not configured on this server (missing VOYAGE_API_KEY).")

    require_paid_apis()  # the query itself has to be embedded

    indexed = services.agent.vector_store.count_for_papers(owned_ids)
    if indexed == 0:
        raise HTTPException(
            status_code=409,
            detail=("None of your papers have been indexed for search yet. "
                    "Open each paper and click 'Re-analyze' to enable search."),
        )

    try:
        results = services.agent.vector_store.search(
            query=req.query,
            n_results=req.n_results,
            paper_id=req.paper_id,
            paper_ids=owned_ids,
        )
    except Exception as exc:
        log.warning(f"[search] {exc}")
        raise HTTPException(status_code=503, detail="Search temporarily unavailable.") from exc

    paper_title_map = services.db.get_paper_titles(list({r.paper_id for r in results}))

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


def _ask_bg(job_id: str, question: str, paper_id: str | None,
             paper_ids: list[str], api_key: str | None, model: str,
             cache_key: str, history: list[dict] | None = None):
    """Background task for Ask — simple single-pass RAG, low memory footprint."""
    try:
        answer, sources = services.agent.ask(
            question,
            paper_id=paper_id,
            paper_ids=paper_ids,
            api_key=api_key,
            model=model,
            history=history,
            return_sources=True,
        )
        with caches.ask_lock:
            caches.ask_cache[cache_key] = {"answer": answer, "sources": sources, "ts": time.time()}
            caches.prune_ask_cache()
        background.finish_job(job_id, {"answer": answer, "sources": sources, "cached": False})
    except Exception as e:
        background.fail_job_from(job_id, e)


@router.post("/api/ask")
@services.limiter.limit(settings.rl_ask)
def ask_question(request: Request, req: AskRequest,
                 background_tasks: BackgroundTasks,
                 user: User = Depends(authlib.get_current_user)):
    """Simple RAG Ask — one embed + one pgvector search + one LLM call.
    Runs as a background task to avoid blocking the main thread."""
    history = [{"role": m.role, "content": m.content} for m in req.history] if req.history else None
    _cache_key = caches.ask_cache_key(user.id, req.question, req.paper_id, history)
    with caches.ask_lock:
        entry = caches.ask_cache.get(_cache_key)
    if entry is not None and time.time() - entry["ts"] < caches.ASK_CACHE_TTL:
        job_id = background.job_store.add_finished(
            user.id, "ask", {"answer": entry["answer"], "sources": entry.get("sources", []), "cached": True})
        return {"job_id": job_id, "status": "done", "cached": True}
    fingerprint = background.job_fingerprint(req.model_dump())
    job_id, created, prepared = background.start_job(user.id, "ask", fingerprint, lambda: access.key_and_model(user))
    if not created:
        return {"job_id": job_id, "status": "running"}
    api_key, model = prepared
    background_tasks.add_task(
        background.in_job_thread, _ask_bg, job_id, req.question, req.paper_id,
        access.owned_ids(user), api_key, model, _cache_key, history,
    )
    return {"job_id": job_id, "status": "running"}
