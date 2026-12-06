"""Hostile uploads and hostile URLs."""

import os
import socket

import pytest
from fakes import make_pdf

import api
from agents import paper_import


def test_renamed_non_pdf_is_rejected(alice):
    r = alice.post("/api/papers/upload", files={"file": ("evil.pdf", b"MZ\x90\x00 not a pdf", "application/pdf")})
    assert r.status_code == 400


def test_wrong_extension_is_rejected(alice):
    pdf = make_pdf(None, "Title", "Body")
    assert alice.post("/api/papers/upload", files={"file": ("paper.exe", pdf, "application/pdf")}).status_code == 400


def test_oversized_upload_is_cut_off(alice, monkeypatch):
    monkeypatch.setattr(api.settings, "max_upload_bytes", 2048)
    big = b"%PDF-1.7\n" + b"0" * 10_000
    assert alice.post("/api/papers/upload", files={"file": ("big.pdf", big, "application/pdf")}).status_code == 413


def test_traversal_filename_never_reaches_the_disk(alice):
    before = set(os.listdir(api.UPLOAD_DIR))
    pdf = make_pdf(None, "Traversal test", "Body")
    r = alice.post("/api/papers/upload", files={"file": ("../../../../api.pdf", pdf, "application/pdf")})
    assert r.status_code == 200
    after = set(os.listdir(api.UPLOAD_DIR))
    assert all(".." not in name for name in after - before)
    assert not (api.UPLOAD_DIR.parent.parent / "api.pdf").exists()


@pytest.mark.parametrize("name,expected", [
    ("../../etc/passwd", "passwd"),
    ("..\\..\\windows\\system.ini", "system.ini"),
    ("<script>alert(1)</script>.pdf", "script_.pdf"),
    ("", "upload.pdf"),
    (None, "upload.pdf"),
])
def test_display_names_are_sanitised(name, expected):
    assert api._safe_display_name(name).endswith(expected)


@pytest.mark.parametrize("host,addr", [
    ("localhost", "127.0.0.1"),
    ("metadata.internal", "169.254.169.254"),   # cloud metadata endpoint
    ("intranet.local", "10.0.0.5"),
    ("router.local", "192.168.1.1"),
    ("v6.local", "::1"),
])
def test_pdf_downloads_refuse_private_addresses(monkeypatch, host, addr):
    family = socket.AF_INET6 if ":" in addr else socket.AF_INET
    monkeypatch.setattr(paper_import.socket, "getaddrinfo",
                        lambda *a, **k: [(family, socket.SOCK_STREAM, 6, "", (addr, 0))])
    assert paper_import._host_is_public(host) is False
    assert paper_import._validate_pdf_url(f"https://{host}/paper.pdf") is False


def test_pdf_downloads_allow_public_addresses(monkeypatch):
    monkeypatch.setattr(paper_import.socket, "getaddrinfo",
                        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("151.101.1.140", 0))])
    assert paper_import._validate_pdf_url("https://arxiv.org/pdf/2401.00001") is True


def test_non_http_schemes_are_refused():
    for url in ("file:///etc/passwd", "ftp://example.com/a.pdf", "gopher://x", None, ""):
        assert paper_import._validate_pdf_url(url) is False


def test_admin_routes_fail_closed_without_a_token(alice):
    assert alice.post("/api/admin/fix-abstracts").status_code == 403
    assert alice.post("/api/admin/fix-abstracts", headers={"X-Admin-Token": ""}).status_code == 403


def test_security_headers_are_set(client):
    h = client.get("/health").headers
    assert h["x-content-type-options"] == "nosniff"
    assert h["x-frame-options"] == "DENY"
