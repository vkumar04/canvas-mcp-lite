import asyncio
import io

import httpx
import pytest
from docx import Document
from pypdf import PdfWriter

from canvas_mcp_lite.tools import files

REAL_ASYNC_CLIENT = httpx.AsyncClient


@pytest.fixture(autouse=True)
def fake_course_id(monkeypatch):
    async def fake(identifier):
        return 100

    monkeypatch.setattr(files, "get_course_id", fake)


def _serve(monkeypatch, handler):
    """Route the module's httpx.AsyncClient through a MockTransport; record requests."""
    seen = []

    def wrapped(request):
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(
        files.httpx,
        "AsyncClient",
        lambda **kw: REAL_ASYNC_CLIENT(transport=httpx.MockTransport(wrapped), **kw),
    )
    return seen


def _docx_bytes(*paragraphs):
    doc = Document()
    for p in paragraphs:
        doc.add_paragraph(p)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _blank_pdf_bytes():
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _extract(monkeypatch, content, content_type, name):
    _serve(monkeypatch, lambda r: httpx.Response(200, content=content))
    return asyncio.run(files.download_and_extract_text("https://files.example/x", content_type, name))


def test_extract_plain_text(monkeypatch):
    out = _extract(monkeypatch, b"hello world", "text/plain", "notes.txt")
    assert out == "'notes.txt':\n\nhello world"


def test_extract_docx_by_extension_skips_blank_paragraphs(monkeypatch):
    out = _extract(monkeypatch, _docx_bytes("First para.", "", "Second para."),
                   "application/octet-stream", "Essay.DOCX")
    assert "(2 paragraphs)" in out
    assert "First para.\n\nSecond para." in out


def test_extract_empty_docx(monkeypatch):
    out = _extract(monkeypatch, _docx_bytes(), "", "empty.docx")
    assert "DOCX has no extractable paragraph text" in out


def test_extract_pdf_without_text(monkeypatch):
    out = _extract(monkeypatch, _blank_pdf_bytes(), "application/pdf", "scan")
    assert "PDF has no extractable text" in out


def test_extract_unsupported_type_returns_url(monkeypatch):
    out = _extract(monkeypatch, b"\x89PNG", "image/png", "pic.png")
    assert "text extraction not supported" in out
    assert "https://files.example/x" in out


def test_extract_raises_on_http_error(monkeypatch):
    _serve(monkeypatch, lambda r: httpx.Response(404))
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(files.download_and_extract_text("https://files.example/x", "text/plain", "a.txt"))


def test_extract_follows_redirects_without_canvas_token(monkeypatch):
    def handler(request):
        if request.url.host == "canvas.example":
            return httpx.Response(302, headers={"location": "https://s3.example/blob"})
        return httpx.Response(200, content=b"body")

    seen = _serve(monkeypatch, handler)
    out = asyncio.run(files.download_and_extract_text("https://canvas.example/f", "text/plain", "a.txt"))
    assert out.endswith("body")
    assert [r.url.host for r in seen] == ["canvas.example", "s3.example"]
    assert all("authorization" not in r.headers for r in seen)


def test_cap_text_truncates():
    assert files._cap_text("short", "a") == "short"
    exact = "x" * files.MAX_TEXT_CHARS
    assert files._cap_text(exact, "a") == exact
    long = "y" * (files.MAX_TEXT_CHARS + 5)
    out = files._cap_text(long, "big.txt")
    assert out.startswith("y" * files.MAX_TEXT_CHARS + "\n\n[... truncated")
    assert f"first {files.MAX_TEXT_CHARS} of {files.MAX_TEXT_CHARS + 5} characters of 'big.txt'" in out


def test_extract_applies_text_cap(monkeypatch):
    out = _extract(monkeypatch, b"z" * (files.MAX_TEXT_CHARS + 1), "text/plain", "big.txt")
    assert "[... truncated" in out


def test_extract_refuses_oversized_download(monkeypatch):
    out = _extract(monkeypatch, b"a" * (files.MAX_DOWNLOAD_BYTES + 1), "text/plain", "huge.txt")
    assert len(out) < 1000


def test_read_course_file_over_size_limit_skips_download(monkeypatch):
    async def fake_request(method, path, **kw):
        assert (method, path) == ("GET", "/courses/100/files/5")
        return {"display_name": "huge.pdf", "size": files.MAX_DOWNLOAD_BYTES + 1, "url": "https://x"}

    async def no_download(*a):
        raise AssertionError("should not download")

    monkeypatch.setattr(files, "canvas_request", fake_request)
    monkeypatch.setattr(files, "download_and_extract_text", no_download)
    out = asyncio.run(files.read_course_file("CS101", 5))
    assert "over the" in out and "huge.pdf" in out


def test_read_course_file_no_url(monkeypatch):
    async def fake_request(method, path, **kw):
        return {"display_name": "locked.pdf", "size": 10, "url": None}

    monkeypatch.setattr(files, "canvas_request", fake_request)
    assert "No download URL" in asyncio.run(files.read_course_file(100, 5))


