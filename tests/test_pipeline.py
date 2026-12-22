"""Upload to analysis to claims to contradictions, end to end, plus the caching
guarantees the README promises."""

import time

import anthropic
import httpx
import pytest
from fakes import make_pdf

from routes import contradictions
from server import caches, services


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


def _claim_pair(two_papers):
    """Claim "zzz" (paper B) prompted as claim A, claim "aaa" (paper A) as claim B:
    the pair's order is the reverse of the stored claim_lo/claim_hi order."""
    from agents.contradiction_agent import Claim, ClaimPair
    from db import StoredClaim
    a, b = two_papers
    services.db.insert_claims([
        StoredClaim(id="aaa", paper_id=a["id"], text="Sparse attention helps.", section="results"),
        StoredClaim(id="zzz", paper_id=b["id"], text="Sparse attention hurts.", section="results"),
    ])
    hi = Claim(id="zzz", paper_id=b["id"], paper_title=b["title"], text="Sparse attention hurts.",
               section="results", confidence="high")
    lo = Claim(id="aaa", paper_id=a["id"], paper_title=a["title"], text="Sparse attention helps.",
               section="results", confidence="high")
    return ClaimPair(claim_a=hi, claim_b=lo, similarity=0.9), ClaimPair(claim_a=lo, claim_b=hi, similarity=0.9)


def test_stronger_evidence_stays_on_the_right_claim_when_the_pair_is_reversed(alice, two_papers, llm):
    a, b = two_papers
    reversed_pair, sorted_pair = _claim_pair(two_papers)
    agent = services.contradiction_agent
    agent._judgment_cache.clear()
    llm.stronger_evidence = "paper_a"   # the judge prefers claim "zzz" (paper B)

    fresh = agent.judge_pair(reversed_pair)
    assert fresh.claim_a.id == "zzz" and fresh.stronger_evidence == "paper_a"

    stored = services.db.get_relationship("aaa", "zzz")
    assert (stored.claim_lo, stored.paper_a, stored.paper_b) == ("aaa", a["id"], b["id"])
    assert stored.stronger_evidence == "paper_b"

    listed = alice.get("/api/contradictions").json()
    rels = listed["results"] if isinstance(listed, dict) else listed
    row = next(r for r in rels if r["claim_b"]["text"] == "Sparse attention hurts.")
    assert row["claim_b"]["paper_id"] == b["id"] and row["stronger_evidence"] == "paper_b"

    # Read back from the DB in either orientation: still claim "zzz", no new LLM call.
    judged = llm.calls.get("judge", 0)
    agent._judgment_cache.clear()
    assert agent.judge_pair(reversed_pair).stronger_evidence == "paper_a"
    agent._judgment_cache.clear()
    assert agent.judge_pair(sorted_pair).stronger_evidence == "paper_b"
    assert llm.calls.get("judge", 0) == judged


def test_orientation_migration_fixes_old_backwards_rows(alice, two_papers):
    from conftest import scalar

    from db.migrations.fix_relationship_orientation import migrate
    a, b = two_papers
    _claim_pair(two_papers)  # claims "aaa" (paper A) and "zzz" (paper B)
    # A row written before the fix: claims sorted, papers and verdict in judged order.
    with services.db._cursor() as cur:
        cur.execute("""INSERT INTO relationships (id, claim_lo, claim_hi, paper_a, paper_b, relationship,
                       stronger_evidence, created_at)
                       VALUES ('old', 'aaa', 'zzz', %s, %s, 'contradiction', 'paper_a', 'now')""",
                    (b["id"], a["id"]))

    with services.db._cursor() as cur:
        dry = migrate(cur)
    assert dry["misaligned"] == 1 and dry["updated"] == 0
    assert scalar("SELECT paper_a FROM relationships WHERE id = 'old'") == b["id"]

    with services.db._cursor() as cur:
        done = migrate(cur, apply=True)
    try:
        assert done["updated"] == 1
        rel = services.db.get_relationship("aaa", "zzz")
        assert (rel.paper_a, rel.paper_b, rel.stronger_evidence) == (a["id"], b["id"], "paper_b")
        assert scalar(f"SELECT paper_a FROM {done['backup']} WHERE id = 'old'") == b["id"]
        with services.db._cursor() as cur:
            assert migrate(cur)["misaligned"] == 0   # a second run finds nothing
    finally:
        with services.db._cursor() as cur:
            cur.execute(f"DROP TABLE IF EXISTS {done['backup']}")


