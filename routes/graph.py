"""The knowledge graph and its clusters."""

from typing import NamedTuple

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from pydantic import Field

import auth as authlib
from config import settings
from db.clean_text import Body
from db.database import User
from server import access, background, caches, services

router = APIRouter()


# ── Knowledge Graph ──────────────────────────────────────────

class GraphRequest(Body):
    paper_ids: list[str] | None = Field(None, max_length=access.MAX_SCOPE_IDS)
    similarity_threshold: float = Field(0.40, ge=0.0, le=1.0)
    max_pairs: int = Field(120, ge=1, le=500)
    compute: bool = False


class _PaperRef(NamedTuple):
    id: str
    title: str


def _build_graph_readonly(papers: list[_PaperRef]):
    """
    Assemble the graph from the persisted relationships table — no agent
    calls, no LLM, no writes. This is the same data the conflict map and
    hypothesis grounding read, so all three stay consistent.

    Claims come from db.get_claims_for_paper (pure DB read). Edges come from
    db.list_relationships scoped to the selected papers. Every paper that has
    a relationship is represented; papers with no detected relationships
    simply have no nodes (same as before — isolated claims are hidden).
    """
    scope_ids = [p.id for p in papers]
    titles = {p.id: p.title for p in papers}

    # Claim lookup: id -> (claim object, paper title). One batched DB read.
    claim_by_id = {}
    for pid, claims in services.db.get_claims_for_papers(scope_ids).items():
        for c in claims:
            claim_by_id[c.id] = (c, titles.get(pid, "Unknown paper"))

    # strict: both endpoints must be in scope (checked again below per claim).
    rels = services.db.list_relationships(paper_ids=scope_ids, strict=True)

    edges = []
    connected_claim_ids = set()
    for r in rels:
        if r.relationship in ("error", "unrelated"):
            continue
        # Both endpoints must resolve to claims inside our scope.
        if r.claim_lo not in claim_by_id or r.claim_hi not in claim_by_id:
            continue
        edges.append({
            "source": r.claim_lo,
            "target": r.claim_hi,
            "relationship": r.relationship,
            "category": r.category,
            "similarity": round(r.similarity or 0.0, 3),
            "explanation": r.explanation,
        })
        connected_claim_ids.add(r.claim_lo)
        connected_claim_ids.add(r.claim_hi)

    degree: dict[str, int] = {}
    for e in edges:
        degree[e["source"]] = degree.get(e["source"], 0) + 1
        degree[e["target"]] = degree.get(e["target"], 0) + 1

    nodes = []
    for cid in connected_claim_ids:
        c, title = claim_by_id[cid]
        nodes.append({
            "id": c.id,
            "claim": c.text,
            "paper_id": c.paper_id,
            "paper_title": title,
            "section": c.section,
            "confidence": c.confidence,
            "degree": degree.get(c.id, 0),
        })

    return {
        "nodes": nodes,
        "edges": edges,
        "papers": [{"id": p.id, "title": p.title} for p in papers],
    }


def _build_graph_compute(req, papers, api_key: str | None = None, model: str | None = None):
    """
    Live pipeline: judge pairs and write them through to the relationships
    table. This is the original behaviour, preserved behind compute=true.

    Coverage guarantee: after selecting the top-N pairs by similarity, we
    check which papers have zero representation and inject their single best
    pair regardless of score, so every paper with claims appears.

    Cost note: judge_pair() reads from the DB cache first. Pairs already
    judged by a previous scan are cache hits; only genuinely new pairs fire
    the LLM judge (and get persisted, moving the relationships watermark).
    """
    # Claims: cached rows in one query; LLM extraction (concurrent) only for
    # papers that have none yet.
    all_claims = services.contradiction_agent.claims_for_papers([p.id for p in papers], api_key, model)

    if len(all_claims) < 2:
        return {"nodes": [], "edges": [], "papers": [{"id": p.id, "title": p.title} for p in papers]}

    # Find cross-paper pairs sorted by similarity descending
    all_pairs = services.contradiction_agent.find_claim_pairs(all_claims, req.similarity_threshold)

    # Select top-N pairs, then apply per-paper fairness guarantee:
    # any paper not yet represented gets its single best pair added back in.
    selected = list(all_pairs[: req.max_pairs])
    represented_papers = set()
    for pair in selected:
        represented_papers.add(pair.claim_a.paper_id)
        represented_papers.add(pair.claim_b.paper_id)

    # All pairs sorted by similarity (best first) for fairness injection
    all_pairs_by_paper: dict[str, list] = {}
    for pair in all_pairs:
        for pid in [pair.claim_a.paper_id, pair.claim_b.paper_id]:
            all_pairs_by_paper.setdefault(pid, []).append(pair)

    # Inject the best pair for any unrepresented paper — only if a cross-paper
    # pair exists for it at all (some papers may have no similar claims to others)
    for paper in papers:
        if paper.id not in represented_papers:
            candidates = all_pairs_by_paper.get(paper.id, [])
            if candidates:
                best = candidates[0]
                if best not in selected:
                    selected.append(best)
                    represented_papers.add(best.claim_a.paper_id)
                    represented_papers.add(best.claim_b.paper_id)

    # Judge each selected pair (DB cache hit for most; LLM only for new pairs)
    edges = []
    connected_claim_ids = set()
    for pair in selected:
        result = services.contradiction_agent.judge_pair(pair, api_key=api_key, model=model)
        if result.relationship == "error":
            continue
        edges.append({
            "source": pair.claim_a.id,
            "target": pair.claim_b.id,
            "relationship": result.relationship,
            "category": result.category,
            "similarity": round(pair.similarity, 3),
            "explanation": result.explanation,
        })
        connected_claim_ids.add(pair.claim_a.id)
        connected_claim_ids.add(pair.claim_b.id)

    # The compute path may have written new relationships via judge_pair.
    # Invalidate the insight cache so the dashboard and research wire reflect
    # them immediately — same contract as the contradiction scan endpoint.
    # Without this, expanding the graph can surface contradictions that the
    # dashboard's "top contradiction" card never sees (stale cache).
    caches.invalidate_library_caches()

    # Degree count for node sizing
    degree: dict[str, int] = {}
    for e in edges:
        degree[e["source"]] = degree.get(e["source"], 0) + 1
        degree[e["target"]] = degree.get(e["target"], 0) + 1

    nodes = [
        {
            "id": c.id,
            "claim": c.text,
            "paper_id": c.paper_id,
            "paper_title": c.paper_title,
            "section": c.section,
            "confidence": c.confidence,
            "degree": degree.get(c.id, 0),
        }
        for c in all_claims
        if c.id in connected_claim_ids
    ]

    return {
        "nodes": nodes,
        "edges": edges,
        "papers": [{"id": p.id, "title": p.title} for p in papers],
    }


