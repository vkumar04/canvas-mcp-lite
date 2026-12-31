"""Colors in Google Slides decks: report the text, fill, and background colors a
deck uses (resolving theme colors and placeholder inheritance), and change them
in place. Shares the deck/element/passage helpers with google_slides."""

from __future__ import annotations

import re
from typing import Optional

from ..google_client import GoogleAPIError, GoogleConfigError
from .files import _cap_text
from .google_slides import (
    _batch_update,
    _element_has_text,
    _explain_api_error,
    _extract_id,
    _find_element,
    _get_presentation,
    _locate_in_element,
    _paragraphs,
    _parse_cell_ref,
    _PassageNotFound,
    _shape_label,
)
from .google_text import preview

_THEME_COLORS = {
    "DARK1", "LIGHT1", "DARK2", "LIGHT2", "ACCENT1", "ACCENT2", "ACCENT3", "ACCENT4",
    "ACCENT5", "ACCENT6", "HYPERLINK", "FOLLOWED_HYPERLINK", "TEXT1", "BACKGROUND1",
    "TEXT2", "BACKGROUND2",
}
_NAMED_COLORS = {
    "black": "000000", "white": "FFFFFF", "gray": "808080", "grey": "808080",
    "red": "FF0000", "green": "008000", "blue": "0000FF", "navy": "000080",
    "yellow": "FFFF00", "orange": "FFA500", "purple": "800080", "teal": "008080",
}
# WCAG AA for normal-size text.
_MIN_CONTRAST = 4.5

_Rgb = tuple[float, float, float]


def _parse_color(color: str) -> dict:
    """A Slides OpaqueColor from '#RRGGBB', '#RGB', a basic name, or a theme slot."""
    value = color.strip()
    theme = value.upper().replace(" ", "_")
    if theme in _THEME_COLORS:
        return {"themeColor": theme}
    digits = _NAMED_COLORS.get(value.lower(), value.removeprefix("#"))
    if re.fullmatch(r"[0-9a-fA-F]{3}", digits):
        digits = "".join(d * 2 for d in digits)
    if not re.fullmatch(r"[0-9a-fA-F]{6}", digits):
        raise ValueError(
            f"'{color}' isn't a color I can use — nothing changed. Pass a hex code like #1A73E8, "
            f"a basic name ({', '.join(_NAMED_COLORS)}), or a theme color such as ACCENT1 or DARK1."
        )
    red, green, blue = (int(digits[i : i + 2], 16) / 255 for i in (0, 2, 4))
    return {"rgbColor": {"red": red, "green": green, "blue": blue}}


# --- Resolving colors ----------------------------------------------------------


class _Deck:
    """Lookups for inherited and theme colors in one presentation."""

    def __init__(self, presentation: dict):
        self.pages = {
            page.get("objectId"): page
            for kind in ("masters", "layouts", "slides")
            for page in presentation.get(kind) or []
        }
        self.presentation = presentation
        self.shapes: dict[str, dict] = {}
        for kind in ("masters", "layouts"):
            for page in presentation.get(kind) or []:
                for element in page.get("pageElements") or []:
                    if "shape" in element:
                        self.shapes[element.get("objectId", "")] = element["shape"] or {}

    def page_chain(self, page: dict) -> list[dict]:
        """The page, then its layout, then its master."""
        chain = [page]
        props = page.get("slideProperties") or {}
        layout = self.pages.get(props.get("layoutObjectId"))
        if layout:
            chain.append(layout)
        master_id = props.get("masterObjectId") or ((layout or {}).get("layoutProperties") or {}).get("masterObjectId")
        if master := self.pages.get(master_id):
            chain.append(master)
        return chain

    def shape_chain(self, shape: dict) -> list[dict]:
        """The shape, then the layout/master placeholders it inherits from."""
        chain = [shape]
        while len(chain) < 4:
            parent = self.shapes.get((chain[-1].get("placeholder") or {}).get("parentObjectId", ""))
            if parent is None:
                break
            chain.append(parent)
        return chain

    def rgb(self, color: Optional[dict], page: dict) -> Optional[_Rgb]:
        color = color or {}
        if "rgbColor" in color:
            value = color["rgbColor"] or {}
        elif "themeColor" in color:
            for source in self.page_chain(page):
                scheme = ((source.get("pageProperties") or {}).get("colorScheme") or {}).get("colors") or []
                match = next((c for c in scheme if c.get("type") == color["themeColor"]), None)
                if match:
                    value = match.get("color") or {}
                    break
            else:
                return None
        else:
            return None
        return value.get("red", 0), value.get("green", 0), value.get("blue", 0)

    def describe(self, color: Optional[dict], page: dict) -> str:
        rgb = self.rgb(color, page)
        text = "#" + "".join(f"{round(c * 255):02X}" for c in rgb) if rgb else ""
        theme = (color or {}).get("themeColor")
        if theme:
            return f"{text} ({theme})" if text else theme
        return text or "unknown"


