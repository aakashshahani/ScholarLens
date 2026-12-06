"""Upload to analysis to claims to contradictions, end to end, plus the caching
guarantees the README promises."""

import time

import pytest

from fakes import make_pdf


def _upload(c, title, body, claim=None):
    pdf = make_pdf(None, title, body, claim)
    r = c.post("/api/papers/upload", files={"file": (f"{title[:20]}.pdf", pdf, "application/pdf")})
    assert r.status_code == 200, r.text
    return r.json()


def _wait_analyzed(c, paper_id, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = c.get(f"/api/papers/{paper_id}/status").json()
        if status.get("complete") or status.get("status") in {"complete", "done"}:
            return status
        time.sleep(0.2)
    raise AssertionError(f"analysis never finished: {status}")


def _wait_job(c, job_id, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = c.get(f"/api/jobs/{job_id}").json()
        if job.get("status") in {"done", "complete", "completed", "error", "failed"}:
            return job
        time.sleep(0.2)
    raise AssertionError(f"job never finished: {job}")


@pytest.fixture
def two_papers(alice):
    a = _upload(alice, "Sparse attention for long documents",
                "We evaluate sparse attention on long document question answering.",
                "Sparse attention improves accuracy on long documents by 4 points.")
    b = _upload(alice, "Dense attention still wins",
                "We revisit attention for long document question answering.",
                "Sparse attention reduces accuracy on long documents by 3 points.")
    _wait_analyzed(alice, a["id"])
    _wait_analyzed(alice, b["id"])
    return a, b


def test_upload_ingests_and_analyses_a_real_pdf(alice):
    paper = _upload(alice, "A paper about graphs", "Graph neural networks on molecules.")
    assert paper["status"] == "analyzing"
    assert paper["title"] == "A paper about graphs"
    _wait_analyzed(alice, paper["id"])
    detail = alice.get(f"/api/papers/{paper['id']}").json()
    assert len(detail["analyses"]) == 6
    assert detail["chunk_count"] >= 1


def test_uploading_the_same_paper_twice_is_a_duplicate(alice):
    first = _upload(alice, "Exactly the same title", "Body text.")
    again = _upload(alice, "Exactly the same title", "Body text.")
    assert again["status"] == "duplicate" and again["id"] == first["id"]
    assert len(alice.get("/api/papers").json()) == 1


def test_contradiction_scan_finds_and_persists_the_conflict(alice, two_papers):
    job = alice.post("/api/contradictions", json={}).json()
    result = _wait_job(alice, job["job_id"])
    assert result["status"] not in {"error", "failed"}, result
    listed = alice.get("/api/contradictions").json()
    rels = listed["results"] if isinstance(listed, dict) else listed
    assert any(r["relationship"] == "contradiction" for r in rels)


def test_rescanning_judges_no_pair_twice(alice, two_papers, llm):
    _wait_job(alice, alice.post("/api/contradictions", json={}).json()["job_id"])
    judged = llm.calls.get("judge", 0)
    extracted = llm.calls.get("claims", 0)
    assert judged > 0
    _wait_job(alice, alice.post("/api/contradictions", json={}).json()["job_id"])
    assert llm.calls.get("judge", 0) == judged       # every pair came from the cache
    assert llm.calls.get("claims", 0) == extracted   # and so did every claim


def test_reading_results_costs_no_llm_calls(alice, two_papers, llm):
    _wait_job(alice, alice.post("/api/contradictions", json={}).json()["job_id"])
    before = llm.total_calls()
    alice.get("/api/contradictions")
    alice.get("/api/contradictions/count")
    alice.post("/api/graph", json={})
    alice.post("/api/insights", json={})
    alice.get("/api/hypotheses")
    assert llm.total_calls() == before


def test_search_finds_the_right_paper(alice, two_papers):
    r = alice.post("/api/search", json={"query": "sparse attention long documents"})
    assert r.status_code == 200, r.text
    body = r.json()
    hits = body["results"] if isinstance(body, dict) else body
    assert hits and all(h.get("relevance_tier") or h.get("tier") for h in hits)


def test_deleting_a_paper_removes_its_claims_and_relationships(alice, two_papers):
    from conftest import scalar
    a, _ = two_papers
    _wait_job(alice, alice.post("/api/contradictions", json={}).json()["job_id"])
    assert alice.delete(f"/api/papers/{a['id']}").status_code == 200
    assert scalar("SELECT count(*) FROM claims WHERE paper_id = %s", (a["id"],)) == 0
    assert scalar("SELECT count(*) FROM relationships WHERE paper_a = %s OR paper_b = %s", (a["id"], a["id"])) == 0
    assert scalar("SELECT count(*) FROM embeddings WHERE paper_id = %s", (a["id"],)) == 0