@router.post("/api/graph")
@services.limiter.limit(settings.rl_graph)
def build_graph(request: Request, req: GraphRequest, user: User = Depends(authlib.get_current_user)):
    """
    Assemble a claim-level knowledge graph.

    Nodes  = claims extracted from papers (the atomic unit).
    Edges  = relationships between claims (contradiction/support/nuance).

    Read-only by default (compute=false): edges come straight from the
    persisted relationships table — zero LLM calls, no writes, and the
    relationships watermark never moves, so viewing the graph will not
    invalidate the hypothesis cache. This keeps the graph, the conflict
    map, and the hypothesis grounding consistent with one another.

    Pass compute=true to run the live two-stage pipeline (judges new pairs,
    writes them through, applies the per-paper fairness guarantee). Use that
    only when deliberately expanding coverage.
    """
    scope = access.scope_ids(user, req.paper_ids)
    if len(scope) < 2:
        return {"nodes": [], "edges": [], "papers": []}
    # Only ids + titles are needed here — don't load every paper's full text.
    titles = services.db.get_paper_titles(scope)
    papers = [_PaperRef(pid, titles[pid]) for pid in scope if pid in titles]

    if len(papers) < 2:
        return {"nodes": [], "edges": [], "papers": []}

    if req.compute and not authlib.is_demo_user(user):  # the demo never spends tokens
        return _build_graph_compute(req, papers, authlib.resolve_user_api_key(user),
                                    access.resolve_model_and_meter(user))
    return _build_graph_readonly(papers)


# ── Clusters ──────────────────────────────────────────────────────────────────

class ClusterRequest(Body):
    paper_ids: list[str] | None = Field(None, max_length=access.MAX_SCOPE_IDS)


def _cluster_bg(job_id: str, scope: list[str], api_key: str | None, model: str, user_id: str):
    try:
        clusters = services.contradiction_agent.detect_clusters(
            paper_ids=scope,
            user_id=user_id,
            api_key=api_key,
            model=model,
        )
        background.finish_job(job_id, [
            {
                "id": c.id,
                "name": c.name,
                "research_question": c.research_question,
                "description": c.description,
                "claim_ids": c.claim_ids,
                "relationship_ids": c.relationship_ids,
                "contradiction_count": c.contradiction_count,
                "support_count": c.support_count,
                "nuance_count": c.nuance_count,
                "paper_count": c.paper_count,
                "created_at": c.created_at,
            }
            for c in clusters
        ])
    except Exception as e:
        background.fail_job_from(job_id, e)


@router.get("/api/graph/clusters")
def list_clusters(user: User = Depends(authlib.get_current_user)):
    """Return detected debate clusters for this user — pure DB read."""
    clusters = services.db.list_clusters(user.id)
    return [
        {
            "id": c.id,
            "name": c.name,
            "research_question": c.research_question,
            "description": c.description,
            "claim_ids": c.claim_ids,
            "relationship_ids": c.relationship_ids,
            "contradiction_count": c.contradiction_count,
            "support_count": c.support_count,
            "nuance_count": c.nuance_count,
            "paper_count": c.paper_count,
            "created_at": c.created_at,
        }
        for c in clusters
    ]


@router.post("/api/graph/clusters")
@services.limiter.limit(settings.rl_contradictions)
def detect_clusters(request: Request, req: ClusterRequest,
                    background_tasks: BackgroundTasks,
                    user: User = Depends(authlib.get_current_user)):
    """Detect and name debate clusters from existing relationships. Background job."""
    scope = access.scope_ids(user, req.paper_ids)
    if not scope:
        return {"job_id": None, "status": "done", "result": []}
    fingerprint = background.job_fingerprint(req.model_dump(), sorted(scope))
    job_id, created, prepared = background.start_job(user.id, "clusters", fingerprint,
                                                         lambda: access.key_and_model(user))
    if not created:
        return {"job_id": job_id, "status": "running"}
    api_key, model = prepared
    background_tasks.add_task(background.in_job_thread, _cluster_bg, job_id, scope, api_key, model, user.id)
    return {"job_id": job_id, "status": "running"}
