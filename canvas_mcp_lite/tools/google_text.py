"""Passage matching and edit planning shared by the Google Docs and Slides
tools. Positions are Docs API indices (UTF-16 code units); Slides text bodies
are converted to the same paragraph shape (google_slides._text_as_doc_content)
so both editors locate quotes and plan delete/insert steps the same way."""

from __future__ import annotations

import bisect
import re


def utf16_len(text: str) -> int:
    """Length in UTF-16 code units — the unit Docs API indices are measured in
    (an emoji is one Python character but two Docs indices)."""
    return len(text.encode("utf-16-le")) // 2


def iter_text_runs(content) -> list[tuple[int, str]]:
    """(doc_start_index, text) for every text run in a body/cell content list,
    in document order. Tables and TOCs nest their own content lists."""
    runs: list[tuple[int, str]] = []
    for element in content or []:
        paragraph = element.get("paragraph")
        if paragraph:
            for item in paragraph.get("elements") or []:
                run = item.get("textRun")
                if run and item.get("startIndex") is not None:
                    runs.append((item["startIndex"], run.get("content", "")))
        table = element.get("table")
        if table:
            for row in table.get("tableRows") or []:
                for cell in row.get("tableCells") or []:
                    runs.extend(iter_text_runs(cell.get("content")))
        toc = element.get("tableOfContents")
        if toc:
            runs.extend(iter_text_runs(toc.get("content")))
    return runs


# Docs auto-substitutes typographic punctuation as students type; the LLM quoting
# an export usually writes the ASCII form. Fold both sides to ASCII so they match.
_PUNCTUATION_FOLD = str.maketrans(
    {
        "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",  # single quotes
        "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u201f": '"',  # double quotes
        "\u2032": "'", "\u2033": '"',  # primes
        "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-", "\u2212": "-",  # dashes
        "\u2026": "...",  # ellipsis
    }
)


def normalize(text: str) -> tuple[str, list[int]]:
    """Collapse whitespace runs to single spaces, fold typographic quotes and
    dashes to ASCII, and lowercase — keeping a map from each normalized position
    back to its original one. Quotes come from an LLM reading an export, so
    line wrapping, smart quotes, and capitalization rarely match the doc exactly."""
    chars: list[str] = []
    index_map: list[int] = []
    prev_space = False
    for i, ch in enumerate(text):
        if ch.isspace():
            if prev_space:
                continue
            chars.append(" ")
            prev_space = True
            index_map.append(i)
        else:
            folded = ch.translate(_PUNCTUATION_FOLD).lower()
            for out in folded:
                chars.append(out)
                index_map.append(i)
            prev_space = False
    return "".join(chars), index_map


# The text/plain export prefixes list items with "* " or "1. ", but those markers
# are paragraph formatting, not text in the doc, so a quote that includes them
# never matches literally.
_LIST_MARKER = re.compile(r"(?m)^[ \t]*(?:[*\-\u2022\u25cf\u25cb\u25a0]|\d{1,3}[.)]|[A-Za-z][.)]|[ivxIVX]{1,5}[.)])[ \t]+")


def locate_range(document: dict, quoted_text: str, occurrence: int = 1):
    """Docs API (startIndex, endIndex) for the Nth occurrence of quoted_text, or
    None when it isn't in the document body. Retries without list markers when
    the quote as given isn't there at all."""
    found = _locate_literal(document, quoted_text, occurrence)
    if found is None:
        unmarked = _LIST_MARKER.sub("", quoted_text)
        if unmarked != quoted_text and _locate_literal(document, quoted_text) is None:
            found = _locate_literal(document, unmarked, occurrence)
    return found


def _locate_literal(document: dict, quoted_text: str, occurrence: int = 1):
    runs = iter_text_runs((document.get("body") or {}).get("content"))
    if not runs:
        return None

    flat = "".join(text for _, text in runs)
    run_offsets: list[int] = []
    position = 0
    for _, text in runs:
        run_offsets.append(position)
        position += len(text)

    norm_flat, norm_map = normalize(flat)
    norm_quote, _ = normalize(quoted_text)
    norm_quote = norm_quote.strip()
    if not norm_quote:
        return None

    found = -1
    for _ in range(max(1, occurrence)):
        found = norm_flat.find(norm_quote, found + 1)
        if found == -1:
            return None

    flat_start = norm_map[found]
    flat_last = norm_map[found + len(norm_quote) - 1]

    def to_doc_index(flat_pos: int, *, after: bool = False) -> int:
        """Docs index of the character at flat_pos, or (after=True) the index
        just past it. The end is computed from the run holding the last matched
        character, not the next run: runs aren't contiguous across inline
        objects, footnote refs, or table cells, so "next run start" can overshoot."""
        i = min(max(bisect.bisect_right(run_offsets, flat_pos) - 1, 0), len(runs) - 1)
        doc_start, text = runs[i]
        local = flat_pos - run_offsets[i] + (1 if after else 0)
        return doc_start + utf16_len(text[:local])

    return to_doc_index(flat_start), to_doc_index(flat_last, after=True)


def preview(text: str, limit: int = 80) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


def locate_span(document: dict, quote: str, through: str, occurrence: int = 1):
    """(range, problem) from the start of quote to the end of the first `through`
    passage that follows it (or just quote's own range when through is empty)."""
    first = locate_range(document, quote, occurrence)
    if first is None:
        return None, (
            "That exact passage isn't in the document"
            if occurrence <= 1
            else f"The document has fewer than {occurrence} occurrences of that passage"
        )
    if not through:
        return first, ""
    nth = 1
    while (last := locate_range(document, through, nth)) is not None:
        if last[0] >= first[0] and last[1] >= first[1]:
            return (first[0], last[1]), ""
        nth += 1
    return None, "The through_text passage doesn't appear after quoted_text in the document"