def test_read_course_file_passes_metadata_to_extractor(monkeypatch):
    async def fake_request(method, path, **kw):
        return {"size": 10, "url": "https://dl", "content-type": "text/plain"}

    calls = []

    async def fake_download(url, content_type, name):
        calls.append((url, content_type, name))
        return "text"

    monkeypatch.setattr(files, "canvas_request", fake_request)
    monkeypatch.setattr(files, "download_and_extract_text", fake_download)
    assert asyncio.run(files.read_course_file(100, 5)) == "text"
    assert calls == [("https://dl", "text/plain", "file_5")]


def test_list_course_files(monkeypatch):
    async def fake_paginated(path, params=None, **kw):
        assert path == "/courses/100/files"
        return [{"display_name": "syllabus.pdf", "id": 1, "size": 42, "hidden": True},
                {"display_name": "a.txt", "id": 2}]

    monkeypatch.setattr(files, "canvas_paginated", fake_paginated)
    out = asyncio.run(files.list_course_files(100))
    assert "- syllabus.pdf (ID: 1, 42 bytes, hidden)" in out
    assert "- a.txt (ID: 2, 0 bytes, visible)" in out


def test_list_course_files_empty(monkeypatch):
    async def fake_paginated(path, params=None, **kw):
        return []

    monkeypatch.setattr(files, "canvas_paginated", fake_paginated)
    assert asyncio.run(files.list_course_files(100)) == "No files found."


def _upload_setup(monkeypatch, tmp_path, handler):
    path = tmp_path / "week1.pdf"
    path.write_bytes(b"%PDF-fake")
    step1 = []

    async def fake_request(method, path_, json_body=None, **kw):
        step1.append((method, path_, json_body))
        return {"upload_url": "https://upload.example/up",
                "upload_params": {"key": "abc", "policy": "p"}}

    monkeypatch.setattr(files, "canvas_request", fake_request)
    seen = _serve(monkeypatch, handler)
    return path, step1, seen


def test_upload_follows_redirect_to_confirm(monkeypatch, tmp_path):
    from canvas_mcp_lite import client as canvas_client

    monkeypatch.setattr(canvas_client, "CANVAS_API_URL", "https://canvas.example/api/v1")
    monkeypatch.setattr(canvas_client, "CANVAS_API_TOKEN", "secret")

    def handler(request):
        if request.method == "POST":
            return httpx.Response(303, headers={"location": "https://canvas.example/confirm?uuid=1"})
        return httpx.Response(200, json={"id": 77, "display_name": "week1.pdf"})

    path, step1, seen = _upload_setup(monkeypatch, tmp_path, handler)
    out = asyncio.run(files.upload_course_file(100, str(path), folder_path="Week 1"))

    assert step1 == [("POST", "/courses/100/files", {
        "name": "week1.pdf", "size": 9, "content_type": "application/pdf",
        "parent_folder_path": "Week 1"})]
    assert [(r.method, str(r.url)) for r in seen] == [
        ("POST", "https://upload.example/up"),
        ("GET", "https://canvas.example/confirm?uuid=1"),
    ]
    body = seen[0].content
    assert b'name="key"' in body and b"abc" in body
    assert b'filename="week1.pdf"' in body and b"%PDF-fake" in body
    # The Canvas bearer token must never go to the third-party upload host.
    assert "authorization" not in seen[0].headers
    assert seen[1].headers["accept"] == "application/json"
    # ...but the confirm step goes back to Canvas and must be authenticated.
    assert seen[1].headers["authorization"] == "Bearer secret"
    assert out == "Uploaded 'week1.pdf' (file ID: 77, 9 bytes)."

    # A redirect to any other host never gets the token.
    def elsewhere(request):
        if request.method == "POST":
            return httpx.Response(303, headers={"location": "https://evil.example/confirm"})
        return httpx.Response(200, json={"id": 78, "display_name": "week1.pdf"})

    _, _, seen = _upload_setup(monkeypatch, tmp_path, elsewhere)
    asyncio.run(files.upload_course_file(100, str(path)))
    assert "authorization" not in seen[1].headers


def test_upload_direct_201(monkeypatch, tmp_path):
    path, step1, seen = _upload_setup(
        monkeypatch, tmp_path, lambda r: httpx.Response(201, json={"id": 8, "display_name": "week1.pdf"}))
    out = asyncio.run(files.upload_course_file(100, str(path)))
    assert "parent_folder_path" not in step1[0][2]
    assert len(seen) == 1
    assert "file ID: 8" in out


def test_upload_missing_local_file(monkeypatch, tmp_path):
    async def fake_request(*a, **kw):
        raise AssertionError("no Canvas call expected")

    monkeypatch.setattr(files, "canvas_request", fake_request)
    out = asyncio.run(files.upload_course_file(100, str(tmp_path / "nope.pdf")))
    assert out.startswith("No such local file")


def test_delete_course_file(monkeypatch):
    calls = []

    async def fake_request(method, path, **kw):
        calls.append((method, path))
        return {"display_name": "old.pdf"}

    monkeypatch.setattr(files, "canvas_request", fake_request)
    assert asyncio.run(files.delete_course_file(9)) == "Deleted file 'old.pdf'."
    assert calls == [("DELETE", "/files/9")]
    assert "permanent" in files.delete_course_file.__doc__.lower()
