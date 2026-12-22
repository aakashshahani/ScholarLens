"""Blind review, corrections, shared reports, exports and account deletion."""

import csv
import io
import json

import pytest
from conftest import _signup, column, scalar
from fastapi.testclient import TestClient
from test_pipeline import _upload, _wait_analyzed, _wait_job

import api
from server import background, services
from utils import agreement

PASSWORD = "correct horse battery"


@pytest.fixture
def judged(alice, llm):
    """Alice's two papers with one judged pair for each verdict. The rows past the first are
    copies of it, since what matters here is the label."""
    for title, claim in (("Sparse & dense: 50% faster", "Sparse attention improves accuracy by 4 points."),
                         ("Dense attention still wins", "Sparse attention reduces accuracy by 3 points.")):
        _wait_analyzed(alice, _upload(alice, title, "We evaluate attention.", claim)["id"])
    _wait_job(alice, alice.post("/api/contradictions", json={}).json()["job_id"])
    with services.db._cursor() as cur:
        cur.execute("SELECT * FROM relationships WHERE relationship = 'contradiction' LIMIT 1")
        first = cur.fetchone()
        cur.execute("DELETE FROM relationships WHERE id <> %s", (first["id"],))
        for label in ("nuance", "support", "unrelated"):
            for side in ("claim_lo", "claim_hi"):  # a pair is unique, so each copy needs claims of its own
                cur.execute("INSERT INTO claims (id, paper_id, text, created_at) "
                            "SELECT id || %s, paper_id, text, created_at FROM claims WHERE id = %s",
                            (f"-{label}", first[side]))
            cur.execute("INSERT INTO relationships (id, claim_lo, claim_hi, paper_a, paper_b, relationship, "
                        "explanation, created_at) "
                        "SELECT %s, claim_lo || %s, claim_hi || %s, paper_a, paper_b, %s, 'Because.', created_at "
                        "FROM relationships WHERE id = %s", (label, f"-{label}", f"-{label}", label, first["id"]))
        cur.execute("UPDATE relationships SET id = 'contradiction' WHERE id = %s", (first["id"],))
    llm.calls.clear()
    return alice


# ── Blind review ─────────────────────────────────────────────

def test_the_verdict_is_hidden_until_the_answer_is_in(judged, llm):
    seen = set()
    for waiting in (4, 3, 2, 1):
        r = judged.get("/api/review/next")
        body = r.json()
        assert body["waiting"] == waiting
        assert set(body["pair"]) == {"id", "claim_a", "claim_b"}
        # this fixture's ids are the verdicts, so look at everything but the id
        shown = json.dumps([body["pair"]["claim_a"], body["pair"]["claim_b"]])
        assert not any(w in shown for w in ("contradiction", "nuance", "unrelated", "Because."))
        assert judged.get("/api/review/next").json()["pair"]["id"] == body["pair"]["id"]  # same after a reload
        rel = body["pair"]["id"]
        seen.add(rel)
        answer = judged.post(f"/api/review/{rel}", json={"label": "contradiction"}).json()
        assert answer["judge"] == rel and answer["agreed"] is (rel == "contradiction")
    assert seen == {"contradiction", "nuance", "support", "unrelated"}
    assert judged.get("/api/review/next").json() == {"waiting": 0, "pair": None}
    assert not llm.calls


def test_a_blind_answer_counts_once_and_a_later_change_of_mind_does_not_touch_it(judged):
    assert judged.post("/api/review/nuance", json={"label": "support"}).status_code == 200
    assert judged.post("/api/review/nuance", json={"label": "nuance"}).status_code == 404
    judged.put("/api/contradictions/nuance/review", json={"label": "nuance"})
    assert scalar("SELECT blind_label FROM relationships WHERE id = 'nuance'") == "support"
    score = judged.get("/api/review/score").json()
    assert (score["blind"]["n"], score["blind"]["agreed"]) == (1, 0)
    assert score["seen_first"]["n"] == 0


