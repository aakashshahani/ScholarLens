"""Contradiction scans, their results, feedback and export."""

import logging

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import Field

import auth as authlib
from config import settings
from db.clean_text import Body
from db.database import User
from server import access, background, caches, services
from utils.evidence_strength import evidence_gap, score_claim

log = logging.getLogger(__name__)
router = APIRouter()


class ContradictionRequest(Body):
    paper_ids: list[str] | None = Field(None, max_length=access.MAX_SCOPE_IDS)
    similarity_threshold: float = Field(0.5, ge=0.0, le=1.0)
    max_pairs: int = Field(50, ge=1, le=120)


@router.get("/api/contradictions/count")
def contradiction_count(user: User = Depends(authlib.get_current_user)):
    """Lightweight endpoint — returns cached relationship counts with no LLM calls."""
    owned = access.owned_ids(user)
    rels = services.db.list_relationships(paper_ids=owned, strict=True) if owned else []
    counts = {"contradiction": 0, "support": 0, "nuance": 0, "unrelated": 0}
    for r in rels:
        if r.relationship in counts:
            counts[r.relationship] += 1
    last = max((r.created_at for r in rels), default=None) if rels else None
    return {"counts": counts, "total": len(rels), "last_scanned": last}


@router.get("/api/contradictions")
def list_contradictions(user: User = Depends(authlib.get_current_user)):
    """
    Return the full persisted relationship set — every relationship ever
    judged, reconstructed into the same shape the scan POST returns.

    This is the source of truth for the conflict map: it shows accumulated
    knowledge across all scans, keeping it consistent with the dashboard's
    /api/contradictions/count (which reads the same table). Pure DB read,
    zero LLM calls. "unrelated" and "error" rows are excluded from the main
    view but still counted by the count endpoint.
    """
    owned = access.owned_ids(user)
    if not owned:
        return []
    rels = services.db.list_relationships(paper_ids=owned, strict=True)

    # Build claim-id → claim map in two queries (one for titles, one for all claims)
    title_map = services.db.paper_title_map(user.id)
    claims_by_paper = services.db.get_claims_for_papers(list(title_map.keys()))
    claim_by_id = {}
    claim_paper_title = {}
    for pid, ptitle in title_map.items():
        for c in claims_by_paper.get(pid, []):
            claim_by_id[c.id] = c
            claim_paper_title[c.id] = ptitle

    out = []
    for r in rels:
        if r.relationship in ("error", "unrelated"):
            continue
        a = claim_by_id.get(r.claim_lo)
        b = claim_by_id.get(r.claim_hi)
        if not a or not b:
            continue  # claim was deleted; skip orphaned relationship
        es_a = score_claim(a.text, evidence=getattr(a, "evidence", None),
                           conditions=getattr(a, "conditions", None))
        es_b = score_claim(b.text, evidence=getattr(b, "evidence", None),
                           conditions=getattr(b, "conditions", None))
        out.append({
            "id": r.id,
            "relationship": r.relationship,
            "category": r.category,
            "explanation": r.explanation,
            "resolution": r.resolution,
            "stronger_evidence": r.stronger_evidence,
            # Computed second opinion on which side is better supported, derived
            # from the claims' own stated cues — independent of the LLM verdict.
            "evidence_gap": evidence_gap(es_a, es_b),
            "similarity": round(r.similarity or 0.0, 3),
            "user_feedback": r.user_feedback,
            "user_label": r.user_label,
            "user_note": r.user_note,
            "claim_a": {
                "paper_id": a.paper_id,
                "paper_title": claim_paper_title.get(a.id, "Unknown paper"),
                "text": a.text,
                "confidence": a.confidence,
                "evidence_strength": es_a.as_dict(),
            },
            "claim_b": {
                "paper_id": b.paper_id,
                "paper_title": claim_paper_title.get(b.id, "Unknown paper"),
                "text": b.text,
                "confidence": b.confidence,
                "evidence_strength": es_b.as_dict(),
            },
            "created_at": r.created_at,
        })

    # Sort: contradictions first, then nuance, then support; newest within each.
    order = {"contradiction": 0, "nuance": 1, "support": 2}
    out.sort(key=lambda x: x["created_at"] or "", reverse=True)
    out.sort(key=lambda x: order.get(x["relationship"], 9))  # stable: keeps newest-first
    return out


def contradiction_bg(job_id: str, scope: list[str], similarity_threshold: float,
                      max_pairs: int, api_key: str | None, model: str, user_id: str | None = None):
    try:
        results = services.contradiction_agent.run_contradiction_scan(
            paper_ids=scope,
            similarity_threshold=similarity_threshold,
            max_pairs=max_pairs,
            api_key=api_key,
            model=model,
        )
        caches.invalidate_library_caches()
        # Saving clusters replaces all of the user's clusters, so only a scan of
        # the whole library may refresh them; a 3-paper scan must not wipe the
        # clusters of a 30-paper library.
        whole_library = bool(user_id) and set(scope) >= set(services.db.list_paper_ids_for_user(user_id))
        if whole_library:
            try:
                services.contradiction_agent.detect_clusters(
                    paper_ids=scope,
                    user_id=user_id,
                    api_key=api_key,
                    model=model,
                )
            except Exception as _ce:
                log.warning(f"[cluster detection] {_ce}")
        background.finish_job(job_id, [
            {
                "id": r.id,
                "relationship": r.relationship,
                "category": r.category,
                "explanation": r.explanation,
                "resolution": r.resolution,
                "stronger_evidence": r.stronger_evidence,
                "evidence_gap": evidence_gap(
                    score_claim(r.claim_a.text), score_claim(r.claim_b.text)
                ),
                "similarity": round(r.similarity or 0.0, 3),
                "claim_a": {
                    "paper_id": r.claim_a.paper_id,
                    "paper_title": r.claim_a.paper_title,
                    "text": r.claim_a.text,
                    "confidence": r.claim_a.confidence,
                    "evidence_strength": score_claim(r.claim_a.text).as_dict(),
                },
                "claim_b": {
                    "paper_id": r.claim_b.paper_id,
                    "paper_title": r.claim_b.paper_title,
                    "text": r.claim_b.text,
                    "confidence": r.claim_b.confidence,
                    "evidence_strength": score_claim(r.claim_b.text).as_dict(),
                },
                "created_at": r.created_at,
            }
            for r in results
        ])
    except Exception as e:
        background.fail_job_from(job_id, e)


