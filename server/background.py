"""Background jobs: starting one per user and feature, finishing it, and failing it with a message safe to show."""

import hashlib
import json
import logging
from collections.abc import Callable

import anyio
from anthropic import APIError
from fastapi import HTTPException

from db.job_store import DifferentRequestRunning, JobStore
from server import caches, services

log = logging.getLogger(__name__)

# ── Background task helper ───────────────────────────────────

# Slow work (AI calls, reading PDFs) has its own threads. In the shared ones, 40 slow jobs held
# every thread and nobody could even open their library.
_JOB_THREADS = anyio.CapacityLimiter(16)


async def in_job_thread(fn, *args):
    return await anyio.to_thread.run_sync(fn, *args, limiter=_JOB_THREADS)


def reanalyze_bg(job_id: str, paper_id: str, api_key: str | None, model: str):
    try:
        analyze_paper_bg(paper_id, api_key, model, True)
    finally:
        finish_job(job_id, None)


def analyze_paper_bg(paper_id: str, api_key: str | None = None, model: str | None = None,
                     force: bool = False):
    """Background task for paper analysis. Runs on the caller's BYOK key when
    provided, else the server key; `model` is the resolved, tier-capped model.
    force=True regenerates every analysis (and re-embeds if the paper has no
    vectors) — what the Re-analyze button promises."""
    analysis_failed.pop(paper_id, None)
    try:
        results = services.agent.analyze_paper(paper_id, api_key=api_key, model=model, force=force)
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
        caches.invalidate_library_caches()


# paper_id -> why its last background analysis did not finish, so the status
# endpoint can say "failed" instead of leaving the UI polling until it times out.
# In memory and bounded: after a restart the UI falls back to its timeout.
analysis_failed: dict[str, str] = {}
_ANALYSIS_FAILED_MAX = 1000


def _record_analysis_failure(paper_id: str, message: str) -> None:
    if len(analysis_failed) >= _ANALYSIS_FAILED_MAX:
        analysis_failed.pop(next(iter(analysis_failed)), None)
    analysis_failed[paper_id] = message


# ── Background job store ──────────────────────────────────────────────────
# Rows in Postgres (db/job_store.py), so a job survives a restart and one user
# can't run the same feature twice, however many workers there are.
job_store = JobStore(services.db._cursor)


def finish_job(job_id: str, result):
    job_store.settle(job_id, "done", result=result)


def _fail_job(job_id: str, error: str):
    job_store.settle(job_id, "error", error=error)


# Messages the agents raise on purpose for the user; anything else is internal
# (SQL, provider responses, file paths) and is logged, not returned by polling.
_PUBLIC_JOB_ERRORS = {
    "Search is temporarily unavailable. Please try again.",
    "Could not generate an answer right now. Please try again.",
}

_KEY_ERRORS = {"AuthenticationError", "PermissionDeniedError"}


def fail_job_from(job_id: str, exc: Exception):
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


def job_fingerprint(*parts) -> str:
    """A stable hash of what a request asked for (body fields, resolved scope)."""
    blob = json.dumps(parts, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


def start_job(user_id: str, endpoint: str, fingerprint: str | None = None,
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
        job_id, created = job_store.start(user_id, endpoint, fingerprint)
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
            fail_job_from(job_id, e)
        raise
    return job_id, True, prepared