def test_a_pair_already_judged_in_the_open_is_not_offered_blind(judged):
    judged.post("/api/contradictions/support/feedback", json={"verdict": "agree"})
    offered = set()
    while pair := judged.get("/api/review/next").json()["pair"]:
        offered.add(pair["id"])
        judged.post(f"/api/review/{pair['id']}", json={"label": "nuance"})
    assert "support" not in offered
    score = judged.get("/api/review/score").json()
    assert (score["seen_first"]["n"], score["seen_first"]["agreed"]) == (1, 1)
    assert score["blind"]["n"] == 3


def test_bad_labels_and_other_peoples_pairs_are_refused(judged, bob):
    assert judged.post("/api/review/nuance", json={"label": "maybe"}).status_code == 422
    assert bob.get("/api/review/next").json() == {"waiting": 0, "pair": None}
    assert bob.post("/api/review/nuance", json={"label": "nuance"}).status_code == 404
    assert bob.put("/api/contradictions/nuance/review", json={"label": "nuance"}).status_code == 404
    assert column("SELECT user_label FROM relationships WHERE user_label IS NOT NULL") == []


def test_agreement_numbers():
    rows = [{"judge": "support", "mine": "support", "n": 20}, {"judge": "support", "mine": "nuance", "n": 5},
            {"judge": "nuance", "mine": "support", "n": 10}, {"judge": "nuance", "mine": "nuance", "n": 15}]
    s = agreement.summary(rows)  # the textbook kappa example: 0.70 observed, 0.50 by chance
    assert (s["n"], s["agreed"], s["kappa"]) == (50, 35, 0.4)
    assert s["by_verdict"] == [{"verdict": "nuance", "n": 25, "agreed": 15},
                               {"verdict": "support", "n": 25, "agreed": 20}]
    low, high = s["range"]
    assert (round(low, 3), round(high, 3)) == (0.562, 0.809)
    assert agreement.summary([]) == {"n": 0, "agreed": 0, "range": None, "kappa": None, "by_verdict": []}
    assert agreement.kappa([{"judge": "support", "mine": "support", "n": 9}]) is None
    assert agreement.wilson(5, 5)[0] > 0.5 and agreement.wilson(5, 5)[1] == pytest.approx(1)


# ── Corrections ──────────────────────────────────────────────

def test_a_correction_is_saved_shown_and_can_be_cleared(judged):
    r = judged.put("/api/contradictions/contradiction/review", json={"label": "nuance", "note": "  Different tasks. "})
    assert r.json() == {"id": "contradiction", "user_label": "nuance", "user_note": "Different tasks.",
                        "user_feedback": "disagree"}
    row = next(x for x in judged.get("/api/contradictions").json() if x["id"] == "contradiction")
    assert (row["relationship"], row["user_label"], row["user_note"]) == ("contradiction", "nuance", "Different tasks.")
    exported = judged.get("/api/contradictions/export?format=markdown").text
    assert "**Your label:** nuance" in exported and "**Your note:** Different tasks." in exported
    r = judged.put("/api/contradictions/contradiction/review", json={"label": None, "note": "left behind"})
    assert (r.json()["user_label"], r.json()["user_note"], r.json()["user_feedback"]) == (None, None, None)


def test_the_old_buttons_and_a_correction_never_contradict_each_other(judged):
    judged.put("/api/contradictions/nuance/review", json={"label": "support"})
    judged.post("/api/contradictions/nuance/feedback", json={"verdict": "agree"})
    assert scalar("SELECT user_label FROM relationships WHERE id = 'nuance'") == "nuance"
    judged.post("/api/contradictions/nuance/feedback", json={"verdict": "flag"})
    assert scalar("SELECT user_label FROM relationships WHERE id = 'nuance'") is None


# ── Shared reports ───────────────────────────────────────────

def test_a_report_opens_without_an_account_and_names_no_one(judged, client):
    judged.put("/api/contradictions/contradiction/review", json={"label": "nuance", "note": "private thought"})
    # called wrong, without saying what it should be
    judged.post("/api/contradictions/support/feedback", json={"verdict": "disagree"})
    link = judged.post("/api/reports", json={"title": "Attention"}).json()
    r = client.get(f"/api/shared/{link['token']}")
    assert r.status_code == 200
    assert (r.headers["cache-control"], r.headers["x-robots-tag"]) == ("no-store", "noindex")
    body = r.json()
    assert [p["relationship"] for p in body["pairs"]] == ["nuance", "nuance"]  # unrelated and support are left out
    fixed = next(p for p in body["pairs"] if p["corrected"])
    assert fixed["explanation"] is None and fixed["note"] is None  # reasoning for a label the owner rejected
    assert len(body["papers"]) == 2
    assert not any(s in r.text for s in ("alice", "private thought", link["id"]))


