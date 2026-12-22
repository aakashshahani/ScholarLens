"""Hostile uploads and hostile URLs."""

import socket

import pytest
from conftest import column
from fakes import make_pdf

import api
from agents import paper_import
from config import UPLOAD_DIR
from routes import papers
from server import access, middleware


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
    pdf = make_pdf(None, "Traversal test", "Body")
    r = alice.post("/api/papers/upload", files={"file": ("../../../../api.pdf", pdf, "application/pdf")})
    assert r.status_code == 200
    assert column("SELECT filename FROM papers") == ["api.pdf"]
    assert not list(UPLOAD_DIR.glob("*.pdf")) and not (UPLOAD_DIR.parent.parent / "api.pdf").exists()


@pytest.mark.parametrize("name,expected", [
    ("../../etc/passwd", "passwd"),
    ("..\\..\\windows\\system.ini", "system.ini"),
    ("<script>alert(1)</script>.pdf", "script_.pdf"),
    ("", "upload.pdf"),
    (None, "upload.pdf"),
])
def test_display_names_are_sanitised(name, expected):
    assert papers.safe_display_name(name).endswith(expected)


@pytest.mark.parametrize("host,addr", [
    ("localhost", "127.0.0.1"),
    ("metadata.internal", "169.254.169.254"),   # cloud metadata endpoint
    ("intranet.local", "10.0.0.5"),
    ("router.local", "192.168.1.1"),
    ("v6.local", "::1"),
    # Ordinary names, so it is the address that refuses them and not the name.
    ("papers.example.com", "127.0.0.1"),
    ("papers.example.com", "10.0.0.5"),
    ("papers.example.com", "192.168.1.1"),
    ("papers.example.com", "169.254.169.254"),
    ("papers.example.com", "100.64.0.1"),       # carrier-grade NAT, used inside clouds
    ("papers.example.com", "fd00::5"),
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


def _blank_pdf(pages: int) -> bytes:
    import fitz
    doc = fitz.open()
    for _ in range(pages):
        doc.new_page()
    data = doc.tobytes()
    doc.close()
    return data


def test_a_pdf_with_no_text_is_rejected_before_it_is_metered(alice, llm):
    r = alice.post("/api/papers/upload", files={"file": ("scan.pdf", _blank_pdf(2), "application/pdf")})
    assert r.status_code == 422 and "text" in r.json()["detail"]
    assert llm.total_calls() == 0 and alice.get("/api/papers").json() == []


def test_a_pdf_over_the_page_cap_is_rejected():
    from config import settings
    from utils.pdf_parser import PDFRejected, extract_text
    with pytest.raises(PDFRejected) as e:
        extract_text(_blank_pdf(settings.max_pdf_pages + 1), max_pages=settings.max_pdf_pages,
                     max_chars=settings.max_pdf_text_chars, min_chars=0)
    assert e.value.status_code == 400 and "pages" in e.value.message


def test_page_cap_applies_to_uploads(alice, monkeypatch):
    from config import settings
    monkeypatch.setattr(settings, "max_pdf_pages", 3)
    r = alice.post("/api/papers/upload", files={"file": ("long.pdf", _blank_pdf(4), "application/pdf")})
    assert r.status_code == 400 and "pages" in r.json()["detail"]


def test_an_unreadable_pdf_is_a_400_not_a_500(alice):
    junk = b"%PDF-1.7\n" + b"not really a pdf " * 50
    r = alice.post("/api/papers/upload", files={"file": ("junk.pdf", junk, "application/pdf")})
    assert r.status_code == 400


def test_an_oversized_body_is_refused_before_it_is_read(alice):
    r = alice.post("/api/papers/upload", content=b"x",
                   headers={"Content-Length": str(2 * 1024**3), "Content-Type": "multipart/form-data; boundary=x"})
    assert r.status_code == 413
    r = alice.post("/api/contradictions", content=b"{}",
                   headers={"Content-Length": str(50 * 1024**2), "Content-Type": "application/json"})
    assert r.status_code == 413


def test_body_limits_leave_room_for_full_size_uploads():
    from config import settings
    assert middleware.body_limit("/api/papers/upload") > settings.max_upload_bytes
    assert middleware.body_limit("/api/papers/upload-batch") > middleware.MAX_BATCH_FILES * settings.max_upload_bytes


def test_a_full_size_upload_is_not_refused_by_the_body_limit(alice, monkeypatch):
    """A PDF right at the per-file cap, plus multipart framing, gets past the
    body limit (and on to the normal checks)."""
    from config import settings
    monkeypatch.setattr(settings, "max_upload_bytes", 200_000)
    pdf = make_pdf(None, "A full size paper", "Body text about graphs. " * 10)
    pdf += b"%" + b"0" * (settings.max_upload_bytes - len(pdf) - 1)   # pad to exactly the cap
    r = alice.post("/api/papers/upload", files={"file": ("full.pdf", pdf, "application/pdf")})
    assert r.status_code == 200, r.text


def test_scope_lists_are_bounded(alice):
    r = alice.post("/api/contradictions", json={"paper_ids": [f"p{i}" for i in range(access.MAX_SCOPE_IDS + 1)]})
    assert r.status_code == 422