def test_a_running_job_is_reused_only_for_the_same_request(alice, two_papers, monkeypatch):
    monkeypatch.setattr(contradictions, "contradiction_bg", lambda *a, **k: None)  # the job stays "running"
    first = alice.post("/api/contradictions", json={"max_pairs": 10})
    assert first.status_code == 200 and first.json()["status"] == "running"
    again = alice.post("/api/contradictions", json={"max_pairs": 10})
    assert again.json()["job_id"] == first.json()["job_id"]
    different = alice.post("/api/contradictions", json={"max_pairs": 20})
    assert different.status_code == 409


def test_a_failed_analysis_is_reported_instead_of_polling_forever(alice, monkeypatch):

    def boom(*a, **k):
        raise RuntimeError("model overloaded")
    monkeypatch.setattr(services.agent, "analyze_paper", boom)
    caches.insight_cache["stale"] = "insights from before this paper"
    paper = _upload(alice, "A paper whose analysis fails", "Some body text about graphs.")
    status = alice.get(f"/api/papers/{paper['id']}/status").json()
    assert status["complete"] is False and status["failed"] is True
    assert "overloaded" not in status["error"]          # no raw exception text
    assert "stale" not in caches.insight_cache             # the insight feed is rebuilt


def test_a_successful_analysis_is_not_failed(alice):
    paper = _upload(alice, "A paper that analyses fine", "Graph neural networks on molecules.")
    status = _wait_analyzed(alice, paper["id"])
    assert status["failed"] is False and status["error"] is None


def test_a_scoped_scan_leaves_the_library_clusters_alone(alice, two_papers, monkeypatch):
    third = _upload(alice, "A third paper on graphs", "Graph neural networks on molecules.")
    _wait_analyzed(alice, third["id"])
    calls = []
    monkeypatch.setattr(services.contradiction_agent, "detect_clusters", lambda **k: calls.append(k["paper_ids"]))
    a, b = two_papers
    _wait_job(alice, alice.post("/api/contradictions", json={"paper_ids": [a["id"], b["id"]]}).json()["job_id"])
    assert calls == []                                     # clusters not replaced from 2 of 3 papers
    _wait_job(alice, alice.post("/api/contradictions", json={}).json()["job_id"])
    assert len(calls) == 1 and len(calls[0]) == 3          # a whole-library scan refreshes them


def test_a_failed_job_does_not_return_the_raw_exception(alice, two_papers, monkeypatch):

    def leak(*a, **k):
        raise RuntimeError("SELECT secret FROM users WHERE password_hash = 'x'")
    monkeypatch.setattr(services.contradiction_agent, "run_contradiction_scan", leak)
    job = _wait_job(alice, alice.post("/api/contradictions", json={}).json()["job_id"])
    assert job["status"] == "error"
    assert "SELECT" not in str(job) and "secret" not in str(job)
    assert "try again" in job["error"].lower()


@pytest.mark.parametrize("step", ["claims", "judge"])
def test_a_provider_outage_is_not_reported_as_no_conflicts(alice, two_papers, llm, monkeypatch, step):
    working, calls = llm.answer, []

    def down(system, prompt):
        kind, text = working(system, prompt)
        if kind == step:
            calls.append(kind)
            raise anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.example"))
        return kind, text
    monkeypatch.setattr(llm, "answer", down)
    # Claims may already be stored by the upload; start from papers nobody has read yet.
    with services.db._cursor() as cur:
        cur.execute("DELETE FROM claims")
    job = alice.post("/api/contradictions", json={}).json()["job_id"]
    failed = _wait_job(alice, job)
    assert calls and failed["status"] == "error" and "didn't answer" in failed["error"]

    monkeypatch.setattr(llm, "answer", working)
    again = _wait_job(alice, alice.post("/api/contradictions", json={}).json()["job_id"])
    assert again["status"] == "done" and again["result"][0]["relationship"] == "contradiction"
