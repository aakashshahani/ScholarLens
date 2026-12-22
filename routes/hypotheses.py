"""Hypothesis generation, saved runs, feedback and export."""

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import Field

import auth as authlib
from config import settings
from db.clean_text import Body
from db.database import User
from server import access, background, services

router = APIRouter()


class HypothesisRequest(Body):
    research_question: str | None = Field(None, max_length=settings.max_query_len)
    paper_ids: list[str] | None = Field(None, max_length=access.MAX_SCOPE_IDS)
    num_hypotheses: int = Field(5, ge=1, le=10)
    # Pass refresh=true to bypass the output cache and force regeneration.
    # Useful when you've added papers or run a new contradiction scan and
    # want hypotheses that reflect the updated conflict set immediately
    # (the cache would normally auto-invalidate via the watermark, but
    # explicit refresh is available as an escape hatch).
    refresh: bool = False


# ── Hypotheses ───────────────────────────────────────────────

@router.get("/api/hypotheses")
def get_cached_hypotheses(user: User = Depends(authlib.get_current_user)):
    """
    Return the most recent hypothesis run's hypotheses for this user.
    Falls back to the legacy hypothesis_cache if no runs exist yet.
    Zero LLM calls — pure DB reads.
    """
    return _latest_hypotheses(user)


def _latest_hypotheses(user: User) -> list[dict]:
    """The user's most recent hypotheses: the latest saved run, falling back
    to the legacy hypothesis_cache rows written before runs existed."""
    runs = services.db.list_hypothesis_runs(user.id, limit=1)
    if runs:
        return runs[0].hypotheses
    entries = services.db.list_hypothesis_cache(access.owned_ids(user), user_id=user.id)
    return entries[0]["hypotheses"] if entries else []


@router.get("/api/hypotheses/runs")
def list_hypothesis_runs(user: User = Depends(authlib.get_current_user)):
    """Return all hypothesis generation runs for this user, newest first."""
    runs = services.db.list_hypothesis_runs(user.id, limit=20)
    return [
        {
            "id": r.id,
            "paper_count": len(r.paper_ids),
            "paper_ids": r.paper_ids,
            "research_question": r.research_question,
            "hypothesis_count": len(r.hypotheses),
            "grounding": r.grounding,
            "created_at": r.created_at,
        }
        for r in runs
    ]


@router.get("/api/hypotheses/runs/{run_id}")
def get_hypothesis_run(run_id: str, user: User = Depends(authlib.get_current_user)):
    """Return the full hypotheses for a specific run."""
    run = services.db.get_hypothesis_run(run_id)
    if not run or run.user_id != user.id:
        raise HTTPException(status_code=404, detail="Run not found")
    return run.hypotheses


def _hypothesis_bg(job_id: str, research_question: str | None, scope: list[str],
                    num_hypotheses: int, refresh: bool, api_key: str | None, model: str,
                    user_id: str | None = None):
    try:
        hypotheses = services.hypothesis_agent.generate(
            research_question=research_question,
            paper_ids=scope,
            num_hypotheses=num_hypotheses,
            force_refresh=refresh,
            api_key=api_key,
            model=model,
            user_id=user_id,
        )
        background.finish_job(job_id, [
            {
                "id": h.id,
                "statement": h.statement,
                "rationale": h.rationale,
                "source_conflicts": h.source_conflicts,
                "conflict_details": h.conflict_details,
                "supporting_papers": h.supporting_papers,
                "methodology": h.methodology,
                "challenges": h.challenges,
                "novelty_score": h.novelty_score,
                "novelty_tier": h.novelty_tier,
                "grounding": h.grounding,
                "research_question": h.research_question,
                "created_at": h.created_at,
            }
            for h in hypotheses
        ])
    except Exception as e:
        background.fail_job_from(job_id, e)


@router.post("/api/hypotheses")
@services.limiter.limit(settings.rl_hypotheses)
def generate_hypotheses(request: Request, req: HypothesisRequest,
                        background_tasks: BackgroundTasks,
                        user: User = Depends(authlib.get_current_user)):
    """Generate testable hypotheses — runs as a background task, returns job_id."""
    scope = access.scope_ids(user, req.paper_ids)
    if not scope:
        return {"job_id": None, "status": "done", "result": []}
    fingerprint = background.job_fingerprint(req.model_dump(), sorted(scope))
    job_id, created, prepared = background.start_job(user.id, "hypotheses", fingerprint,
                                                         lambda: access.key_and_model(user))
    if not created:
        return {"job_id": job_id, "status": "running"}
    api_key, model = prepared
    background_tasks.add_task(
        background.in_job_thread, _hypothesis_bg, job_id, req.research_question, scope,
        req.num_hypotheses, req.refresh, api_key, model, user.id,
    )
    return {"job_id": job_id, "status": "running"}


# ── Hypothesis feedback ───────────────────────────────────────────────────────

class HypFeedbackRequest(Body):
    # None clears the vote (toggle off); otherwise up/down.
    verdict: str | None = Field(None, pattern="^(up|down)$")


@router.get("/api/hypotheses/feedback")
def list_hypothesis_feedback(user: User = Depends(authlib.get_current_user)):
    """Return the user's 👍/👎 votes as {hypothesis_id: verdict}. Pure DB read."""
    return services.db.get_hypothesis_feedback(user.id)


@router.post("/api/hypotheses/{hyp_id}/feedback")
@services.limiter.limit(settings.rl_feedback)
def hypothesis_feedback(
    request: Request, hyp_id: str, req: HypFeedbackRequest,
    user: User = Depends(authlib.get_current_user),
):
    """Persist (or clear) a vote on a hypothesis, server-side per user."""
    services.db.set_hypothesis_feedback(user.id, hyp_id, req.verdict)
    return {"id": hyp_id, "verdict": req.verdict}


@router.get("/api/hypotheses/export")
def export_hypotheses(
    fmt: str = Query("markdown", alias="format", pattern="^(markdown|json)$"),
    user: User = Depends(authlib.get_current_user),
):
    """Export the hypothesis report as Markdown or JSON."""
    hypotheses = _latest_hypotheses(user)
    if not hypotheses:
        raise HTTPException(status_code=404, detail="No hypotheses generated yet.")

    if fmt == "json":
        return JSONResponse(content=hypotheses)

    lines = ["# ScholarLens — Hypothesis Report", ""]
    for i, h in enumerate(hypotheses, 1):
        lines += [
            f"## Hypothesis {i}",
            "",
            f"**Statement:** {h.get('statement', '')}",
            "",
            f"**Rationale:** {h.get('rationale', '')}",
            "",
            f"**Novelty:** {h.get('novelty_tier', 'unknown')} (score: {round(h.get('novelty_score') or 0, 3)})",
            "",
            f"**Methodology:** {h.get('methodology', '')}",
            "",
        ]
        challenges = h.get("challenges", [])
        if challenges:
            lines.append("**Challenges:**")
            for c in challenges:
                lines.append(f"- {c}")
            lines.append("")
        papers = h.get("supporting_papers", [])
        if papers:
            lines.append("**Supporting papers:**")
            for p in papers:
                lines.append(f"- {p.get('title', '')} — {p.get('relevant_finding', '')}")
            lines.append("")
        lines += ["---", ""]
    md = "\n".join(lines)
    return PlainTextResponse(
        content=md, media_type="text/markdown",
        headers={"Content-Disposition": 'attachment; filename="hypotheses.md"'},
    )
