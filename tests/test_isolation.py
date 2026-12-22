"""One user must never see, change or even detect another user's library."""

import time

import pytest
from fakes import make_pdf

from server import services


@pytest.fixture
def alices_paper(alice):
    pdf = make_pdf(None, "Alice's private paper", "Confidential results.", "Method A beats method B by 9 points.")
    paper = alice.post("/api/papers/upload", files={"file": ("a.pdf", pdf, "application/pdf")}).json()
    deadline = time.time() + 20
    while time.time() < deadline and not alice.get(f"/api/papers/{paper['id']}/status").json().get("complete"):
        time.sleep(0.2)
    return paper


def test_another_users_paper_is_a_404_not_a_403(bob, alices_paper):
    pid = alices_paper["id"]
    for method, path in [("get", f"/api/papers/{pid}"), ("delete", f"/api/papers/{pid}"),
                         ("get", f"/api/papers/{pid}/status"), ("post", f"/api/papers/{pid}/reanalyze"),
                         ("get", f"/api/papers/{pid}/export")]:
        r = getattr(bob, method)(path)
        assert r.status_code == 404, (method, path, r.status_code)


def test_bob_cannot_delete_alices_paper(alice, bob, alices_paper):
    bob.delete(f"/api/papers/{alices_paper['id']}")
    assert alice.get(f"/api/papers/{alices_paper['id']}").status_code == 200


def test_lists_and_aggregates_are_scoped(bob, alices_paper):
    assert bob.get("/api/papers").json() == []
    hits = bob.post("/api/search", json={"query": "confidential results method"}).json()
    hits = hits["results"] if isinstance(hits, dict) else hits
    assert hits == []
    rels = bob.get("/api/contradictions").json()
    rels = rels["results"] if isinstance(rels, dict) else rels
    assert rels == []
    graph = bob.post("/api/graph", json={}).json()
    assert graph.get("nodes", []) == []


def test_scoping_to_someone_elses_paper_ids_returns_nothing(bob, alices_paper):
    r = bob.post("/api/search", json={"query": "confidential", "paper_id": alices_paper["id"]})
    hits = r.json()["results"] if r.status_code == 200 and isinstance(r.json(), dict) else r.json()
    assert r.status_code in (200, 404)
    if r.status_code == 200:
        assert hits == []


def test_jobs_are_private(alice, bob, alices_paper):
    job = alice.post("/api/contradictions", json={}).json()
    assert bob.get(f"/api/jobs/{job['job_id']}").status_code == 404


def test_health_does_not_leak_other_libraries(client, alices_paper):
    body = client.get("/api/health").json()
    assert body["papers"] == 0 and body["library_fingerprint"] == ""


def test_agents_refuse_an_empty_scope_instead_of_reading_every_library(alices_paper):
    """The API always passes the caller's ids; the agents must not widen a missing
    scope to the whole database if some future caller forgets."""
    assert services.contradiction_agent.run_contradiction_scan(paper_ids=[]) == []
    assert services.contradiction_agent.run_contradiction_scan(paper_ids=None) == []
    assert services.hypothesis_agent.generate(paper_ids=None, user_id=None) == []
    assert services.hypothesis_agent.generate(paper_ids=[], user_id=None) == []


def test_an_empty_paper_scope_lists_no_relationships(bob, alices_paper):
    from db import StoredRelationship
    services.db.upsert_relationship(StoredRelationship(
        id="r1", claim_lo="c1", claim_hi="c2", paper_a=alices_paper["id"], paper_b=alices_paper["id"],
        relationship="contradiction"))
    assert services.db.list_relationships(paper_ids=[]) == []
    assert services.db.list_relationships(paper_ids=[], strict=True) == []
