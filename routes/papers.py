"""The library: listing, uploading, analysing, tagging, citing and deleting papers."""

import functools
import logging
import os
import re
import re as _re

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import PlainTextResponse
from pydantic import Field

import auth as authlib
from config import settings
from db import Paper
from db.clean_text import Body
from db.database import User
from server import access, background, caches, middleware, services
from utils import citations
from utils.pdf_parser import ExtractedPaper, PDFRejected
from utils.pdf_sandbox import read_pdf

log = logging.getLogger(__name__)
router = APIRouter()


# ── Upload helpers ───────────────────────────────────────────
def safe_display_name(name: str | None) -> str:
    """Sanitize a client-supplied filename for DISPLAY/storage only — never for
    the on-disk path. Strips any directory components and disallowed chars."""
    if not name:
        return "upload.pdf"
    base = os.path.basename(name.replace("\\", "/"))
    base = re.sub(r"[^A-Za-z0-9._ -]", "_", base).strip()
    base = base[:120]
    return base or "upload.pdf"


# ── Papers ───────────────────────────────────────────────────

@router.get("/api/papers")
def list_papers(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0, le=1_000_000),
                tag: str | None = Query(None),
                user: User = Depends(authlib.get_current_user)):
    papers = services.db.list_papers(limit=limit, offset=offset, user_id=user.id, tag=tag)
    if not papers:
        return []
    paper_ids = [p.id for p in papers]
    # Batch fetch — 3 DB calls instead of 3N (N+1 fix)
    analyses_map = services.db.get_analyses_for_papers(paper_ids)
    claim_counts = services.db.get_claim_counts_for_papers(paper_ids)
    tags_map = services.db.get_tags_for_papers(paper_ids)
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


@router.get("/api/papers/{paper_id}")
def get_paper(paper_id: str, user: User = Depends(authlib.get_current_user)):
    paper = access.require_owned_paper(paper_id, user)
    analyses = services.db.get_analyses_for_paper(paper_id)
    chunk_count = services.db.count_chunks_for_paper(paper_id)
    paper_tags = services.db.get_tags_for_paper(paper_id)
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


@router.delete("/api/papers/{paper_id}")
def delete_paper(paper_id: str, user: User = Depends(authlib.get_current_user)):
    access.require_owned_paper(paper_id, user)
    # Capture this paper's claim IDs before the cascade removes them,
    # so we can also purge relationships that reference them.
    claim_ids = [c.id for c in services.db.get_claims_for_paper(paper_id)]
    # Remove from vector store first, then DB (cascade deletes chunks, analyses, claims)
    services.agent.vector_store.delete_paper_chunks(paper_id)
    services.db.delete_paper(paper_id)
    # Purge relationships referencing this paper's claims (no FK cascade on those)
    services.db.delete_relationships_for_claims(claim_ids)
    caches.invalidate_library_caches()
    return {"status": "deleted", "id": paper_id}


@router.get("/api/papers/{paper_id}/status")
def paper_status(paper_id: str, user: User = Depends(authlib.get_current_user)):
    """Check analysis completion status."""
    paper = access.require_owned_paper(paper_id, user)
    analyses = services.db.get_analyses_for_paper(paper_id)
    analysis_types = [a.analysis_type for a in analyses]
    all_types = {"summary", "methods", "findings", "limitations", "key_claims", "research_gaps"}
    complete = all_types.issubset(set(analysis_types))
    error = None if complete else background.analysis_failed.get(paper_id)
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


async def _read_pdf_upload(file: UploadFile) -> ExtractedPaper:
    """The text of one uploaded PDF, after a bounded read. Raises _UploadRejected."""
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
        return await background.in_job_thread(functools.partial(
            read_pdf, bytes(buf), max_pages=settings.max_pdf_pages,
            max_chars=settings.max_pdf_text_chars, min_chars=settings.min_pdf_text_chars))
    except PDFRejected as e:
        raise _UploadRejected(e.status_code, e.message) from None


def _ingest_upload(content: ExtractedPaper, client_filename: str | None, user: User,
                   api_key: str | None, model: str) -> tuple[str, Paper]:
    """Ingest and dedup one validated PDF. Blocking (an LLM metadata call,
    embedding), so callers run it in a job thread. Returns (status, paper) where status is
    "duplicate" (paper = the existing copy) or "analyzing"."""
    try:
        paper = services.agent.ingest_pdf(content, filename=safe_display_name(client_filename), api_key=api_key,
                                 model=model, user_id=user.id)
    except PDFRejected as e:
        raise _UploadRejected(e.status_code, e.message) from None

    # Dedup is per-user: a paper already in THIS user's library is a duplicate;
    # the same paper in another user's library is not (each owner keeps a copy).
    existing = services.db.find_duplicate(paper.title, doi=paper.doi, arxiv_id=paper.arxiv_id,
                                 user_id=user.id, exclude_id=paper.id)
    if existing:
        services.agent.vector_store.delete_paper_chunks(paper.id)
        services.db.delete_paper(paper.id)
        return "duplicate", existing

    return "analyzing", paper