def test_a_report_is_a_copy(judged, client):
    token = judged.post("/api/reports", json={"title": "Before"}).json()["token"]
    before = client.get(f"/api/shared/{token}").json()
    for p in judged.get("/api/papers").json():
        judged.delete(f"/api/papers/{p['id']}")
    assert client.get(f"/api/shared/{token}").json() == before


def test_a_deleted_report_stops_working_and_only_its_owner_can_delete_it(judged, bob, client):
    link = judged.post("/api/reports", json={"title": "T", "include_notes": True}).json()
    assert bob.get("/api/reports").json() == []
    assert bob.delete(f"/api/reports/{link['id']}").status_code == 404
    assert judged.get("/api/reports").json() == [link]
    assert judged.delete(f"/api/reports/{link['id']}").status_code == 200
    assert client.get(f"/api/shared/{link['token']}").status_code == 404
    assert client.get("/api/shared/guess").status_code == 404


def test_only_reviewed_and_the_link_limit(judged, monkeypatch, client):
    from routes import library
    monkeypatch.setattr(library, "MAX_REPORTS", 1)
    only = {"title": "T", "only_reviewed": True, "include_notes": True}
    assert judged.post("/api/reports", json=only).status_code == 409
    judged.put("/api/contradictions/nuance/review", json={"label": "nuance", "note": "Agreed."})
    token = judged.post("/api/reports", json=only).json()["token"]
    pairs = client.get(f"/api/shared/{token}").json()["pairs"]
    shown = [(p["relationship"], p["note"], p["reviewed"], p["corrected"]) for p in pairs]
    assert shown == [("nuance", "Agreed.", True, False)]
    assert "Delete one" in judged.post("/api/reports", json=only).json()["detail"]


# ── Export ───────────────────────────────────────────────────

def test_citations_for_the_whole_library(judged):
    with services.db._cursor() as cur:  # same author, year and first word: the same key twice
        cur.execute("""UPDATE papers SET authors = '["Ada Lovelace"]', year = 2024, title = 'Dense {brace & 5%'""")
    bib = judged.get("/api/library/citations?format=bibtex").text
    keys = [line for line in bib.splitlines() if line.startswith("@")]
    assert len(keys) == len(set(keys)) == 2
    assert r"title = {Dense brace \& 5\%}," in bib
    assert bib.count("{") == bib.count("}")
    ris = judged.get("/api/library/citations?format=ris").text
    assert ris.count("TY  - ") == ris.count("ER  - ") == 2


def test_the_claims_table_is_safe_to_open_in_a_spreadsheet(judged):
    with services.db._cursor() as cur:
        cur.execute("""UPDATE claims SET text = '=HYPERLINK("http://x","y"), and a "quote"' WHERE id LIKE '%-nuance'""")
    rows = list(csv.DictReader(io.StringIO(judged.get("/api/library/claims").text.lstrip("\ufeff"))))
    assert len(rows) == scalar("SELECT count(*) FROM claims")
    risky = [r["claim"] for r in rows if "HYPERLINK" in r["claim"]]
    assert risky == ["""'=HYPERLINK("http://x","y"), and a "quote\""""] * 2
    assert {r["quote found in paper"] for r in rows} <= {"yes", "no", "not checked"}


def test_the_account_export_has_the_users_data_and_no_secrets(judged, bob):
    judged.put("/api/contradictions/nuance/review", json={"label": "nuance", "note": "mine"})
    judged.post("/api/reports", json={"title": "Shared"})
    r = judged.get("/api/account/export")
    out = json.loads(r.text)
    assert out["account"]["email"] == "alice@example.com"
    assert len(out["papers"]) == 2 and len(out["relationships"]) == 4 and out["shared_reports"][0]["title"] == "Shared"
    assert "mine" in r.text
    token = scalar("SELECT token FROM shared_reports")
    secret = scalar("SELECT password_hash FROM users WHERE email = 'alice@example.com'")
    assert not any(s in r.text for s in (token, secret, "password", "api_key"))
    assert json.loads(bob.get("/api/account/export").text)["papers"] == []