def _fill(fills: list[Optional[dict]]) -> tuple[Optional[dict], str]:
    """(OpaqueColor, note) from the first fill that isn't inherited. No color and
    no note means unfilled; the note covers pictures and translucency."""
    for fill in fills:
        if not fill or fill.get("propertyState") == "INHERIT":
            continue
        if fill.get("propertyState") == "NOT_RENDERED":
            return None, ""
        if "stretchedPictureFill" in fill:
            return None, "picture"
        solid = fill.get("solidFill")
        if solid:
            alpha = solid.get("alpha", 1)
            return solid.get("color"), "" if alpha >= 1 else f"{round(alpha * 100)}% opaque"
    return None, ""


def _text_colors(text: Optional[dict]) -> list[tuple[Optional[dict], str]]:
    """(explicit OpaqueColor or None, joined text) per distinct color, in order."""
    found: list[tuple[Optional[dict], list[str]]] = []
    for element in (text or {}).get("textElements") or []:
        run = element.get("textRun") or element.get("autoText")
        content = (run or {}).get("content", "").strip()
        if not content:
            continue
        color = ((run.get("style") or {}).get("foregroundColor") or {}).get("opaqueColor")
        for seen, parts in found:
            if seen == color:
                parts.append(content)
                break
        else:
            found.append((color, [content]))
    return [(color, " ".join(parts)) for color, parts in found]


def _inherited_text_color(parents: list[dict]) -> Optional[dict]:
    for shape in parents:
        for element in (shape.get("text") or {}).get("textElements") or []:
            style = (element.get("textRun") or element.get("autoText") or {}).get("style") or {}
            color = (style.get("foregroundColor") or {}).get("opaqueColor")
            if color:
                return color
    return None


