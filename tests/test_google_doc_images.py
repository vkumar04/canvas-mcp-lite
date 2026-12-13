import asyncio
import io

import pytest
from fastmcp.utilities.types import Image
from PIL import Image as PILImage

from canvas_mcp_lite.google_client import GoogleAPIError
from canvas_mcp_lite.tools import google_doc_images as gdi

DOC_ID = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"


def _png(size=(10, 10), mode="RGB"):
    out = io.BytesIO()
    PILImage.new(mode, size, "red").save(out, "PNG")
    return out.getvalue()


def _para(text="", style="NORMAL_TEXT", inline=(), positioned=()):
    elements = [{"textRun": {"content": text + "\n"}}] if text else []
    elements += [{"inlineObjectElement": {"inlineObjectId": i}} for i in inline]
    paragraph = {"elements": elements, "paragraphStyle": {"namedStyleType": style}}
    if positioned:
        paragraph["positionedObjectIds"] = list(positioned)
    return {"paragraph": paragraph}


def _inline(uri="", title="", description="", drawing=False):
    embedded = {"title": title, "description": description}
    if uri:
        embedded["imageProperties"] = {"contentUri": uri}
    if drawing:
        embedded["embeddedDrawingProperties"] = {}
    return {"inlineObjectProperties": {"embeddedObject": embedded}}


def _tab(title, content, inline=None, positioned=None, children=()):
    return {
        "tabProperties": {"title": title},
        "documentTab": {
            "body": {"content": content},
            "inlineObjects": inline or {},
            "positionedObjects": positioned or {},
        },
        "childTabs": list(children),
    }


def _document():
    about = [
        _para("Portfolio", "TITLE"),
        _para("About the Author", "HEADING_1"),
        _para("I grew up in Charlotte."),
        _para(inline=["img1"]),
        _para("That's me at age six."),
        {"table": {"tableRows": [{"tableCells": [{"content": [_para("Cell caption", inline=["img2"])]}]}]}},
    ]
    artifacts = [_para("Feedback Artifact 1", "HEADING_2"), _para("Screenshot of my draft", positioned=["pos1"])]
    return {
        "title": "Student Portfolio",
        "tabs": [
            _tab(
                "Intro",
                about,
                inline={
                    "img1": _inline("https://lh.example/1", title="Me", description="Kid on a bike"),
                    "img2": _inline(drawing=True),
                    "orphan": _inline("https://lh.example/3"),
                },
                children=[
                    _tab(
                        "Artifacts",
                        artifacts,
                        positioned={
                            "pos1": {"positionedObjectProperties": {"embeddedObject": {"imageProperties": {"contentUri": "https://lh.example/2"}}}}
                        },
                    )
                ],
            )
        ],
    }


def test_collect_images_labels_position_alt_text_and_tabs():
    entries = gdi.collect_images(_document())
    assert [e["object_id"] for e in entries] == ["img1", "img2", "orphan", "pos1"]
    first = entries[0]
    assert first["tab"] == "Intro"
    assert first["heading"] == "About the Author"
    assert first["before"] == "I grew up in Charlotte."
    assert first["after"] == "That's me at age six."
    assert entries[1]["kind"] == "drawing" and entries[1]["own_text"] == "Cell caption"
    assert entries[2]["heading"] == ""  # not referenced from the body
    assert entries[3]["tab"] == "Artifacts" and entries[3]["heading"] == "Feedback Artifact 1"
    label = gdi._label(1, first)
    assert "tab 'Intro' > About the Author" in label and "Alt text: Me / Kid on a bike" in label


def test_single_tab_and_legacy_body_omit_tab_names():
    doc = {"body": {"content": [_para("Intro", "HEADING_1"), _para(inline=["a"])]}, "inlineObjects": {"a": _inline("u")}}
    (entry,) = gdi.collect_images(doc)
    assert entry["tab"] == "" and entry["heading"] == "Intro"


def test_prepare_image_passes_small_images_and_downscales_big_ones():
    small = _png()
    assert gdi.prepare_image(small, "image/png") == (small, "png", "")
    data, fmt, note = gdi.prepare_image(_png((4000, 2000)), "image/png")
    assert fmt == "jpeg" and "4000x2000 to 1568x784" in note
    assert PILImage.open(io.BytesIO(data)).size == (1568, 784)
    _, fmt, _ = gdi.prepare_image(_png((3000, 3000), "RGBA"), "image/png")
    assert fmt == "png"  # transparency kept
    with pytest.raises(ValueError):
        gdi.prepare_image(b"<svg/>", "image/svg+xml")


