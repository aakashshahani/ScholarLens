"""Requests that race, a ledger that is down, and bodies that lie about their size."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import anyio
import pytest
from conftest import column
from fastapi import HTTPException

from routes import contradictions
from server import access, background, middleware
from utils import llm as metered

HAIKU = {"model": "claude-haiku-4-5", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}


# ── Starting a job ───────────────────────────────────────────

def test_identical_simultaneous_requests_start_one_job():
    gate = threading.Barrier(8)
    prepared = []

    def request(_):
        gate.wait()

        def prepare():
            prepared.append(1)
            time.sleep(0.05)  # resolving the key and metering are database calls
            return "ready"
        return background.start_job("u1", "ask", "same", prepare)

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(request, range(8)))
    assert len({job_id for job_id, _, _ in results}) == 1
    assert sum(created for _, created, _ in results) == 1
    assert len(prepared) == 1  # so a free action is only charged once


def test_a_different_request_while_one_runs_is_a_409():
    background.start_job("u1", "ask", "first")
    with pytest.raises(HTTPException) as e:
        background.start_job("u1", "ask", "second")
    assert e.value.status_code == 409
    assert background.start_job("u2", "ask", "second")[1]  # another user is not affected


def test_a_refused_start_leaves_nothing_running():
    def refuse():
        raise HTTPException(status_code=402, detail="No free actions left.")
    with pytest.raises(HTTPException):
        background.start_job("u1", "ask", "f", refuse)
    assert column("SELECT status FROM background_jobs") == ["error"]
    _, created, _ = background.start_job("u1", "ask", "f")
    assert created


def test_the_scan_endpoint_attaches_a_repeat_to_the_running_job(alice, monkeypatch):
    monkeypatch.setattr(access, "scope_ids", lambda user, ids: ["p1"])
    monkeypatch.setattr(contradictions, "contradiction_bg", lambda *a, **k: None)  # stays "running"
    metered_calls = []
    monkeypatch.setattr(access, "resolve_model_and_meter", lambda user: metered_calls.append(1) or "m")
    first, second = (alice.post("/api/contradictions", json={}).json() for _ in range(2))
    assert first["job_id"] == second["job_id"]
    assert len(metered_calls) == 1


# ── Spending cap ─────────────────────────────────────────────

class _DownLedger:
    def llm_spend_today(self, key_source="server"):
        raise RuntimeError("database is down")

    def record_llm_usage(self, **_):
        raise RuntimeError("database is down")


def test_an_unreadable_ledger_stops_the_server_key_but_not_a_users_own(llm, monkeypatch):
    monkeypatch.setattr(metered, "_db", _DownLedger())
    with pytest.raises(metered.LLMBudgetUnavailable):
        metered.create(llm, purpose="t", **HAIKU)
    assert not llm.calls
    metered.create(llm, purpose="t", api_key="sk-ant-users-own-key", **HAIKU)


def test_spend_that_could_not_be_logged_still_counts(llm, monkeypatch):
    class ReadOnly(_DownLedger):
        def llm_spend_today(self, key_source="server"):
            return 0.0
    monkeypatch.setattr(metered, "_db", ReadOnly())
    monkeypatch.setenv("SERVER_DAILY_BUDGET_USD", "0.003")
    metered.create(llm, purpose="t", **HAIKU)
    metered.create(llm, purpose="t", **HAIKU)
    with pytest.raises(metered.LLMBudgetExceeded):
        metered.create(llm, purpose="t", **HAIKU)


def test_parallel_calls_cannot_all_slip_under_the_cap(monkeypatch):
    """Eight calls that could each cost $0.05 against a $0.10 cap: the first two
    reserve it all, and the rest are refused while those are still in flight."""
    release = threading.Event()

    class Slow:
        class messages:
            @staticmethod
            def create(**_):
                release.wait(10)

    monkeypatch.setenv("SERVER_DAILY_BUDGET_USD", "0.10")
    big = {**HAIKU, "max_tokens": 10_000}  # $0.05 of output at Haiku's price

    def call(_):
        try:
            metered.create(Slow, purpose="t", **big)
            return "sent"
        except metered.LLMBudgetExceeded:
            return "refused"

    with ThreadPoolExecutor(8) as pool:
        futures = [pool.submit(call, i) for i in range(8)]
        deadline = time.time() + 10
        while sum(f.done() for f in futures) < 6 and time.time() < deadline:
            time.sleep(0.02)
        release.set()
        outcomes = [f.result() for f in futures]
    assert outcomes.count("sent") == 2
    assert metered._reserved_usd == pytest.approx(0)  # nothing left reserved


def test_an_unknown_budget_reaches_the_user_as_a_503(alice, monkeypatch):
    from fakes import make_pdf
    monkeypatch.setattr(metered, "_db", _DownLedger())
    r = alice.post("/api/papers/upload",
                   files={"file": ("x.pdf", make_pdf(None, "Budget test", "Body."), "application/pdf")})
    assert r.status_code == 503
    assert "used up" not in r.json()["detail"]  # it isn't: we just can't tell


# ── Body size ────────────────────────────────────────────────

def _chunks(total: int):
    for _ in range(total // 65536 + 1):
        yield b" " * 65536


def test_a_chunked_body_over_the_limit_is_refused(alice, monkeypatch):
    monkeypatch.setattr(middleware, "MAX_JSON_BODY", 200_000)
    r = alice.post("/api/contradictions", content=_chunks(1_000_000),
                   headers={"Content-Type": "application/json"})
    assert r.status_code == 413


def test_a_chunked_body_under_the_limit_still_works(alice):
    r = alice.post("/api/contradictions", content=iter([b"{", b"}"]),
                   headers={"Content-Type": "application/json"})
    assert r.status_code == 200, r.text


def test_reading_stops_at_the_limit(monkeypatch):
    """The point of the cap is memory: the rest of the body is never pulled in."""
    monkeypatch.setattr(middleware, "MAX_JSON_BODY", 200_000)
    seen, sent = [], []

    async def app(scope, receive, send):
        for _ in range(100):  # an endless body, were nothing to stop it
            seen.append(len((await receive())["body"]))

    async def receive():
        return {"type": "http.request", "body": b" " * 65536, "more_body": True}

    async def send(message):
        sent.append(message)

    anyio.run(middleware.BodySizeLimit(app), {"type": "http", "path": "/api/ask", "headers": []}, receive, send)
    assert sum(seen) <= 200_000
    assert sent[0]["status"] == 413
