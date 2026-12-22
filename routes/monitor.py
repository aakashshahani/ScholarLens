"""Topics, followed authors, citations and the email digest."""

import logging
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import Field, field_validator

import auth as authlib
from agents import MonitorTopic
from agents.monitoring_agent import email_problem
from config import settings
from db.clean_text import Body
from db.database import User
from routes import imports
from server import access, background, services

log = logging.getLogger(__name__)
router = APIRouter()

MAX_TOPICS = MAX_AUTHORS = 50
_Keyword = Annotated[str, Field(min_length=1, max_length=200)]


class _MonitorTopicInput(Body):
    name: str = Field(..., min_length=1, max_length=120)
    keywords: list[_Keyword] = Field(..., min_length=1, max_length=10)
    sources: list[str] = Field(default=["semantic_scholar", "openalex", "arxiv"], max_length=3)

    @field_validator("sources", mode="before")
    @classmethod
    def _valid_sources(cls, v):
        bad = [s for s in (v or []) if s not in imports.ALLOWED_SOURCES]
        if bad:
            raise ValueError(f"Unknown sources: {bad}")
        return v


class MonitorRequest(Body):
    topics: list[_MonitorTopicInput] = Field(..., min_length=1, max_length=10)
    email: str | None = Field(None, max_length=320)
    relevance_threshold: float = Field(0.5, ge=0.0, le=1.0)
    max_per_source: int = Field(5, ge=1, le=20)


class MonitorTopicRequest(Body):
    name: str = Field(..., min_length=1, max_length=120)
    keywords: list[_Keyword] = Field(..., min_length=1, max_length=10)
    sources: list[str] = Field(
        default=["semantic_scholar", "openalex", "arxiv"],
        max_length=3,
    )
    cadence: str = Field("daily", pattern="^(daily|weekly|paused)$")

    @field_validator("sources", mode="before")
    @classmethod
    def _valid_sources(cls, v):
        bad = [s for s in (v or []) if s not in imports.ALLOWED_SOURCES]
        if bad:
            raise ValueError(f"Unknown sources: {bad}")
        return v


# ── Monitor ──────────────────────────────────────────────────

def _persisted_digests(user_id: str, topic_names: set[str]) -> list[dict]:
    """Read the persisted monitor_results rows for the given topics and shape
    them into the MonitorDigest payload the frontend expects. Pure DB read."""
    digests = []
    for r in services.db.get_monitor_results(user_id):
        if r["topic"] not in topic_names:
            continue
        digests.append({
            "topic": r["topic"],
            "papers_found": r["papers_found"],
            "papers_relevant": r["papers_relevant"],
            "scan_time": r["scan_time"],
            "papers": r["scored_papers"],  # already title/authors/url/score/reason
        })
    return digests


def _monitor_scan_bg(job_id: str, topics: list, recipient: str | None,
                      max_per_source: int, relevance_threshold: float,
                      user_id: str, api_key: str | None, model: str):
    try:
        # Memory-bounded path: persists each topic as it goes, so the scan never
        # holds every topic's results at once. We then read the persisted rows
        # back (a cheap DB read) to build the UI payload — this shows results
        # whether or not an email digest was requested.
        _kept, email_sent, email_error, sources_failed = services.monitor.run_scan_persisted(
            topics=topics,
            user_id=user_id,
            recipient=recipient,
            max_per_source=max_per_source,
            relevance_threshold=relevance_threshold,
            api_key=api_key,
            model=model,
        )
        digests = _persisted_digests(user_id, {t.name for t in topics})
        background.finish_job(job_id, {
            "digests": digests,
            "email_requested": bool(recipient),
            "email_sent": email_sent,
            "email_error": email_error,
            "sources_failed": sources_failed,
        })
    except Exception as e:
        background.fail_job_from(job_id, e)


@router.post("/api/monitor/scan")
@services.limiter.limit(settings.rl_monitor)
def monitor_scan(request: Request, req: MonitorRequest,
                 background_tasks: BackgroundTasks,
                 user: User = Depends(authlib.get_current_user)):
    """Run monitoring scan — returns job_id immediately, scans in background."""
    # The digest is sent from the server's mail account, so it may only go to
    # the caller's own addresses — never an arbitrary recipient.
    recipient = (req.email or "").strip() or None
    if recipient:
        if recipient.lower() != user.email.lower():
            raise HTTPException(status_code=400,
                                detail="Digests can only be sent to your account email.")

    topics = [
        MonitorTopic(
            name=t.name,
            keywords=[str(k) for k in t.keywords],
            sources=t.sources,
        )
        for t in req.topics
    ]
    fingerprint = background.job_fingerprint(req.model_dump())
    job_id, created, prepared = background.start_job(user.id, "monitor_scan", fingerprint,
                                                         lambda: access.key_and_model(user))
    if not created:
        return {"job_id": job_id, "status": "running"}
    api_key, model = prepared
    background_tasks.add_task(
        background.in_job_thread, _monitor_scan_bg, job_id, topics, recipient,
        req.max_per_source, req.relevance_threshold,
        user.id, api_key, model,
    )
    return {"job_id": job_id, "status": "running"}