@router.post("/api/papers/upload")
@services.limiter.limit(settings.rl_upload)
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
    model = await run_in_threadpool(access.resolve_model_and_meter, user)
    try:
        status, paper = await background.in_job_thread(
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

    # Analyze in background (the six analyses run in parallel)
    background_tasks.add_task(background.in_job_thread, background.analyze_paper_bg, paper.id, user_key, model)
    caches.invalidate_library_caches()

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


@router.post("/api/papers/{paper_id}/reanalyze")
@services.limiter.limit(settings.rl_upload)
def reanalyze_paper(request: Request, paper_id: str, background_tasks: BackgroundTasks = BackgroundTasks(),
                    user: User = Depends(authlib.get_current_user)):
    """Re-run analysis on an already-ingested paper."""
    access.require_owned_paper(paper_id, user)
    # Meter first: a 402 must not leave the paper with its claims wiped. As a job, so that asking
    # again while it runs joins it: three clicks used to pay for and store three analyses.
    job_id, created, prepared = background.start_job(user.id, f"analysis:{paper_id}", None,
                                                         lambda: access.key_and_model(user))
    if not created:
        return {"id": paper_id, "status": "analyzing"}
    api_key, model = prepared
    # Invalidate cached claims + their relationships so they're freshly derived
    claim_ids = [c.id for c in services.db.get_claims_for_paper(paper_id)]
    services.db.delete_claims_for_paper(paper_id)
    services.db.delete_relationships_for_claims(claim_ids)
    background_tasks.add_task(background.in_job_thread, background.reanalyze_bg, job_id, paper_id, api_key, model)
    caches.invalidate_library_caches()
    return {"id": paper_id, "status": "analyzing"}


# ── Batch upload ──────────────────────────────────────────────────────────────

@router.post("/api/papers/upload-batch")
@services.limiter.limit(settings.rl_upload_batch)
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
    if len(files) > middleware.MAX_BATCH_FILES:
        raise HTTPException(status_code=400, detail=f"Maximum {middleware.MAX_BATCH_FILES} files per batch.")

    results = []
    user_key = authlib.resolve_user_api_key(user)

    for file in files:
        name = file.filename or "unknown"
        try:
            content = await _read_pdf_upload(file)
            model = await run_in_threadpool(access.resolve_model_and_meter, user)
            status, paper = await background.in_job_thread(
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
        background_tasks.add_task(background.in_job_thread, background.analyze_paper_bg, paper.id, user_key, model)
        results.append({"filename": name, "status": "analyzing",
                        "id": paper.id, "title": paper.title})

    caches.invalidate_library_caches()
    return {"results": results, "total": len(results),
            "queued": sum(1 for r in results if r["status"] == "analyzing")}


# ── Tags ──────────────────────────────────────────────────────────────────────

class TagRequest(Body):
    tag: str = Field(..., min_length=1, max_length=50)


@router.get("/api/tags")
def list_tags(user: User = Depends(authlib.get_current_user)):
    """Return all distinct tags used by this user."""
    return {"tags": services.db.get_all_user_tags(user.id)}


@router.post("/api/papers/{paper_id}/tags")
def add_tag(paper_id: str, req: TagRequest,
            user: User = Depends(authlib.get_current_user)):
    access.require_owned_paper(paper_id, user)
    created = services.db.add_paper_tag(paper_id, user.id, req.tag)
    return {"tag": req.tag.strip().lower(), "created": created}


@router.delete("/api/papers/{paper_id}/tags/{tag}")
def remove_tag(paper_id: str, tag: str,
               user: User = Depends(authlib.get_current_user)):
    access.require_owned_paper(paper_id, user)
    deleted = services.db.remove_paper_tag(paper_id, user.id, tag)
    return {"tag": tag, "deleted": deleted}


@router.get("/api/papers/{paper_id}/export")
def export_paper_citation(
    paper_id: str,
    fmt: str = Query("bibtex", alias="format", pattern="^(bibtex|ris|apa|chicago|mla)$"),
    user: User = Depends(authlib.get_current_user),
):
    paper = access.require_owned_paper(paper_id, user)
    safe_title = re.sub(r"[^a-zA-Z0-9_-]", "_", paper.title[:40])
    if fmt == "ris":
        content = citations.format_ris(paper)
        media_type = "application/x-research-info-systems"
        filename = f"{safe_title}.ris"
    elif fmt == "apa":
        content = citations.format_apa(paper)
        media_type = "text/plain; charset=utf-8"
        filename = f"{safe_title}_apa.txt"
    elif fmt == "chicago":
        content = citations.format_chicago(paper)
        media_type = "text/plain; charset=utf-8"
        filename = f"{safe_title}_chicago.txt"
    elif fmt == "mla":
        content = citations.format_mla(paper)
        media_type = "text/plain; charset=utf-8"
        filename = f"{safe_title}_mla.txt"
    else:
        content = citations.format_bibtex(paper)
        media_type = "application/x-bibtex"
        filename = f"{safe_title}.bib"
    return PlainTextResponse(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