# ── Deleting the account ─────────────────────────────────────

def _rows_left(user_id: str) -> dict:
    """Every table with rows, except the anonymous cost ledger."""
    with services.db._cursor() as cur:
        cur.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'llm_usage'")
        left = {}
        for t in [r["tablename"] for r in cur.fetchall()]:
            cur.execute(f"SELECT count(*) AS n FROM {t}")
            if n := cur.fetchone()["n"]:
                left[t] = n
        return left


def test_deleting_an_account_leaves_nothing_behind(judged, client):
    me = judged.get("/api/auth/me").json()
    token = judged.post("/api/reports", json={"title": "T"}).json()["token"]
    judged.post(f"/api/papers/{judged.get('/api/papers').json()[0]['id']}/tags", json={"tag": "x"})
    judged.post("/api/monitor/topics", json={"name": "t", "keywords": ["k"]})
    _wait_job(judged, judged.post("/api/hypotheses", json={}).json()["job_id"])
    before = _rows_left(me["id"])
    assert {"embeddings", "relationships", "background_jobs", "shared_reports", "users", "sessions"} <= set(before)
    r = judged.post("/api/account/delete", json={"email": "ALICE@example.com", "password": PASSWORD})
    assert r.status_code == 200, r.text
    assert _rows_left(me["id"]) == {}
    assert judged.get("/api/auth/me").status_code == 401
    assert client.get(f"/api/shared/{token}").status_code == 404
    with TestClient(api.app) as c:
        _signup(c, "alice@example.com")  # the address is free again


def test_deleting_an_account_touches_no_one_else(judged, bob):
    _wait_analyzed(bob, _upload(bob, "Bob's paper", "Text.", "Bob claims a thing improves by 2 points.")["id"])
    judged.post("/api/account/delete", json={"email": "alice@example.com", "password": PASSWORD})
    assert [p["title"] for p in bob.get("/api/papers").json()] == ["Bob's paper"]
    assert scalar("SELECT count(*) FROM embeddings") > 0


@pytest.mark.parametrize("body", [
    {"email": "alice@example.com"}, {"email": "alice@example.com", "password": "wrong"},
    {"email": "bob@example.com", "password": PASSWORD}, {"email": "", "password": PASSWORD}])
def test_deleting_needs_the_right_email_and_password(alice, body):
    assert alice.post("/api/account/delete", json=body).status_code == 400
    assert alice.get("/api/auth/me").status_code == 200


def test_an_account_with_a_scan_running_waits(alice):
    me = alice.get("/api/auth/me").json()
    job, _ = background.job_store.start(me["id"], "contradictions")
    body = {"email": "alice@example.com", "password": PASSWORD}
    assert alice.post("/api/account/delete", json=body).status_code == 409
    background.job_store.settle(job, "done", result={})
    assert alice.post("/api/account/delete", json=body).status_code == 200


def test_the_demo_can_read_but_not_review_share_or_delete(client, alice, monkeypatch):
    monkeypatch.setattr(api.settings, "demo_email", "alice@example.com")
    assert alice.get("/api/review/score").status_code == 200
    for method, path, body in (("post", "/api/review/x", {"label": "nuance"}), ("post", "/api/reports", {"title": "T"}),
                               ("put", "/api/contradictions/x/review", {"label": "nuance"}),
                               ("post", "/api/account/delete", {"email": "alice@example.com", "password": PASSWORD})):
        assert getattr(alice, method)(path, json=body).status_code == 403, path


def test_everything_but_a_shared_link_needs_signing_in(client):
    for method, path in (("get", "/api/review/next"), ("get", "/api/review/score"), ("get", "/api/reports"),
                         ("get", "/api/library/claims"), ("get", "/api/library/citations"),
                         ("get", "/api/account/export")):
        assert getattr(client, method)(path).status_code == 401, path
