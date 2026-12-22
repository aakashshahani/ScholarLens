"""Jobs live in the database: they survive a restart and hold across workers."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import column, scalar

from db.job_store import LOST, DifferentRequestRunning, JobStore
from routes import contradictions
from server import access, background, services


def worker() -> JobStore:
    """A store with nothing in memory, as another web process (or this one restarted) has."""
    return JobStore(services.db._cursor)


def lose(job_id: str) -> None:
    """The worker running this job died ten minutes ago."""
    with services.db._cursor() as cur:
        cur.execute("UPDATE background_jobs SET heartbeat_at = now() - interval '10 minutes' WHERE id = %s", (job_id,))


def test_eight_workers_start_one_job_between_them():
    gate = threading.Barrier(8)

    def request(store):
        gate.wait()
        return store.start("u1", "ask", "same")

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(request, [worker() for _ in range(8)]))
    assert len({job_id for job_id, _ in results}) == 1
    assert sum(created for _, created in results) == 1


def test_another_worker_serves_the_result():
    job_id, _ = worker().start("u1", "ask", "q")
    worker().settle(job_id, "done", result={"answer": "42"})
    job = worker().get(job_id, "u1")
    assert (job["status"], job["result"], job["error"]) == ("done", {"answer": "42"}, None)
    assert worker().get(job_id, "u2") is None  # another user's job does not exist for you


def test_a_job_whose_worker_died_is_reported_as_failed():
    job_id, _ = worker().start("u1", "ask", "q")
    assert worker().get(job_id, "u1")["status"] == "running"
    lose(job_id)
    job = worker().get(job_id, "u1")
    assert (job["status"], job["error"]) == ("error", LOST)


def test_a_dead_job_does_not_block_a_new_one():
    dead, _ = worker().start("u1", "ask", "q")
    lose(dead)
    job_id, created = worker().start("u1", "ask", "another question")
    assert created and job_id != dead


def test_a_heartbeat_keeps_only_the_workers_own_jobs_alive():
    mine, other = worker(), worker()
    kept, _ = mine.start("u1", "ask", "q")
    lost, _ = other.start("u1", "clusters", "q")
    lose(kept)
    lose(lost)
    mine.beat()
    assert mine.get(kept, "u1")["status"] == "running"
    assert mine.get(lost, "u1")["status"] == "error"


def test_a_job_that_hangs_is_not_kept_alive_forever():
    store = worker()
    job_id, _ = store.start("u1", "ask", "q")
    lose(job_id)
    with services.db._cursor() as cur:
        cur.execute("UPDATE background_jobs SET created_at = now() - interval '3 hours'")
    store.beat()
    assert store.get(job_id, "u1")["status"] == "error"


def test_a_result_that_cannot_be_saved_ends_as_a_failure(monkeypatch):
    store = worker()
    job_id, _ = store.start("u1", "ask", "q")
    store.settle(job_id, "done", result=object())  # not JSON
    lose(job_id)
    store.beat()  # it no longer counts as running here
    assert store.get(job_id, "u1")["status"] == "error"


def test_work_that_outlived_its_lost_verdict_still_delivers():
    # the database was away for a few minutes, not the worker
    store = worker()
    job_id, _ = store.start("u1", "ask", "q")
    lose(job_id)
    assert store.get(job_id, "u1")["status"] == "error"
    store.settle(job_id, "done", result="late but right")
    assert store.get(job_id, "u1")["result"] == "late but right"


def test_a_different_request_is_refused_across_workers():
    worker().start("u1", "ask", "first")
    with pytest.raises(DifferentRequestRunning):
        worker().start("u1", "ask", "second")


def test_text_from_a_pdf_with_a_nul_character_survives():
    store = worker()
    job_id = store.add_finished("u1", "ask", {"answer": "a\x00b"})
    assert store.get(job_id, "u1")["result"] == {"answer": "a\x00b"}


def test_purge_removes_only_what_nobody_waits_for():
    store = worker()
    store.add_finished("u1", "ask", "old")
    with services.db._cursor() as cur:
        cur.execute("UPDATE background_jobs SET created_at = now() - interval '2 hours'")
    fresh = store.add_finished("u1", "ask", 2)
    long_running, _ = store.start("u1", "ask", "q")
    with services.db._cursor() as cur:
        cur.execute("UPDATE background_jobs SET created_at = now() - interval '90 minutes' "
                    "WHERE id = %s", (long_running,))
    assert store.purge() == 1
    assert set(column("SELECT id FROM background_jobs")) == {fresh, long_running}


def test_the_table_is_closed_to_the_public_api_role():
    assert scalar("SELECT relrowsecurity FROM pg_class WHERE relname = 'background_jobs'") is True


def test_a_restart_in_the_middle_is_visible_to_the_browser(alice, monkeypatch):
    monkeypatch.setattr(access, "scope_ids", lambda user, ids: ["p1"])
    monkeypatch.setattr(contradictions, "contradiction_bg", lambda *a, **k: None)  # the worker dies here
    monkeypatch.setattr(access, "resolve_model_and_meter", lambda user: "m")
    job_id = alice.post("/api/contradictions", json={}).json()["job_id"]
    monkeypatch.setattr(background, "job_store", worker())
    lose(job_id)
    job = alice.get(f"/api/jobs/{job_id}").json()
    assert (job["status"], job["error"]) == ("error", LOST)