def _harness(monkeypatch, document, fail=()):
    downloads = []

    async def fake_request(method, path, params=None, json_body=None, raw=False):
        assert params == {"includeTabsContent": "true"}
        return document

    async def fake_download(url, max_bytes=0):
        downloads.append(url)
        if url in fail:
            raise GoogleAPIError(403, "expired", url)
        return _png(), "image/png"

    monkeypatch.setattr(gdi, "google_request", fake_request)
    monkeypatch.setattr(gdi, "google_download", fake_download)
    return downloads


def test_get_images_returns_labeled_image_blocks(monkeypatch):
    downloads = _harness(monkeypatch, _document(), fail={"https://lh.example/3"})
    result = asyncio.run(gdi.get_google_doc_images(DOC_ID))
    assert "4 image(s)/object(s); showing 1–4" in result[0]
    images = [b for b in result if isinstance(b, Image)]
    assert len(images) == 2  # img1 and pos1; the drawing and the failed download are listed
    assert result[1].startswith("Image 1 — tab 'Intro' > About the Author") and result[2] is images[0]
    assert "drawing made in Google Docs" in result[-1] and "download failed (HTTP 403)" in result[-1]
    assert sorted(downloads) == ["https://lh.example/1", "https://lh.example/2", "https://lh.example/3"]


def test_get_images_windows_and_budget(monkeypatch):
    downloads = _harness(monkeypatch, _document())
    result = asyncio.run(gdi.get_google_doc_images(DOC_ID, max_images=1, start=4))
    assert "showing 4–4" in result[0] and "start=" not in result[0]
    assert downloads == ["https://lh.example/2"]  # only the requested window is downloaded

    _harness(monkeypatch, _document())
    monkeypatch.setattr(gdi, "RESPONSE_BUDGET_BYTES", 1)
    result = asyncio.run(gdi.get_google_doc_images(DOC_ID))
    assert "showing 1–2" in result[0] and "start=3" in result[0]  # one image, then the budget stops it

    assert "past the end" in asyncio.run(gdi.get_google_doc_images(DOC_ID, start=9))


def test_get_images_explains_non_docs_and_empty_docs(monkeypatch):
    async def not_a_doc(*args, **kwargs):
        raise GoogleAPIError(400, "This operation is not supported for this document", "x")

    monkeypatch.setattr(gdi, "google_request", not_a_doc)
    assert "isn't a Google Doc" in asyncio.run(gdi.get_google_doc_images(DOC_ID))

    _harness(monkeypatch, {"title": "Essay", "body": {"content": [_para("Words.")]}})
    assert "has no images" in asyncio.run(gdi.get_google_doc_images(DOC_ID))


def test_tool_sends_image_blocks_without_structured_copy(monkeypatch):
    from canvas_mcp_lite import server

    _harness(monkeypatch, _document())
    tool = asyncio.run(server.mcp.get_tool("get_google_doc_images"))
    assert tool.output_schema is None  # else the base64 is duplicated into structuredContent
    result = tool.convert_result(asyncio.run(gdi.get_google_doc_images(DOC_ID)))
    assert [b.type for b in result.content][:3] == ["text", "text", "image"]
    assert result.structured_content is None


def test_google_download_retries_with_token_only_when_refused(monkeypatch):
    import httpx

    from canvas_mcp_lite import google_client

    seen = []

    def handler(request):
        seen.append(request.headers.get("authorization"))
        if request.headers.get("authorization") is None and "private" in str(request.url):
            return httpx.Response(403)
        return httpx.Response(200, content=b"img", headers={"content-type": "image/png; x=1"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(google_client.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))

    async def fake_token(force=False):
        return "tok"

    monkeypatch.setattr(google_client, "_get_access_token", fake_token)
    assert asyncio.run(google_client.google_download("https://lh.example/public")) == (b"img", "image/png")
    assert seen == [None]
    asyncio.run(google_client.google_download("https://lh.example/private"))
    assert seen[1:] == [None, "Bearer tok"]
    with pytest.raises(GoogleAPIError):
        asyncio.run(google_client.google_download("https://lh.example/public", max_bytes=1))
