"""What running the service depends on: probes, logs, crashes, email, and the local-run warning."""

import logging
import smtplib
from types import SimpleNamespace

import psycopg2
import pytest
from fastapi.testclient import TestClient

import api
from agents import monitoring_agent
from config.settings import Settings
from db import database
from server import services
from utils.log import request_id


@pytest.fixture
def logs(caplog):
    # api.py replaces the root handlers, so put pytest's back for the test.
    logging.getLogger().addHandler(caplog.handler)
    caplog.set_level(logging.INFO)
    yield caplog
    logging.getLogger().removeHandler(caplog.handler)


def _no_database(*a, **k):
    raise psycopg2.OperationalError("could not connect to server at db.secret.example")


def test_ready_says_which_commit_runs(client, monkeypatch):
    monkeypatch.setenv("RENDER_GIT_COMMIT", "916a5d9c0ffee")
    r = client.get("/api/ready")
    assert r.status_code == 200
    assert r.json() == {"status": "ready", "database": True, "ai_paused": False, "version": "916a5d9"}
    assert client.head("/api/ready").status_code == 200


def test_ready_fails_without_the_database_but_health_does_not(client, monkeypatch, logs):
    monkeypatch.setattr(services.db, "_cursor", _no_database)
    r = client.get("/api/ready")
    assert r.status_code == 503 and r.json()["database"] is False
    assert "secret.example" not in r.text + logs.text
    assert client.get("/health").status_code == 200   # a restart wouldn't bring the database back


def test_a_crash_is_readable_in_the_browser_and_traceable_in_the_logs(alice, monkeypatch, logs):
    monkeypatch.setattr(services.db, "list_monitor_topics", lambda *a, **k: 1 / 0)
    r = alice.get("/api/monitor/topics", headers={"Origin": "http://localhost:3000"})
    assert r.status_code == 500
    code = r.headers["X-Request-ID"]
    assert code in r.json()["detail"] and "division" not in r.text
    # Without this header the browser hides the answer from the page.
    assert r.headers["access-control-allow-origin"] == "http://localhost:3000"
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    crash = next(rec for rec in logs.records if rec.exc_info)
    assert "ZeroDivisionError" in logs.text and "/api/monitor/topics" in crash.getMessage()


def test_each_request_has_its_own_id(client):
    ids = {client.get("/health").headers["X-Request-ID"] for _ in range(3)}
    assert len(ids) == 3 and request_id.get() == "-"


def test_logs_hold_the_route_not_the_secret_link(client, logs):
    assert client.get("/api/shared/a-secret-token").status_code == 404
    assert "/api/shared/{token}" in logs.text and "a-secret-token" not in logs.text


def test_healthy_probes_are_not_logged(client, logs):
    client.get("/health")
    client.get("/api/ready")
    assert not [r for r in logs.records if r.name == "api"]


def test_monitor_worker_names_users_by_id(alice, logs, monkeypatch):
    from jobs.run_monitor import run
    alice.post("/api/monitor/topics", json={"name": "t", "keywords": ["x"], "sources": ["arxiv"]})
    alice.put("/api/settings", json={"digest_email": "alice@example.com"})

    def fail(**k):
        raise RuntimeError("source down")
    for scan in (lambda **k: ([], True, None, []), fail):
        run(db=services.db, monitor=SimpleNamespace(run_scan_persisted=scan))
    assert "digest emailed" in logs.text and "source down" in logs.text
    assert "alice@example.com" not in logs.text


# ── Digest email ──