@router.post("/api/contradictions")
@services.limiter.limit(settings.rl_contradictions)
def run_contradictions(request: Request, req: ContradictionRequest,
                       background_tasks: BackgroundTasks,
                       user: User = Depends(authlib.get_current_user)):
    scope = access.scope_ids(user, req.paper_ids)
    if not scope:
        return {"job_id": None, "status": "done", "result": []}
    fingerprint = background.job_fingerprint(req.model_dump(), sorted(scope))
    job_id, created, prepared = background.start_job(user.id, "contradictions", fingerprint,
                                                         lambda: access.key_and_model(user))
    if not created:
        return {"job_id": job_id, "status": "running"}
    api_key, model = prepared
    background_tasks.add_task(
        background.in_job_thread, contradiction_bg, job_id, scope,
        req.similarity_threshold, req.max_pairs, api_key, model, user.id,
    )
    return {"job_id": job_id, "status": "running"}


# ── Contradiction feedback ────────────────────────────────────────────────────

class FeedbackRequest(Body):
    verdict: str = Field(..., pattern="^(agree|disagree|flag)$")


@router.post("/api/contradictions/{rel_id}/feedback")
@services.limiter.limit(settings.rl_feedback)
def contradiction_feedback(
    request: Request, rel_id: str, req: FeedbackRequest,
    user: User = Depends(authlib.get_current_user),
):
    updated = services.db.set_relationship_feedback(rel_id, user.id, req.verdict)
    if not updated:
        raise HTTPException(status_code=404, detail="Relationship not found.")
    return {"id": rel_id, "verdict": req.verdict}


# ── Export reports ────────────────────────────────────────────────────────────

@router.get("/api/contradictions/export")
def export_contradictions(
    fmt: str = Query("markdown", alias="format", pattern="^(markdown|json)$"),
    user: User = Depends(authlib.get_current_user),
):
    """Export the full contradiction report as Markdown or JSON."""
    owned = access.owned_ids(user)
    if not owned:
        raise HTTPException(status_code=404, detail="No papers in library.")
    rels = services.db.list_relationships(paper_ids=owned, strict=True)
    title_map = services.db.paper_title_map(user.id)
    claims_by_paper = services.db.get_claims_for_papers(list(title_map.keys()))
    claim_by_id = {}
    claim_paper_title = {}
    for pid, ptitle in title_map.items():
        for c in claims_by_paper.get(pid, []):
            claim_by_id[c.id] = c
            claim_paper_title[c.id] = ptitle

    entries = []
    for r in rels:
        if r.relationship in ("error", "unrelated"):
            continue
        a = claim_by_id.get(r.claim_lo)
        b = claim_by_id.get(r.claim_hi)
        if not a or not b:
            continue
        entries.append({
            "id": r.id, "relationship": r.relationship, "category": r.category,
            "explanation": r.explanation, "resolution": r.resolution,
            "stronger_evidence": r.stronger_evidence,
            "paper_a": claim_paper_title.get(a.id, ""), "claim_a": a.text,
            "paper_b": claim_paper_title.get(b.id, ""), "claim_b": b.text,
            "your_label": r.user_label, "your_note": r.user_note, "your_feedback": r.user_feedback,
            "created_at": r.created_at,
        })

    if fmt == "json":
        return JSONResponse(content=entries)

    # Markdown
    lines = ["# ScholarLens — Contradiction Report", ""]
    rel_order = {"contradiction": "Contradictions", "nuance": "Nuances", "support": "Supporting Pairs"}
    for rel_type, heading in rel_order.items():
        group = [e for e in entries if e["relationship"] == rel_type]
        if not group:
            continue
        lines += [f"## {heading}", ""]
        for i, e in enumerate(group, 1):
            lines += [
                f"### {i}. {e['paper_a']} ↔ {e['paper_b']}",
                f"**Category:** {e['category'] or 'N/A'}",
                "",
                *([f"**Your label:** {e['your_label']}", ""] if e["your_label"] else []),
                *([f"**Your note:** {e['your_note']}", ""] if e["your_note"] else []),
                f"**Claim A ({e['paper_a']}):** {e['claim_a']}",
                "",
                f"**Claim B ({e['paper_b']}):** {e['claim_b']}",
                "",
                f"**Analysis:** {e['explanation']}",
                "",
                f"**Resolution:** {e['resolution'] or 'N/A'}",
                "",
                f"**Stronger evidence:** {e['stronger_evidence'] or 'N/A'}",
                "",
                "---",
                "",
            ]
    md = "\n".join(lines)
    return PlainTextResponse(
        content=md, media_type="text/markdown",
        headers={"Content-Disposition": 'attachment; filename="contradictions.md"'},
    )
