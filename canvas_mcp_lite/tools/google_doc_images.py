"""See the images in a Google Doc: photos, screenshots, collages, and charts
that read_google_doc's plain-text export leaves out. Each image comes back as
an MCP image block, labeled with where it sits in the doc."""

from __future__ import annotations

import asyncio
import io
from typing import Optional, Union

from fastmcp.utilities.types import Image

from ..google_client import (
    GOOGLE_DOCS_API,
    GoogleAPIError,
    GoogleConfigError,
    extract_doc_id,
    google_download,
    google_request,
)
from .google_docs import _explain_api_error

MAX_DIMENSION = 1568  # Claude downsizes anything larger, so sending more only costs bytes
PASS_THROUGH_BYTES = 1024 * 1024  # small images within MAX_DIMENSION go out unchanged
RESPONSE_BUDGET_BYTES = 8 * 1024 * 1024  # all images in one reply, after downscaling
MAX_IMAGES_LIMIT = 20
_PASS_THROUGH_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
_CONTEXT_CHARS = 160


def _clip(text: str, limit: int = _CONTEXT_CHARS) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


def _paragraph_text(paragraph: dict) -> str:
    return "".join(
        (item.get("textRun") or {}).get("content", "") for item in paragraph.get("elements") or []
    ).strip()


def _walk_paragraphs(content: Optional[list], out: list[dict]) -> None:
    """Flatten body content into paragraphs in reading order (table cells and
    tables of contents included): text, heading flag, and the objects in it."""
    for element in content or []:
        paragraph = element.get("paragraph")
        if paragraph is not None:
            style = (paragraph.get("paragraphStyle") or {}).get("namedStyleType", "")
            object_ids = [
                item["inlineObjectElement"]["inlineObjectId"]
                for item in paragraph.get("elements") or []
                if (item.get("inlineObjectElement") or {}).get("inlineObjectId")
            ]
            object_ids += paragraph.get("positionedObjectIds") or []
            out.append(
                {
                    "text": _paragraph_text(paragraph),
                    "heading": style.startswith("HEADING") or style in ("TITLE", "SUBTITLE"),
                    "objects": object_ids,
                }
            )
        for row in (element.get("table") or {}).get("tableRows") or []:
            for cell in row.get("tableCells") or []:
                _walk_paragraphs(cell.get("content"), out)
        _walk_paragraphs((element.get("tableOfContents") or {}).get("content"), out)


def _iter_tabs(tabs: Optional[list]):
    for tab in tabs or []:
        yield tab
        yield from _iter_tabs(tab.get("childTabs"))


def _embedded(objects: dict, object_id: str) -> Optional[dict]:
    obj = objects.get(object_id) or {}
    props = obj.get("inlineObjectProperties") or obj.get("positionedObjectProperties") or {}
    return props.get("embeddedObject")


def collect_images(document: dict) -> list[dict]:
    """Every embedded object in the doc's tabs (or its body, for a response
    without tabs), in reading order, with its location and alt text. Objects
    no paragraph refers to (e.g. in a header) are appended at the end."""
    tabs = list(_iter_tabs(document.get("tabs")))
    if tabs:
        sources = [
            ((tab.get("tabProperties") or {}).get("title", ""), tab.get("documentTab") or {}) for tab in tabs
        ]
    else:
        sources = [("", document)]
    multi_tab = len(sources) > 1

    images: list[dict] = []
    for tab_title, tab in sources:
        objects = {**(tab.get("inlineObjects") or {}), **(tab.get("positionedObjects") or {})}
        paragraphs: list[dict] = []
        _walk_paragraphs((tab.get("body") or {}).get("content"), paragraphs)
        placed: set[str] = set()
        heading = ""
        for i, paragraph in enumerate(paragraphs):
            if paragraph["heading"] and paragraph["text"]:
                heading = paragraph["text"]
            for object_id in paragraph["objects"]:
                embedded = _embedded(objects, object_id)
                if embedded is None or object_id in placed:
                    continue
                placed.add(object_id)
                before = next(
                    (p["text"] for p in reversed(paragraphs[:i]) if p["text"] and not p["heading"]), ""
                )
                after = next((p["text"] for p in paragraphs[i + 1 :] if p["text"]), "")
                images.append(
                    _image_entry(object_id, embedded, tab_title if multi_tab else "", heading,
                                 paragraph["text"], before, after)
                )
        for object_id in objects:
            embedded = _embedded(objects, object_id)
            if object_id not in placed and embedded is not None:
                images.append(_image_entry(object_id, embedded, tab_title if multi_tab else "", "", "", "", ""))
    return images


def _image_entry(object_id, embedded, tab, heading, own, before, after) -> dict:
    image_props = embedded.get("imageProperties") or {}
    if image_props.get("contentUri"):
        kind = "image"
    elif "embeddedDrawingProperties" in embedded:
        kind = "drawing"
    else:
        kind = "object"
    return {
        "object_id": object_id,
        "kind": kind,
        "content_uri": image_props.get("contentUri", ""),
        "title": (embedded.get("title") or "").strip(),
        "description": (embedded.get("description") or "").strip(),
        "tab": tab,
        "heading": heading,
        "own_text": own,
        "before": before,
        "after": after,
    }


def _label(n: int, entry: dict) -> str:
    where = " > ".join(part for part in (entry["tab"] and f"tab '{entry['tab']}'", entry["heading"]) if part)
    lines = [f"Image {n}" + (f" — {where}" if where else " — (no heading above it)")]
    if entry["title"] or entry["description"]:
        alt = " / ".join(p for p in (entry["title"], entry["description"]) if p)
        lines.append(f"Alt text: {_clip(alt)}")
    if entry["own_text"]:
        lines.append(f"Same paragraph: {_clip(entry['own_text'])}")
    if entry["before"]:
        lines.append(f"Text before: {_clip(entry['before'])}")
    if entry["after"]:
        lines.append(f"Text after: {_clip(entry['after'])}")
    return "\n".join(lines)