def shared_container(content: list, start: int, end: int):
    """The content list (body, or one table cell) holding the whole range, or
    None when the range starts or stops partway through a table — Docs rejects
    deletes that cut across cell boundaries."""
    for element in content:
        nested = [
            cell.get("content") or []
            for row in (element.get("table") or {}).get("tableRows") or []
            for cell in row.get("tableCells") or []
        ]
        nested.append((element.get("tableOfContents") or {}).get("content") or [])
        for inner in nested:
            if not inner:
                continue
            low, high = inner[0].get("startIndex", 0), inner[-1].get("endIndex", 0)
            has_start, has_end = low <= start < high, low < end <= high
            if has_start and has_end:
                return shared_container(inner, start, end)
            if has_start or has_end:
                return None
    return content


def _blank_between(paragraph_element: dict, low: int, high: int) -> bool:
    """True when [low, high) of a paragraph holds only whitespace text (an image
    or footnote reference there counts as content)."""
    for item in paragraph_element["paragraph"].get("elements") or []:
        start, end = item.get("startIndex", 0), item.get("endIndex", 0)
        if end <= low or start >= high:
            continue
        if "textRun" not in item:
            return False
        units = item["textRun"].get("content", "").encode("utf-16-le")
        piece = units[2 * max(low - start, 0) : 2 * max(high - start, 0)]
        if piece.decode("utf-16-le", "ignore").strip():
            return False
    return True


def _paragraph_format(element: dict) -> tuple:
    paragraph = element["paragraph"]
    style = {k: v for k, v in (paragraph.get("paragraphStyle") or {}).items() if k != "headingId"}
    bullet = paragraph.get("bullet") or {}
    return style, bullet.get("listId"), bullet.get("nestingLevel", 0)


def widen_to_paragraphs(content: list, start: int, end: int) -> tuple[int, int]:
    """When a deletion covers whole paragraphs, take one newline with it so no
    empty line or bullet is left behind. The newline that closes the body or a
    cell, or sits right before a table, can't be deleted; there the preceding
    newline goes instead, but only if both paragraphs are formatted alike, since
    the two merge."""
    first = last = None
    for i, element in enumerate(content):
        low, high = element.get("startIndex", 0), element.get("endIndex", 0)
        if low <= start < high:
            first = i
        if low < end <= high:
            last = i
    if first is None or last is None:
        return start, end
    head, tail = content[first], content[last]
    if "paragraph" not in head or "paragraph" not in tail:
        return start, end
    head_start, tail_end = head.get("startIndex", 0), tail["endIndex"]
    if not (_blank_between(head, head_start, start) and _blank_between(tail, end, tail_end)):
        return start, end
    if last + 1 < len(content) and "paragraph" in content[last + 1]:
        return head_start, tail_end
    if (
        first > 0
        and "paragraph" in content[first - 1]
        and _paragraph_format(content[first - 1]) == _paragraph_format(tail)
    ):
        return head_start - 1, tail_end - 1
    return start, end


def _strip_redundant_markers(content: list, start: int, new_text: str) -> str:
    """Drop "- " / "1. " line prefixes when the text lands in a paragraph that is
    already a list item; inserted lines inherit the real bullet."""
    lines = [line for line in new_text.splitlines() if line.strip()]
    in_list = any(
        e.get("startIndex", 0) <= start < e.get("endIndex", 0) and (e.get("paragraph") or {}).get("bullet") is not None
        for e in content
    )
    marker = re.compile(r"(?m)^[ \t]*(?:[*\-\u2022]|\d{1,3}[.)])[ \t]+")
    if in_list and lines and all(marker.match(line) for line in lines):
        return marker.sub("", new_text)
    return new_text


def plan_edit(content: list, start: int, end: int, first_char: str, new_text: str) -> list[tuple]:
    """Ordered ("delete", start, end) / ("insert", index, text) steps that replace
    a range. Inserted text takes the style of the character just BEFORE it, so
    the new text goes in right after the passage's first character, which is
    deleted last; delete-then-insert would pick up the preceding text's style
    (a replaced bold word would lose its bold)."""
    if not new_text:
        return [("delete", *widen_to_paragraphs(content, start, end))]
    new_text = _strip_redundant_markers(content, start, new_text)
    inside = start + utf16_len(first_char)
    steps: list[tuple] = []
    if inside < end:
        steps.append(("delete", inside, end))
    steps.append(("insert", inside, new_text))
    steps.append(("delete", start, inside))
    return steps


def char_at(content: list, index: int) -> str:
    """The character at a Docs index (both halves of it, if a surrogate pair)."""
    for run_start, text in iter_text_runs(content):
        if run_start <= index < run_start + utf16_len(text):
            units = text.encode("utf-16-le")[2 * (index - run_start) :]
            return units[:4].decode("utf-16-le", "ignore")[:1]
    return ""


def check_link_url(url: str) -> str:
    """Why a URL can't be used as a hyperlink, or "" when it's fine (or empty,
    which removes a link)."""
    if not url or re.fullmatch(r"(?:https?://[^\s/]\S*|mailto:\S+@\S+)", url, re.IGNORECASE):
        return ""
    return f"'{url}' isn't a complete link — pass the full address starting with https:// (or mailto:). Nothing changed."
