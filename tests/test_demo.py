"""The read-only demo: anyone can look around, nobody can change it or spend
tokens through it."""

import time

import pytest
from fakes import make_pdf
from fastapi.testclient import TestClient

import api
import auth
from server import services


@pytest.fixture
def demo_library(alice):
    """A demo account owning one analysed paper (built through alice, then
    handed over, since the demo account itself can't upload)."""
    pdf = make_pdf(None, "Self-correction in language models", "Models revise answers.",
                   "Self-correction without feedback does not improve reasoning accuracy.")
    paper = alice.post("/api/papers/upload", files={"file": ("p.pdf", pdf, "application/pdf")}).json()
    deadline = time.time() + 20
    while time.time() < deadline and not alice.get(f"/api/papers/{paper['id']}/status").json().get("complete"):
        time.sleep(0.2)
    demo = services.db.create_user(api.settings.demo_email, auth.hash_password("unused-random-password"))
    with services.db._cursor() as cur:
        cur.execute("UPDATE papers SET user_id = %s WHERE id = %s", (demo.id, paper["id"]))
    return paper


@pytest.fixture
def visitor(demo_library):
    with TestClient(api.app) as c:
        r = c.post("/api/auth/demo")
        assert r.status_code == 200, r.text
        assert r.json()["is_demo"] is True
        yield c


def test_no_demo_account_means_no_demo(client):
    assert client.get("/api/auth/demo").json() == {"available": False}
    assert client.post("/api/auth/demo").status_code == 404


def test_availability_is_reported_once_the_account_exists(client, demo_library):
    assert client.get("/api/auth/demo").json() == {"available": True}


def test_visitor_can_read_the_library(visitor, demo_library):
    papers = visitor.get("/api/papers").json()
    assert [p["id"] for p in papers] == [demo_library["id"]]
    assert visitor.get(f"/api/papers/{demo_library['id']}").status_code == 200
    assert visitor.get("/api/contradictions").status_code == 200
    assert visitor.post("/api/search", json={"query": "self-correction reasoning"}).status_code == 200
    assert visitor.post("/api/graph", json={}).status_code == 200


@pytest.mark.parametrize("method,path,body", [
    ("post", "/api/contradictions", {}),
    ("post", "/api/hypotheses", {}),
    ("put", "/api/settings", {"library_name": "mine now"}),
    ("post", "/api/auth/logout-all", None),
    ("post", "/api/monitor/scan", {"topics": [{"name": "x", "keywords": ["x"]}]}),
    ("post", "/api/ask", {"question": "what is this?"}),
])
def test_visitor_cannot_write_or_spend(visitor, method, path, body):
    r = getattr(visitor, method)(path, json=body) if body is not None else getattr(visitor, method)(path)
    assert r.status_code == 403, (path, r.status_code, r.text)
    assert "demo" in r.json()["detail"].lower()


def test_visitor_cannot_upload_or_delete(visitor, demo_library):
    pdf = make_pdf(None, "Sneaky upload", "Body")
    assert visitor.post("/api/papers/upload", files={"file": ("x.pdf", pdf, "application/pdf")}).status_code == 403
    assert visitor.delete(f"/api/papers/{demo_library['id']}").status_code == 403
    assert len(visitor.get("/api/papers").json()) == 1


def test_graph_compute_is_ignored_for_the_demo(visitor, llm):
    before = llm.total_calls()
    assert visitor.post("/api/graph", json={"compute": True}).status_code == 200
    assert llm.total_calls() == before


def test_nobody_can_register_the_demo_address(client):
    r = client.post("/api/auth/register", json={"email": api.settings.demo_email, "password": "correct horse battery"})
    assert r.status_code == 409


def test_visitors_get_separate_short_sessions(demo_library):
    with TestClient(api.app) as a, TestClient(api.app) as b:
        ta = a.post("/api/auth/demo").json()["session_token"]
        tb = b.post("/api/auth/demo").json()["session_token"]
        assert ta != tb
        a.post("/api/auth/logout")
        assert b.get("/api/auth/me").status_code == 200  # one visitor leaving doesn't sign out the rest


def test_real_users_are_not_flagged_as_demo(alice):
    assert alice.get("/api/auth/me").json()["is_demo"] is False