@router.get("/api/monitor/results")
def get_monitor_results(user: User = Depends(authlib.get_current_user)):
    """Latest persisted scan results across all topics — a pure DB read, zero
    external calls. Lets the monitor page render instantly on load and survive
    restarts, instead of re-running a scan every visit."""
    rows = services.db.get_monitor_results(user.id)
    return {
        "digests": [
            {
                "topic": r["topic"],
                "papers_found": r["papers_found"],
                "papers_relevant": r["papers_relevant"],
                "scan_time": r["scan_time"],
                "papers": r["scored_papers"],
            }
            for r in rows
        ]
    }


@router.get("/api/monitor/topics")
def list_monitor_topics(user: User = Depends(authlib.get_current_user)):
    """Return all saved monitor topics for the current user."""
    topics = services.db.list_monitor_topics(user.id)
    return [
        {
            "id": t.id,
            "name": t.name,
            "keywords": t.keywords,
            "sources": t.sources,
            "is_active": t.is_active,
            "cadence": t.cadence,
            "last_scanned_at": t.last_scanned_at,
            "created_at": t.created_at,
        }
        for t in topics
    ]


@router.post("/api/monitor/topics")
def create_monitor_topic(
    req: MonitorTopicRequest,
    user: User = Depends(authlib.get_current_user),
):
    """Save a new monitor topic for the current user."""
    valid_sources = {"semantic_scholar", "openalex", "arxiv"}
    sources = [s for s in req.sources if s in valid_sources]
    if not sources:
        sources = ["semantic_scholar", "openalex", "arxiv"]
    keywords = [k.strip() for k in req.keywords if k.strip()]
    if not keywords:
        raise HTTPException(status_code=400, detail="At least one keyword is required.")
    cadence = req.cadence if req.cadence in ("daily", "weekly", "paused") else "daily"
    name = req.name.strip()
    topic = services.db.create_monitor_topic(
        user_id=user.id,
        name=name,
        keywords=keywords,
        sources=sources,
        cadence=cadence,
        limit=MAX_TOPICS,
    )
    if not topic:
        full = len(services.db.list_monitor_topics(user.id)) >= MAX_TOPICS
        raise HTTPException(status_code=409, detail=f"You can have {MAX_TOPICS} topics. Delete one first." if full
                            else "You already have a topic with this name.")
    return {
        "id": topic.id,
        "name": topic.name,
        "keywords": topic.keywords,
        "sources": topic.sources,
        "is_active": topic.is_active,
        "cadence": topic.cadence,
        "last_scanned_at": topic.last_scanned_at,
        "created_at": topic.created_at,
    }


class TopicUpdateRequest(Body):
    cadence: str | None = Field(None, pattern="^(daily|weekly|paused)$")
    is_active: bool | None = None


@router.patch("/api/monitor/topics/{topic_id}")
def update_monitor_topic(
    topic_id: str, req: TopicUpdateRequest,
    user: User = Depends(authlib.get_current_user),
):
    """Update a topic's scan cadence (daily/weekly/paused) and/or active state."""
    ok = services.db.update_monitor_topic(topic_id, user.id, cadence=req.cadence, is_active=req.is_active)
    if not ok:
        raise HTTPException(status_code=404, detail="Topic not found.")
    return {"status": "updated", "id": topic_id}


