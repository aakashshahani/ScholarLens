"""The insight feed on the dashboard."""

import logging
import time
import uuid

from fastapi import APIRouter, Depends, Request
from pydantic import Field

import auth as authlib
from config import settings
from db.clean_text import Body
from db.database import User
from server import access, caches, services
from utils.sentences import first_sentence_of

log = logging.getLogger(__name__)
router = APIRouter()


# ── Insight Feed ─────────────────────────────────────────────

class InsightRequest(Body):
    paper_ids: list[str] | None = Field(None, max_length=access.MAX_SCOPE_IDS)
    limit: int = Field(30, ge=1, le=200)


@router.post("/api/insights")
@services.limiter.limit(settings.rl_insights)
def insight_feed(request: Request, req: InsightRequest, user: User = Depends(authlib.get_current_user)):
    """
    Synthesize a stream of typed insights from existing agent outputs.

    Sources:
      - newest papers         → new_paper insights
      - research_gaps analyses → gap insights
      - relationships table   → contradiction / consensus insights (zero LLM calls)

    Cache: assembled list is cached in-process for _INSIGHT_CACHE_TTL seconds
    (default 2 hours). Invalidated immediately on any paper add or delete so
    the feed always reflects the current library state after writes.
    """

    # ── Cache read ────────────────────────────────────────────
    now = time.time()
    _entry = caches.insight_cache.get(user.id)
    if _entry is not None and (now - _entry["ts"]) < caches.INSIGHT_CACHE_TTL:
        return _entry["payload"][: req.limit]

    owned = access.owned_ids(user)

    # ── Assemble insights (all DB reads, zero LLM calls) ─────
    insights = []

    # Newest papers
    papers = services.db.list_papers(limit=10, user_id=user.id)
    for p in papers[:5]:
        insights.append({
            "id": str(uuid.uuid4()),
            "type": "new_paper",
            "headline": p.title,
            "claim": "",
            "detail": (p.abstract or "")[:400],
            "papers": [p.title],
            "created_at": p.created_at,
        })

    def _truncate(s: str, n: int) -> str:
        """Word-boundary truncation — avoids cutting headlines mid-word."""
        if len(s) <= n:
            return s
        cut = s[:n].rsplit(" ", 1)[0]
        return cut + "…"


    # Contradiction / consensus / nuance insights — from the relationships table.
    try:
        cached_rels = services.db.list_relationships(paper_ids=owned) if owned else []
        # Build paper ID → title map in one DB call.
        # Relationships store paper_a/paper_b as paper IDs so we use
        # title_map directly instead of the old claim_id → title loop
        # which opened N DB connections (one per paper).
        title_map = services.db.paper_title_map(user.id)

        def _strip_paper_prefix(sentence: str, title_a: str, title_b: str) -> str:
            """
            The explanation's first sentence usually leads with a paper title
            ("<Paper> reports that ..."). The paper names are already shown in
            the papers chip, so repeating them in the headline is redundant.
            Strip a leading paper-title prefix (plus a reporting verb) so the
            headline leads with the actual finding.
            """
            s = sentence
            for title in (title_a, title_b):
                if title and title != "Unknown paper" and s.startswith(title):
                    s = s[len(title):].lstrip(" :-—")
                    # Drop a leading reporting verb so it reads cleanly.
                    for verb in ("reports that ", "documents that ", "establishes that ",
                                 "finds that ", "shows that ", "demonstrates that ",
                                 "identifies that ", "reports ", "documents ", "finds ",
                                 "shows ", "establishes "):
                        if s.lower().startswith(verb):
                            s = s[len(verb):]
                            break
                    break
            # Capitalise first letter if we stripped into a lowercase start.
            return s[:1].upper() + s[1:] if s else sentence

        for rel in cached_rels:
            if rel.relationship in ("error", "unrelated"):
                continue

            ta = title_map.get(rel.paper_a, "Unknown paper")
            tb = title_map.get(rel.paper_b, "Unknown paper")
            explanation = rel.explanation or ""
            first_sentence = first_sentence_of(explanation)
            first_sentence = _strip_paper_prefix(first_sentence, ta, tb)

            if rel.relationship == "contradiction":
                headline = (_truncate(first_sentence, 120) if first_sentence
                            else f"Conflicting findings between {ta[:40]} and {tb[:40]}")
                insights.append({
                    "id": rel.id, "type": "contradiction", "headline": headline,
                    "claim": "", "detail": explanation,
                    "papers": [ta, tb], "created_at": rel.created_at,
                })
            elif rel.relationship == "support":
                headline = (_truncate(first_sentence, 120) if first_sentence
                            else f"Converging evidence across {ta[:40]} and {tb[:40]}")
                insights.append({
                    "id": rel.id, "type": "consensus", "headline": headline,
                    "claim": "", "detail": explanation,
                    "papers": [ta, tb], "created_at": rel.created_at,
                })
            elif rel.relationship == "nuance":
                if len(explanation) > 80:
                    headline = (_truncate(first_sentence, 120) if first_sentence
                                else f"Boundary condition between {ta[:40]} and {tb[:40]}")
                    insights.append({
                        "id": rel.id, "type": "gap", "headline": headline,
                        "claim": "", "detail": explanation,
                        "papers": [ta, tb], "created_at": rel.created_at,
                    })
    except Exception as e:
        log.warning(f"Insight relationship read skipped: {e}")

    # Gap insights from research_gaps analyses (one batched DB call). These are
    # deliberately NOT deduped against papers already in relationship cards:
    # once a library has been scanned nearly every paper is in some
    # relationship, so that dedup left the dashboard with no gap insight at all.
    gap_paper_ids = [p.id for p in papers[:8]]
    gap_analyses_map = services.db.get_analyses_for_papers(gap_paper_ids)
    gap_paper_map = {p.id: p for p in papers[:8]}
    for pid, analyses in gap_analyses_map.items():
        p = gap_paper_map.get(pid)
        if not p:
            continue
        for a in analyses:
            if a.analysis_type == "research_gaps" and a.content:
                lines = [ln.strip() for ln in a.content.strip().split("\n") if ln.strip()]
                first = lines[0][:180] if lines else ""
                # Fix Windows-1252 mojibake stored by older pipeline runs
                first = (first
                         .replace('\u00e2\u20ac\u00a6', '\u2026')  # ae... -> ...
                         .replace('\u00e2\u20ac\u2122', '\u2019')  # ae(tm) -> '
                         .replace('\u00e2\u20ac\u0153', '\u201c')  # aeoelig -> ldquo
                         .replace('\u00e2\u20ac\u201d', '\u2014')  # ae'' -> mdash
                         )
                insights.append({
                    "id": str(uuid.uuid4()),
                    "type": "gap",
                    "headline": first,
                    "claim": "",
                    "detail": a.content[:600],
                    "papers": [p.title],
                    "created_at": p.created_at,
                })
                break

    # Order the feed by signal priority, newest-first within each type.
    # Contradictions are the highest-value signal and must never be buried by a
    # large volume of lower-signal nuance/gap insights — otherwise a limit-
    # capped consumer (e.g. the dashboard's top-contradiction card) misses them.
    #
    # Two stable sorts: first by recency (newest first), then by type priority.
    # Python's sort is stable, so the recency order is preserved within each
    # priority group.
    _TYPE_PRIORITY = {
        "contradiction": 0,
        "gap": 1,
        "consensus": 2,
        "hypothesis": 3,
        "new_paper": 4,
    }
    insights.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    insights.sort(key=lambda x: _TYPE_PRIORITY.get(x.get("type", ""), 9))

    # ── Cache write ──────────────────────────────────────────────────────────
    caches.insight_cache[user.id] = {"payload": insights, "ts": time.time()}

    return insights[: req.limit]