def _contrast(a: _Rgb, b: _Rgb) -> float:
    def luminance(rgb: _Rgb) -> float:
        linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    high, low = sorted((luminance(a), luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def _describe_text(
    deck: _Deck, page: dict, text: Optional[dict], parents: list[dict], behind: Optional[dict], behind_name: str
) -> list[str]:
    lines = []
    for explicit, sample in _text_colors(text):
        color = explicit or _inherited_text_color(parents) or {"themeColor": "DARK1"}
        line = f"text {deck.describe(color, page)}" + ("" if explicit else " [inherited]")
        front, back = deck.rgb(color, page), deck.rgb(behind, page)
        if front and back:
            ratio = _contrast(front, back)
            line += f", contrast {ratio:.1f}:1 on {behind_name}"
            if ratio < _MIN_CONTRAST:
                line += " — LOW"
        lines.append(f'{line}: "{preview(sample, 60)}"')
    return lines


def _describe_colors(
    deck: _Deck, page: dict, element: dict, background: Optional[dict], lines: list[str]
) -> None:
    object_id = element.get("objectId", "?")
    if "shape" in element:
        shape = element["shape"] or {}
        chain = deck.shape_chain(shape)
        color, note = _fill([(s.get("shapeProperties") or {}).get("shapeBackgroundFill") for s in chain])
        fill = (deck.describe(color, page) + (f", {note}" if note else "")) if color else "none"
        lines.append(f"  [{_shape_label(element)} id={object_id}] fill: {fill}")
        # What shows through a translucent fill isn't known, so no contrast then.
        behind = (None if note else color) if color else background
        name = "its fill" if color else "slide background"
        lines.extend("    " + t for t in _describe_text(deck, page, shape.get("text"), chain[1:], behind, name))
    elif "table" in element:
        lines.append(f"  [table id={object_id}]")
        for r, row in enumerate(element["table"].get("tableRows") or []):
            for c, cell in enumerate(row.get("tableCells") or []):
                color, note = _fill([(cell.get("tableCellProperties") or {}).get("tableCellBackgroundFill")])
                fill = (deck.describe(color, page) + (f", {note}" if note else "")) if color else "none"
                behind = (None if note else color) if color else background
                name = "its fill" if color else "slide background"
                texts = _describe_text(deck, page, cell.get("text"), [], behind, name)
                lines.append(f"    [{object_id}:{r}:{c}] fill: {fill}" + "".join(f"; {t}" for t in texts))
    elif "elementGroup" in element:
        for child in (element["elementGroup"] or {}).get("children") or []:
            _describe_colors(deck, page, child, background, lines)


def format_colors(presentation: dict, slide_id: str = "") -> str:
    deck = _Deck(presentation)
    blocks = []
    for n, slide in enumerate(presentation.get("slides") or [], start=1):
        if slide_id and slide.get("objectId") != slide_id:
            continue
        color, note = _fill(
            [(p.get("pageProperties") or {}).get("pageBackgroundFill") for p in deck.page_chain(slide)]
        )
        if color is None and not note:
            color = {"rgbColor": {"red": 1, "green": 1, "blue": 1}}
        shown = deck.describe(color, slide) if color else note
        lines = [f"Slide {n} (slide_id: {slide.get('objectId')}) — background: {shown}"]
        for element in slide.get("pageElements") or []:
            _describe_colors(deck, slide, element, color, lines)
        blocks.append("\n".join(lines))
    title = presentation.get("title", "deck")
    return (
        f"Colors in Google Slides deck: {title} (presentation_id: {presentation.get('presentationId', '?')})\n"
        "Contrast is measured against the box's own fill, or the slide background when it has none; "
        "text sitting on top of a separate shape or image isn't detected.\n\n"
        + _cap_text("\n\n".join(blocks) or "(no slides)", title)
    )


async def get_google_slides_colors(presentation_url: str, slide_id: str = "") -> str:
    """List the colors in a Google Slides deck: each slide's background, each
    box's and table cell's fill, and its text colors, with low text contrast
    flagged. Pass slide_id (from read_google_slides) for one slide, or leave it
    empty for the whole deck. Run this before set_google_slides_text_color or
    set_google_slides_fill_color, whose object IDs it prints. Colors inside
    images, charts, lines, and box outlines aren't covered."""
    try:
        presentation_id = _extract_id(presentation_url)
    except ValueError as exc:
        return str(exc)
    slide_id = slide_id.strip()
    try:
        presentation = await _get_presentation(presentation_id)
    except (GoogleConfigError, GoogleAPIError) as exc:
        return await _explain_api_error(exc, presentation_id)
    if slide_id and all(s.get("objectId") != slide_id for s in presentation.get("slides") or []):
        return f"No slide with id '{slide_id}' in this deck. Re-run read_google_slides."
    return format_colors(presentation, slide_id)


# --- Changing colors -----------------------------------------------------------


def _split_ids(object_ids: str) -> list[str]:
    return list(dict.fromkeys(i.strip() for i in object_ids.split(",") if i.strip()))


def _element_or_raise(presentation: dict, object_id: str) -> tuple[str, Optional[dict], dict]:
    """(element id, cell location, element); raises _PassageNotFound with the reason."""
    target_id, cell = _parse_cell_ref(object_id)
    element = _find_element(presentation, target_id)
    if element is None:
        raise _PassageNotFound(
            f"No element with id '{target_id}' in this deck — nothing changed. Re-run read_google_slides."
        )
    if cell is not None:
        try:
            element["table"]["tableRows"][cell["rowIndex"]]["tableCells"][cell["columnIndex"]]
        except (KeyError, IndexError):
            raise _PassageNotFound(f"'{object_id}' isn't a valid table cell in this deck — nothing changed.")
    return target_id, cell, element


def _whole_text_targets(presentation: dict, object_id: str) -> list[dict]:
    """Request targets covering all text of a box, a cell, or every filled cell of a table."""
    target_id, cell, element = _element_or_raise(presentation, object_id)
    if cell is None and "table" in element:
        targets = [
            {"objectId": target_id, "cellLocation": {"rowIndex": r, "columnIndex": c}}
            for r, row in enumerate(element["table"].get("tableRows") or [])
            for c, one in enumerate(row.get("tableCells") or [])
            if _paragraphs(one.get("text"))
        ]
    elif cell is None and "shape" not in element:
        raise _PassageNotFound(f"'{object_id}' is not a text element — nothing changed.")
    elif _element_has_text(element, cell):
        targets = [{"objectId": target_id, **({"cellLocation": cell} if cell else {})}]
    else:
        targets = []
    if not targets:
        # The API rejects styling the text of an empty shape.
        raise _PassageNotFound(f"'{object_id}' has no text to color — nothing changed.")
    return targets


async def set_google_slides_text_color(
    presentation_url: str, object_ids: str, color: str, quoted_text: str = "", occurrence: int = 1
) -> str:
    """Change the color of text in a Google Slides deck, in place. object_ids is one
    ID from read_google_slides or several separated by commas: a text box, a
    title, a table cell ('tableId:row:col'), or a table ID for all its cells.
    color is a hex code (#1A73E8), a basic name (navy), or a theme color (ACCENT1,
    DARK1, LIGHT1), which keeps following the deck's theme; "default" goes back
    to the color the theme gives that text. To color only some words, pass them
    as quoted_text with a single object ID (set occurrence if they repeat).
    Check get_google_slides_colors first so the new color is readable on what's
    behind it. For box fills and slide backgrounds use
    set_google_slides_fill_color. Requires Editor access."""
    ids, quote = _split_ids(object_ids), quoted_text.strip()
    if not ids:
        return "object_ids is empty — nothing changed."
    if quote and len(ids) > 1:
        return "quoted_text works with one object ID at a time — nothing changed."
    try:
        presentation_id = _extract_id(presentation_url)
        reset = color.strip().lower() == "default"
        # Naming the field while leaving it unset restores the inherited color.
        style = {} if reset else {"foregroundColor": {"opaqueColor": _parse_color(color)}}
    except ValueError as exc:
        return str(exc)
    try:
        presentation = await _get_presentation(presentation_id)
        if quote:
            target, _, (start, end) = _locate_in_element(presentation, ids[0], quote, occurrence)
            ranges = [(target, {"type": "FIXED_RANGE", "startIndex": start, "endIndex": end})]
        else:
            ranges = [(t, {"type": "ALL"}) for i in ids for t in _whole_text_targets(presentation, i)]
        await _batch_update(
            presentation_id,
            [
                {"updateTextStyle": {**target, "textRange": text_range, "style": style, "fields": "foregroundColor"}}
                for target, text_range in ranges
            ],
        )
    except _PassageNotFound as exc:
        return str(exc)
    except (GoogleConfigError, GoogleAPIError) as exc:
        return await _explain_api_error(exc, presentation_id)
    what = f'"{preview(quote)}" in {ids[0]}' if quote else ", ".join(ids)
    return f"Set text color to {color.strip()} for {what} in deck {presentation_id}."


def _fill_request(presentation: dict, object_id: str, color: Optional[dict]) -> dict:
    """The request that fills a slide, shape, table, or cell; color None clears it."""
    if any(s.get("objectId") == object_id for s in presentation.get("slides") or []):
        # Clearing a slide's own background brings back the theme's.
        return {
            "updatePageProperties": {
                "objectId": object_id,
                "pageProperties": {"pageBackgroundFill": {"solidFill": {"color": color}}} if color else {},
                "fields": "pageBackgroundFill.solidFill.color" if color else "pageBackgroundFill",
            }
        }
    target_id, cell, element = _element_or_raise(presentation, object_id)
    fill = {"solidFill": {"color": color}} if color else {"propertyState": "NOT_RENDERED"}
    field = "solidFill.color" if color else "propertyState"
    if "table" in element:
        request: dict = {
            "objectId": target_id,
            "tableCellProperties": {"tableCellBackgroundFill": fill},
            "fields": f"tableCellBackgroundFill.{field}",
        }
        if cell:
            request["tableRange"] = {"location": cell, "rowSpan": 1, "columnSpan": 1}
        return {"updateTableCellProperties": request}
    if "shape" in element:
        return {
            "updateShapeProperties": {
                "objectId": target_id,
                "shapeProperties": {"shapeBackgroundFill": fill},
                "fields": f"shapeBackgroundFill.{field}",
            }
        }
    raise _PassageNotFound(
        f"'{object_id}' can't be filled (only slides, text boxes, shapes, and tables can) — nothing changed."
    )


async def set_google_slides_fill_color(presentation_url: str, object_ids: str, color: str) -> str:
    """Change the background color of slides, text boxes, shapes, or table cells in
    a Google Slides deck, in place. object_ids is one ID from read_google_slides
    or several separated by commas: a slide_id (the slide's background), a box or
    shape, a table cell ('tableId:row:col'), or a table ID for all its cells.
    color is a hex code (#1A73E8), a basic name (navy), or a theme color (ACCENT1,
    LIGHT1); "none" makes a box or cell see-through and returns a slide to its
    theme background. The text keeps its color, so check it is still readable
    with get_google_slides_colors and adjust with set_google_slides_text_color.
    Requires Editor access."""
    ids = _split_ids(object_ids)
    if not ids:
        return "object_ids is empty — nothing changed."
    try:
        presentation_id = _extract_id(presentation_url)
        parsed = None if color.strip().lower() == "none" else _parse_color(color)
    except ValueError as exc:
        return str(exc)
    try:
        presentation = await _get_presentation(presentation_id)
        await _batch_update(presentation_id, [_fill_request(presentation, i, parsed) for i in ids])
    except _PassageNotFound as exc:
        return str(exc)
    except (GoogleConfigError, GoogleAPIError) as exc:
        return await _explain_api_error(exc, presentation_id)
    return f"Set fill color to {color.strip()} for {', '.join(ids)} in deck {presentation_id}."