@pytest.fixture
def mail(monkeypatch):
    monkeypatch.setenv("GMAIL_USER", "sender@example.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "app-password")
    monkeypatch.setitem(monitoring_agent._email_check, "at", 0.0)
    opened = []

    def connect(address, timeout):
        opened.append((address, timeout))
        return SimpleNamespace(close=lambda: None)
    monkeypatch.setattr(monitoring_agent.socket, "create_connection", connect)
    return opened


def test_email_not_set_up(alice):
    assert "isn't set up" in alice.get("/api/monitor/email").json()["problem"]
    with TestClient(api.app) as stranger:
        assert stranger.get("/api/monitor/email").status_code == 401


def test_email_ok_is_checked_once(alice, mail):
    assert [alice.get("/api/monitor/email").json()["problem"] for _ in range(3)] == [None] * 3
    assert len(mail) == 1 and mail[0][1] <= 5


def test_blocked_mail_port_is_reported_and_no_summary_is_bought(alice, mail, monkeypatch, llm):
    def blocked(*a, **k):
        raise TimeoutError
    monkeypatch.setattr(monitoring_agent.socket, "create_connection", blocked)
    assert "can't reach the mail service" in alice.get("/api/monitor/email").json()["problem"]
    result = SimpleNamespace(scored_papers=["one"])
    sent, why = services.monitor._email_digest("a@example.com", [result])
    assert sent is False and "can't reach" in why and not llm.calls


@pytest.mark.parametrize("error, says", [
    (smtplib.SMTPAuthenticationError(535, b"bad"), "refused this server's sign-in"),
    (TimeoutError(), "couldn't be delivered"),
    (smtplib.SMTPRecipientsRefused({}), "couldn't be delivered"),
])
def test_a_failed_send_says_why(mail, monkeypatch, error, says):
    def fail(*a, **k):
        raise error
    monkeypatch.setattr(services.monitor, "send_digest_email", fail)
    sent, why = services.monitor._email_digest("a@example.com", [])
    assert sent is False and says in why


def test_digest_is_sent_over_a_verified_connection(mail, monkeypatch):
    seen = {}

    class Server:
        def __init__(self, host, port, timeout):
            seen.update(host=host, port=port, timeout=timeout)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def ehlo(self, *a):
            pass

        login = ehlo

        def starttls(self, context):
            seen["checks_name"] = context.check_hostname

        def sendmail(self, sender, to, message):
            seen["to"] = to
    monkeypatch.setattr(monitoring_agent.smtplib, "SMTP", Server)
    assert services.monitor._email_digest("a@example.com", []) == (True, None)
    assert seen == {"host": "smtp.gmail.com", "port": 587, "timeout": 15, "checks_name": True, "to": "a@example.com"}


# ── Local runs ──

@pytest.mark.parametrize("url, secure, warns", [
    ("postgresql://u:p@aws-0.pooler.supabase.com:5432/postgres", False, True),
    ("postgresql://u:p@aws-0.pooler.supabase.com:5432/postgres", True, False),
    ("postgresql://postgres:local@localhost:55433/scholarlens", False, False),
    ("", False, False),
])
def test_a_local_run_on_a_remote_database_is_noticed(url, secure, warns):
    assert Settings(database_url=url, cookie_secure=secure).local_run_on_remote_database is warns


# ── Connections that died while idle ──

def _kill_idle_connections():
    """What a database restart or a pooler's idle timeout does to the pool."""
    other = psycopg2.connect(api.settings.database_url)
    with other, other.cursor() as cur:
        cur.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND pid <> pg_backend_pid()")
        killed = cur.rowcount
    other.close()
    return killed


def test_a_visitor_after_a_quiet_spell_gets_an_answer(client, monkeypatch):
    assert client.get("/api/ready").status_code == 200
    assert _kill_idle_connections() >= 1
    monkeypatch.setattr(database, "_IDLE_CHECK_S", 0)   # as if the spell had been long enough
    assert client.get("/api/ready").status_code == 200


def test_after_a_restart_at_most_one_request_fails(client):
    with database.pooled_connection(), database.pooled_connection(), database.pooled_connection():
        pass
    _kill_idle_connections()
    codes = [client.get("/api/ready").status_code for _ in range(4)]
    assert codes[1:] == [200, 200, 200]
