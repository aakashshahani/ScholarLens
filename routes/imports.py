"""Finding papers in arXiv, Semantic Scholar and OpenAlex, and adding them."""

from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import Field, field_validator

import auth as authlib
from agents.paper_import import ImportResult
from config import settings
from db.clean_text import Body
from db.database import User
from server import access, background, caches, services
from utils import abstracts
from utils.pdf_parser import PDFRejected

router = APIRouter()


class ImportSearchRequest(Body):
    query: str = Field(..., min_length=1, max_length=500)
    sources: list[str] = ["arxiv", "semantic_scholar"]
    max_per_source: int = Field(5, ge=1, le=20)


_AuthorName = Annotated[str, Field(min_length=1, max_length=300)]
ALLOWED_SOURCES = {"semantic_scholar", "openalex", "arxiv"}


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
        if v not in ALLOWED_SOURCES:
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


# ── Import ───────────────────────────────────────────────────

@router.post("/api/import/search")
@services.limiter.limit(settings.rl_import_search)
def import_search(request: Request, req: ImportSearchRequest,
                  user: User = Depends(authlib.get_current_user)):
    results = services.importer.search(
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


@router.post("/api/import/lookup")
@services.limiter.limit(settings.rl_import_lookup)
def import_lookup(request: Request, req: ImportLookupRequest, user: User = Depends(authlib.get_current_user)):
    """Look up a paper by arXiv ID, DOI, or URL."""
    result = services.importer.lookup(req.identifier)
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


@router.post("/api/import/add")
@services.limiter.limit(settings.rl_import_add)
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
    existing = services.db.find_duplicate(req.title, doi=req.doi, arxiv_id=arxiv_id, user_id=user.id)
    if existing:
        return {
            "id": existing.id,
            "title": existing.title,
            "status": "duplicate",
            "message": f"This paper is already in your library: \"{existing.title}\".",
        }

    # Meter before downloading, so a 402 never leaves a fetched file behind.
    user_key = authlib.resolve_user_api_key(user)
    model = access.resolve_model_and_meter(user)

    pdf_path = services.importer.download_pdf(result)
    if not pdf_path:
        raise HTTPException(
            status_code=400,
            detail="PDF download failed. The paper may not have an open-access PDF.",
        )

    # Ingest into library (removes the downloaded file when done)
    try:
        paper = services.agent.ingest_pdf(pdf_path, filename=pdf_path.name, api_key=user_key,
                                 model=model, user_id=user.id)
    except PDFRejected as e:
        raise HTTPException(status_code=e.status_code, detail=e.message) from None

    # Update metadata from the source (better than what PDF extraction finds),
    # and stamp ownership in the same write.
    services.db.update_imported_paper(
        paper.id, title=req.title, authors=req.authors,
        abstract=abstracts.normalize_abstract(req.abstract), year=req.year,
        source=req.source, doi=req.doi, arxiv_id=arxiv_id, user_id=user.id,
    )

    # Analyze in background
    background_tasks.add_task(background.in_job_thread, background.analyze_paper_bg, paper.id, user_key, model)
    caches.invalidate_library_caches()

    return {
        "id": paper.id,
        "title": req.title,
        "status": "analyzing",
        "message": "Paper imported and queued for analysis.",
    }