def prepare_image(data: bytes, content_type: str) -> tuple[bytes, str, str]:
    """(bytes, format, note) ready to send: images larger than MAX_DIMENSION or
    PASS_THROUGH_BYTES are downscaled and re-encoded as JPEG (PNG when they
    have transparency). Raises ValueError for data Pillow can't open."""
    from PIL import Image as PILImage, UnidentifiedImageError

    try:
        with PILImage.open(io.BytesIO(data)) as img:
            img.load()
            width, height = img.size
            if (
                max(width, height) <= MAX_DIMENSION
                and len(data) <= PASS_THROUGH_BYTES
                and content_type in _PASS_THROUGH_TYPES
            ):
                return data, content_type.split("/")[1], ""
            img = img.copy()
    except (UnidentifiedImageError, OSError, PILImage.DecompressionBombError) as exc:
        raise ValueError(f"not a readable image ({exc.__class__.__name__})")

    img.thumbnail((MAX_DIMENSION, MAX_DIMENSION))
    out = io.BytesIO()
    transparent = img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info)
    if transparent:
        img.convert("RGBA").save(out, "PNG", optimize=True)
        fmt = "png"
    else:
        img.convert("RGB").save(out, "JPEG", quality=85, optimize=True)
        fmt = "jpeg"
    note = f"downscaled from {width}x{height} to {img.width}x{img.height}" if img.size != (width, height) else ""
    return out.getvalue(), fmt, note


async def _fetch(entry: dict, semaphore: asyncio.Semaphore):
    """(Image, note) or (None, reason it couldn't be shown)."""
    async with semaphore:
        try:
            data, content_type = await google_download(entry["content_uri"])
        except GoogleAPIError as exc:
            return None, f"download failed (HTTP {exc.status_code})"
    try:
        data, fmt, note = await asyncio.to_thread(prepare_image, data, content_type)
    except ValueError as exc:
        return None, str(exc)
    return Image(data=data, format=fmt), note


async def get_google_doc_images(
    doc_url: str, max_images: int = 10, start: int = 1
) -> Union[str, list[Union[str, Image]]]:
    """See the images in a Google Doc — photos, screenshots, collages, charts,
    and other embedded artifacts that read_google_doc's text leaves out. Each
    image is returned as an actual image, labeled with its place in the doc:
    the tab (for multi-tab docs), the nearest heading above it, its alt text,
    and the text around it. Use it alongside read_google_doc when grading
    visual work (portfolios, collages, annotated screenshots). Large images are
    downscaled. Returns up to max_images (at most 20) starting at image number
    `start`; when a doc has more, the reply says what start to pass next.
    Drawings made in Docs can't be exported and are listed by position only."""
    try:
        doc_id = extract_doc_id(doc_url)
    except ValueError as exc:
        return str(exc)
    max_images = max(1, min(int(max_images), MAX_IMAGES_LIMIT))
    start = max(1, int(start))
    try:
        document = await google_request(
            "GET", f"{GOOGLE_DOCS_API}/documents/{doc_id}", params={"includeTabsContent": "true"}
        )
    except GoogleConfigError as exc:
        return str(exc)
    except GoogleAPIError as exc:
        if exc.status_code == 400:
            return (
                f"File {doc_id} isn't a Google Doc the Docs API can open (an uploaded .docx or PDF "
                "in Drive, or a Slides deck?). Use read_google_slides for a deck, or "
                "get_submission_content for an uploaded file."
            )
        return await _explain_api_error(exc, doc_id)

    title = document.get("title", doc_id)
    entries = collect_images(document)
    if not entries:
        return f"Google Doc: {title} (doc_id: {doc_id}) has no images or embedded objects."
    if start > len(entries):
        return f"Google Doc: {title} has only {len(entries)} image(s) — start={start} is past the end."

    window = entries[start - 1 : start - 1 + max_images]
    semaphore = asyncio.Semaphore(4)
    # Content URIs expire (about 30 minutes), so download everything right away.
    fetched = await asyncio.gather(
        *(_fetch(e, semaphore) if e["content_uri"] else _no_uri(e) for e in window)
    )

    blocks: list[Union[str, Image]] = []
    skipped: list[str] = []
    used = 0
    shown_through = start - 1
    for n, (entry, (image, note)) in enumerate(zip(window, fetched), start=start):
        if image is not None and used + len(image.data or b"") > RESPONSE_BUDGET_BYTES and used:
            break  # keep the reply a sane size; the rest are offered via `start`
        shown_through = n
        label = _label(n, entry)
        if image is None:
            skipped.append(f"{label}\n(Not shown: {note}.)")
            continue
        used += len(image.data or b"")
        blocks.append(label + (f"\n({note})" if note else ""))
        blocks.append(image)

    header = [
        f"Google Doc: {title} (doc_id: {doc_id}) — {len(entries)} image(s)/object(s); "
        f"showing {start}–{shown_through}."
    ]
    if shown_through < len(entries):
        header.append(f"Call again with start={shown_through + 1} for the rest.")
    tail = ["\n\n".join(skipped)] if skipped else []
    return ["\n".join(header), *blocks, *tail]


async def _no_uri(entry: dict):
    if entry["kind"] == "drawing":
        return None, "a drawing made in Google Docs — the API can't export it; open the doc to see it"
    return None, "an embedded object with no downloadable image (e.g. a chart or equation)"