@router.delete("/api/monitor/topics/{topic_id}")
def delete_monitor_topic(
    topic_id: str,
    user: User = Depends(authlib.get_current_user),
):
    """Delete a saved monitor topic. Returns 404 if not found or not owned."""
    deleted = services.db.delete_monitor_topic(topic_id, user.id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Topic not found.")
    return {"status": "deleted", "id": topic_id}


# ── Followed authors + citation/author alerts ─────────────────────────────────

class FollowAuthorRequest(Body):
    name: str = Field(..., min_length=1, max_length=120)


@router.get("/api/monitor/authors")
def list_followed_authors(user: User = Depends(authlib.get_current_user)):
    return {"authors": services.db.list_followed_authors(user.id)}


@router.post("/api/monitor/authors")
def follow_author(req: FollowAuthorRequest, user: User = Depends(authlib.get_current_user)):
    # Each author is two paced calls to a source every user shares.
    if len(services.db.list_followed_authors(user.id)) >= MAX_AUTHORS:
        raise HTTPException(status_code=409, detail=f"You can follow {MAX_AUTHORS} authors. Remove one first.")
    created = services.db.add_followed_author(user.id, req.name)
    return {"name": req.name.strip(), "created": created}


@router.delete("/api/monitor/authors/{name:path}")
def unfollow_author(name: str, user: User = Depends(authlib.get_current_user)):
    deleted = services.db.remove_followed_author(user.id, name)
    if not deleted:
        raise HTTPException(status_code=404, detail="Author not followed.")
    return {"status": "removed", "name": name}


def _citations_bg(job_id: str, user_id: str):
    try:
        groups = services.monitor.scan_citations(user_id)
        background.finish_job(job_id, {"groups": groups})
    except Exception as e:  # noqa: BLE001
        background.fail_job_from(job_id, e)


@router.post("/api/monitor/citations")
@services.limiter.limit(settings.rl_monitor)
def scan_citations(request: Request, background_tasks: BackgroundTasks,
                   user: User = Depends(authlib.get_current_user)):
    """Find recent papers citing the user's library — background job."""
    job_id, created, _ = background.start_job(user.id, "citations")
    if not created:
        return {"job_id": job_id, "status": "running"}
    background_tasks.add_task(background.in_job_thread, _citations_bg, job_id, user.id)
    return {"job_id": job_id, "status": "running"}


def _author_scan_bg(job_id: str, user_id: str):
    try:
        groups = services.monitor.scan_authors(user_id)
        background.finish_job(job_id, {"groups": groups})
    except Exception as e:  # noqa: BLE001
        background.fail_job_from(job_id, e)


@router.post("/api/monitor/author-scan")
@services.limiter.limit(settings.rl_monitor)
def scan_authors(request: Request, background_tasks: BackgroundTasks,
                 user: User = Depends(authlib.get_current_user)):
    """Find new papers by followed authors — background job."""
    job_id, created, _ = background.start_job(user.id, "author_scan")
    if not created:
        return {"job_id": job_id, "status": "running"}
    background_tasks.add_task(background.in_job_thread, _author_scan_bg, job_id, user.id)
    return {"job_id": job_id, "status": "running"}


@router.post("/api/monitor/test-digest")
@services.limiter.limit(settings.rl_test_digest)
def test_digest(request: Request, user: User = Depends(authlib.get_current_user)):
    """
    Immediately trigger the scheduled digest for the current user.
    Sends to the account email when digests are on (digest_email set).
    Returns 400 if digests are off or no active topics exist.
    Used to verify Gmail SMTP is working without waiting for 9am UTC.
    """
    if not user.digest_email:
        raise HTTPException(
            status_code=400,
            detail="No digest email set. Go to Settings and add your email first."
        )
    topics_rows = services.db.list_monitor_topics(user.id)
    active = [t for t in topics_rows if t.is_active]
    if not active:
        raise HTTPException(
            status_code=400,
            detail="No active monitor topics. Add a topic on the Monitor page first."
        )
    monitor_topics = [
        MonitorTopic(name=t.name, keywords=t.keywords, sources=t.sources)
        for t in active
    ]
    try:
        results, email_sent, email_error, sources_failed = services.monitor.run_full_scan(
            topics=monitor_topics,
            recipient=user.digest_recipient,
            user_id=user.id,
            api_key=authlib.resolve_user_api_key(user),
            model=access.resolve_model_and_meter(user),
        )
        for t in active:
            services.db.update_topic_scanned_at(t.id)
        return {
            "status": "ok",
            "email_sent": email_sent,
            "email_error": email_error,
            "topics_scanned": len(active),
            "papers_found": sum(r.papers_found for r in results),
            "papers_relevant": sum(r.papers_relevant for r in results),
            "sources_failed": sources_failed,
        }
    except Exception as e:
        log.warning(f"[test-digest] {e}")
        raise HTTPException(status_code=500, detail="Digest failed. Check server logs.") from e


@router.get("/api/monitor/email")
def monitor_email(user: User = Depends(authlib.get_current_user)):
    """Whether digests can be sent from here, so the page doesn't promise one that won't come."""
    return {"problem": email_problem()}
