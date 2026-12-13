"""Grade Google Docs submissions in place: read the live doc, then leave
feedback as real Google Docs comments from the instructor's account."""

from __future__ import annotations

import os
import re
from typing import Union

from ..client import canvas_paginated
from ..google_client import (
    GOOGLE_DOCS_API,
    GoogleAPIError,
    GoogleConfigError,
    connected_account_email,
    extract_doc_id,
    google_request,
)
from ..google_oauth_flow import begin_auth, redirect_uri
from ..util import format_date, get_course_id
from .files import _cap_text
from .google_common import COMMENT_FIELDS, explain_google_error
from .google_text import (
    char_at,
    check_link_url,
    iter_text_runs,
    locate_range,
    locate_span,
    plan_edit,
    preview,
    shared_container,
)

GOOGLE_DOC_MIME = "application/vnd.google-apps.document"

async def explain_doc_error(exc: Union[GoogleConfigError, GoogleAPIError], doc_id: str) -> str:
    return await explain_google_error(
        exc,
        f"Google Doc {doc_id}",
        "doesn't have access to this document. Ask the student to share the doc with "
        "that account as Commenter or higher (or set link sharing to 'Anyone "
        "with the link — Commenter'), then try again.",
        "Google Docs API",
    )


async def google_docs_status() -> str:
    """Check whether Google Docs/Slides/Forms access is set up on this server: which
    credentials are present, which Google account is connected, and the next
    setup step if anything is missing. Run this first when a Google Docs or
    Google Slides or Google Forms tool reports a configuration problem."""
    has_client = bool(
        os.environ.get("GOOGLE_OAUTH_CLIENT_ID") and os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET")
    )
    lines = ["Google Docs / Slides / Forms setup:"]
    lines.append(f"- OAuth client (admin-provided): {'configured' if has_client else 'MISSING'}")
    if not has_client:
        lines.append(
            "\nNext step (server admin, one-time): at console.cloud.google.com enable "
            "the Google Drive, Docs, Slides, and Forms APIs, publish the OAuth consent screen, create a 'Web "
            "application' OAuth client with authorized redirect URI "
            f"{redirect_uri() or '<server URL>/oauth/google/callback'}, and set "
            "GOOGLE_OAUTH_CLIENT_ID + GOOGLE_OAUTH_CLIENT_SECRET in the server env."
        )
        return "\n".join(lines)

    email = await connected_account_email()
    if email:
        lines.append(f"- Connected Google account: {email} — doc/slide comments and edits act as this account.")
        lines.append("\nEverything is ready. Use connect_google_docs only to switch accounts.")
    else:
        lines.append("- Connected Google account: NONE (or the stored token stopped working)")
        lines.append(
            "\nNext step (instructor): run the connect_google_docs tool, open the "
            "sign-in link it returns, and approve access with the Google account "
            "that should own the doc comments."
        )
    return "\n".join(lines)


async def connect_google_docs() -> str:
    """Connect (or switch) the Google account used for doc commenting — returns a
    Google sign-in link for the INSTRUCTOR to open in their own browser. Approving
    lands back on this server and activates commenting immediately; the page also
    shows the GOOGLE_OAUTH_REFRESH_TOKEN to store in the server's environment so
    the connection survives restarts. Comments post as whichever account approves,
    so the instructor — not an assistant — should click the link."""
    try:
        url = begin_auth()
    except GoogleConfigError as exc:
        return str(exc)
    return (
        "Have the instructor open this link in their browser and approve access "
        "(valid for 10 minutes, single use):\n\n"
        f"{url}\n\n"
        "The confirmation page activates commenting right away and shows a "
        "GOOGLE_OAUTH_REFRESH_TOKEN value to save in the server's environment "
        "(Railway → Variables) so the connection survives restarts."
    )


_LINK_PATTERN = re.compile(r"https://(?:docs|drive)\.google\.com/\S+")


def _find_doc_links(text: str) -> list[str]:
    """Google Doc/Drive links in a blob of text that carry a usable file ID."""
    links = []
    for raw in _LINK_PATTERN.findall(text or ""):
        url = raw.rstrip(".,;:!?'\")>]")
        try:
            extract_doc_id(url)
        except ValueError:
            continue
        links.append(url)
    return links


async def list_google_doc_links(
    course_identifier: Union[str, int], assignment_id: Union[str, int]
) -> str:
    """Collect every student's Google Doc (or Google Slides) link for an
    assignment where students post their link as a submission comment (also
    catches online_url submissions). One call gives the whole-class roster of
    links plus who hasn't posted one yet — start here when grading Google
    Docs/Slides submissions, then use read_google_doc / comment_on_google_doc
    (or read_google_slides / comment_on_google_slides) per student."""
    course_id = await get_course_id(course_identifier)
    subs = await canvas_paginated(
        f"/courses/{course_id}/assignments/{assignment_id}/submissions",
        {"include[]": ["submission_comments", "user"]},
    )
    if not subs:
        return "No submissions found."

    found: list[str] = []
    missing: list[str] = []
    for s in subs:
        user = s.get("user") or {}
        name = user.get("name", "Unknown")
        if user.get("name") == "Test Student":
            continue
        student_id = s.get("user_id")

        own_links: list[str] = []
        other_links: list[tuple[str, str]] = []  # (url, author_name)
        for c in s.get("submission_comments") or []:
            for url in _find_doc_links(c.get("comment") or ""):
                if c.get("author_id") == student_id:
                    own_links.append(url)
                else:
                    other_links.append((url, c.get("author_name", "?")))
        if s.get("submission_type") == "online_url":
            own_links.extend(_find_doc_links(s.get("url") or ""))

        if own_links:
            # Most recent link wins — students repost after fixing sharing.
            found.append(f"- {name} (user_id={student_id}): {own_links[-1]}")
        elif other_links:
            url, author = other_links[-1]
            found.append(f"- {name} (user_id={student_id}): {url} (posted by {author}, not the student)")
        else:
            n_comments = len(s.get("submission_comments") or [])
            detail = f"{n_comments} comment(s), none with a doc link" if n_comments else "no submission comments"
            missing.append(f"- {name} (user_id={student_id}) — {detail}")

    total = len(found) + len(missing)
    parts = [f"Google Doc links for assignment {assignment_id} ({len(found)} of {total} students):"]
    if found:
        parts.append("\n".join(found))
    if missing:
        parts.append(f"No Google Doc link yet ({len(missing)}):\n" + "\n".join(missing))
    return "\n\n".join(parts)


async def read_google_doc(doc_url: str) -> str:
    """Read the live text of a Google Doc the student submitted (get the URL from
    list_google_doc_links or get_submission_content, or pass a bare Drive file
    ID). Reads the CURRENT
    version of the doc, not a snapshot. Use this before comment_on_google_doc so
    feedback quotes the student's actual wording. Text only — call
    get_google_doc_images to see photos, screenshots, and collages."""
    try:
        doc_id = extract_doc_id(doc_url)
    except ValueError as exc:
        return str(exc)
    try:
        meta = await google_request(
            "GET",
            f"/files/{doc_id}",
            params={"fields": "name,mimeType", "supportsAllDrives": "true"},
        )
        if meta.get("mimeType") != GOOGLE_DOC_MIME:
            return (
                f"'{meta.get('name')}' is not a Google Doc (type: {meta.get('mimeType')}). "
                "Use read_google_slides for a Google Slides deck."
            )
        text = await google_request(
            "GET",
            f"/files/{doc_id}/export",
            params={"mimeType": "text/plain"},
            raw=True,
        )
    except (GoogleConfigError, GoogleAPIError) as exc:
        return await explain_doc_error(exc, doc_id)

    name = meta.get("name", doc_id)
    body = text.lstrip("\ufeff").strip() or "(document is empty)"  # plain-text export starts with a BOM
    return f"Google Doc: {name} (doc_id: {doc_id})\n\n{_cap_text(body, name)}"


async def list_google_doc_comments(doc_url: str) -> str:
    """List the comment threads already on a student's Google Doc (including
    resolved ones and replies). Check this before commenting so feedback doesn't
    duplicate what peer reviewers or the instructor already said."""
    try:
        doc_id = extract_doc_id(doc_url)
    except ValueError as exc:
        return str(exc)
    try:
        result = await google_request(
            "GET",
            f"/files/{doc_id}/comments",
            params={
                "fields": f"comments({COMMENT_FIELDS}),nextPageToken",
                "pageSize": 100,
            },
        )
    except (GoogleConfigError, GoogleAPIError) as exc:
        return await explain_doc_error(exc, doc_id)

    comments = result.get("comments") or []
    if not comments:
        return f"No comments on Google Doc {doc_id}."

    blocks = []
    for c in comments:
        author = (c.get("author") or {}).get("displayName", "?")
        status = " [RESOLVED]" if c.get("resolved") else ""
        quote = (c.get("quotedFileContent") or {}).get("value")
        lines = [f"[{format_date(c.get('createdTime'))}] {author}{status}: {c.get('content', '')}"]
        if quote:
            lines.append(f'  re: "{quote}"')
        for reply in c.get("replies") or []:
            reply_author = (reply.get("author") or {}).get("displayName", "?")
            lines.append(
                f"  ↳ [{format_date(reply.get('createdTime'))}] {reply_author}: {reply.get('content', '')}"
            )
        blocks.append("\n".join(lines))

    note = "\n\n(Showing first 100 comment threads — more exist.)" if result.get("nextPageToken") else ""
    return f"Comments on Google Doc {doc_id}:\n\n" + "\n\n".join(blocks) + note


# --- Anchored comments -------------------------------------------------------
#
# Two APIs, deliberately: the Docs API `insertComment` pins a comment to a text
# range (the margin card points at highlighted text, like a human comment), but
# it is Developer Preview only. Drive's comments.create always works but always
# renders unanchored. Note that Drive's documented `anchor` field is NOT a third
# option: Workspace editors ignore it, and a malformed one makes Docs display
# the comment as "Original content deleted" — so we never send it.


async def _post_anchored_comment(doc_id: str, comment: str, start: int, end: int) -> None:
    """Pin a comment to a text range via the Docs API. Raises GoogleAPIError if
    the account lacks Developer Preview access, or if Docs accepted the batch but
    reports the comment itself didn't save (commentUpdateState)."""
    response = await google_request(
        "POST",
        f"{GOOGLE_DOCS_API}/documents/{doc_id}:batchUpdate",
        json_body={
            "requests": [
                {
                    "insertComment": {
                        "content": comment,
                        "range": {"startIndex": start, "endIndex": end},
                    }
                }
            ]
        },
    )
    # Docs can return 200 yet fail to persist the comment thread; the docs say
    # to check commentUpdateState rather than trust the status code.
    state = (response or {}).get("commentUpdateState")
    if state and state != "ALL_SAVED":
        raise GoogleAPIError(200, f"commentUpdateState={state}", f"{GOOGLE_DOCS_API}/documents/{doc_id}:batchUpdate")


async def comment_on_google_doc(
    doc_url: str, comment: str, quoted_text: str = "", occurrence: int = 1
) -> str:
    """Leave one feedback comment on a student's Google Doc, posted from the
    connected instructor Google account. Pass the exact passage the feedback is
    about as quoted_text: the comment is then pinned to that text in the doc, so
    the student sees it highlighted with the note in the margin. If that passage
    appears more than once, set occurrence to pick which one (2 = second match).
    Anchoring needs Docs API preview access on the connected account; without it
    the comment still posts, just unanchored with the quote shown in the card —
    the reply says which happened. Make one call per piece of feedback; leave
    quoted_text empty only for whole-document comments. Grades still go through
    grade_submission in Canvas — this posts feedback only."""
    try:
        doc_id = extract_doc_id(doc_url)
    except ValueError as exc:
        return str(exc)
    if not comment.strip():
        return "Comment text is empty — nothing posted."

    quote = quoted_text.strip()
    fallback_reason = ""

    if quote:
        try:
            document = await google_request(
                "GET",
                f"{GOOGLE_DOCS_API}/documents/{doc_id}",
                params={"fields": "body"},
            )
            text_range = locate_range(document, quote, occurrence)
        except GoogleConfigError as exc:
            return str(exc)
        except GoogleAPIError as exc:
            document, text_range = None, None
            fallback_reason = f"couldn't read the doc structure to anchor it (HTTP {exc.status_code})"

        if document is not None and text_range is None:
            fallback_reason = (
                "that exact text isn't in the document"
                if occurrence <= 1
                else f"the document has fewer than {occurrence} occurrences of that text"
            )
        elif text_range:
            try:
                await _post_anchored_comment(doc_id, comment, *text_range)
                return (
                    f"Posted anchored comment on doc {doc_id}, pinned to "
                    f'"{quote}":\n{comment}'
                )
            except GoogleConfigError as exc:
                return str(exc)
            except GoogleAPIError as exc:
                if exc.status_code in (403, 404):
                    fallback_reason = "the connected account doesn't have Docs API preview access"
                elif "commentUpdateState" in str(exc):
                    fallback_reason = "Docs accepted the request but failed to save the comment thread"
                else:
                    fallback_reason = f"the Docs API rejected the anchored comment (HTTP {exc.status_code})"

    body: dict = {"content": comment}
    if quote:
        body["quotedFileContent"] = {"mimeType": "text/plain", "value": quote}

    try:
        created = await google_request(
            "POST",
            f"/files/{doc_id}/comments",
            params={"fields": COMMENT_FIELDS},
            json_body=body,
        )
    except (GoogleConfigError, GoogleAPIError) as exc:
        return await explain_doc_error(exc, doc_id)

    author = (created.get("author") or {}).get("displayName", "the connected account")
    quote_note = f'\nre: "{quote}"' if quote else ""
    anchor_note = f"\n(Not anchored to the text — {fallback_reason}.)" if fallback_reason else ""
    return (
        f"Posted comment {created.get('id')} on doc {doc_id} as {author}:"
        f"\n{created.get('content', comment)}{quote_note}{anchor_note}"
    )


# --- Direct edits (Docs API batchUpdate) --------------------------------------
#
# These change the document itself, as the connected account, in one shot —
# the Docs API has no "suggesting" mode, so edits are not tracked changes.
# Feedback on student work should stay in comment_on_google_doc; these are for
# the instructor's own docs, or student docs where an edit is explicitly wanted.

DOCS_BATCH = f"{GOOGLE_DOCS_API}/documents/{{doc_id}}:batchUpdate"


def _doc_has_text(document: dict) -> bool:
    return any(text.strip() for _, text in iter_text_runs((document.get("body") or {}).get("content")))


async def _load_document(doc_id: str) -> dict:
    return await google_request("GET", f"{GOOGLE_DOCS_API}/documents/{doc_id}", params={"fields": "body"})


async def edit_google_doc_text(
    doc_url: str, quoted_text: str, new_text: str, occurrence: int = 1, through_text: str = ""
) -> str:
    """Delete text from a Google Doc, or replace it with new text — a direct edit
    to the live document, made as the connected account (not a suggestion or
    comment). quoted_text is the exact passage (whitespace, smart quotes,
    capitalization, and list markers are matched loosely; set occurrence if it
    repeats). new_text takes the formatting of the passage it replaces; empty
    new_text DELETES the passage, and deleting whole paragraphs or list items
    closes the gap. For a long section, don't quote it all: pass its opening
    words as quoted_text and its closing words as through_text, and everything
    from one to the other (images and tables included) is deleted or replaced.
    Needs Editor access on the doc; undo is only through the doc's version
    history. For feedback on student writing, prefer comment_on_google_doc —
    use this when the instructor wants the text itself changed. Read the doc
    first (read_google_doc) so the quotes are exact."""
    try:
        doc_id = extract_doc_id(doc_url)
    except ValueError as exc:
        return str(exc)
    quote, through = quoted_text.strip(), through_text.strip()
    if not quote:
        return "quoted_text is empty — nothing to replace. Use insert_text_in_google_doc to add text."
    try:
        document = await _load_document(doc_id)
        text_range, problem = locate_span(document, quote, through, occurrence)
        if text_range is None:
            return f"{problem} — nothing changed. Re-read it with read_google_doc and quote the text verbatim."
        start, end = text_range
        content = shared_container((document.get("body") or {}).get("content") or [], start, end)
        if content is None:
            return (
                "That passage crosses table cell boundaries, which Google Docs can't edit in one "
                "step — nothing changed. Edit one cell's text at a time."
            )
        requests = [
            {"insertText": {"location": {"index": step[1]}, "text": step[2]}}
            if step[0] == "insert"
            else {"deleteContentRange": {"range": {"startIndex": step[1], "endIndex": step[2]}}}
            for step in plan_edit(content, start, end, char_at(content, start), new_text)
        ]
        await google_request("POST", DOCS_BATCH.format(doc_id=doc_id), json_body={"requests": requests})
    except (GoogleConfigError, GoogleAPIError) as exc:
        return await explain_doc_error(exc, doc_id)
    passage = f'"{preview(quote)}"' + (f' through "{preview(through)}"' if through else "")
    if new_text:
        return f'Edited doc {doc_id}: replaced {passage} with "{preview(new_text)}".'
    return f"Edited doc {doc_id}: deleted {passage}."


async def insert_text_in_google_doc(
    doc_url: str, text: str, anchor_text: str = "", position: str = "after", occurrence: int = 1
) -> str:
    """Insert text into a live Google Doc as the connected account. With no
    anchor_text the text is appended at the end as a new paragraph (e.g. an
    end-of-paper note or a new section). With anchor_text, the text goes
    immediately after (position="after", default) or before ("before") that
    passage — include a leading/trailing newline in text to start a new
    paragraph. Inserted text takes the formatting of the surrounding text and is
    plain text (no markdown); use link_text_in_google_doc to hyperlink words in it.
    Needs Editor access; this is a direct edit, not a suggestion or comment."""
    try:
        doc_id = extract_doc_id(doc_url)
    except ValueError as exc:
        return str(exc)
    if not text:
        return "text is empty — nothing inserted."
    where = (position or "after").strip().lower()
    if where not in ("after", "before"):
        return "position must be 'after' or 'before'."
    anchor = anchor_text.strip()
    try:
        document = await _load_document(doc_id)
        if anchor:
            text_range = locate_range(document, anchor, occurrence)
            if text_range is None:
                return (
                    "That anchor passage isn't in the document"
                    if occurrence <= 1
                    else f"The document has fewer than {occurrence} occurrences of the anchor"
                ) + " — re-read it with read_google_doc and quote the text verbatim."
            index = text_range[1] if where == "after" else text_range[0]
            request = {"insertText": {"text": text, "location": {"index": index}}}
        else:
            # End of the body: prefix a newline so the addition starts its own
            # paragraph instead of gluing onto the last line.
            body_text = ("\n" + text) if _doc_has_text(document) else text
            request = {"insertText": {"text": body_text, "endOfSegmentLocation": {}}}
        await google_request("POST", DOCS_BATCH.format(doc_id=doc_id), json_body={"requests": [request]})
    except (GoogleConfigError, GoogleAPIError) as exc:
        return await explain_doc_error(exc, doc_id)
    if anchor:
        return f'Inserted "{preview(text)}" {where} "{preview(anchor)}" in doc {doc_id}.'
    return f'Appended "{preview(text)}" to the end of doc {doc_id}.'


async def link_text_in_google_doc(doc_url: str, quoted_text: str, url: str, occurrence: int = 1) -> str:
    """Turn text already in a Google Doc into a clickable hyperlink, as the
    connected account. quoted_text is the exact words to link (matched loosely
    on whitespace, smart quotes, and case; set occurrence if they repeat); url
    is the full address (https://... or mailto:...). Text that is already linked
    is pointed at the new url; an empty url REMOVES the link and keeps the text.
    To add a NEW link, first add its wording with insert_text_in_google_doc or
    edit_google_doc_text, then call this on those words — prefer descriptive
    words over a bare URL. Needs Editor access; direct edit, not a suggestion."""
    try:
        doc_id = extract_doc_id(doc_url)
    except ValueError as exc:
        return str(exc)
    quote, url = quoted_text.strip(), url.strip()
    if not quote:
        return "quoted_text is empty — pass the words in the doc that should be linked."
    if problem := check_link_url(url):
        return problem
    try:
        text_range, problem = locate_span(await _load_document(doc_id), quote, "", occurrence)
        if text_range is None:
            return f"{problem} — nothing changed. Re-read it with read_google_doc and quote the text verbatim."
        request = {
            "updateTextStyle": {
                "range": {"startIndex": text_range[0], "endIndex": text_range[1]},
                # Naming "link" in fields while leaving it unset clears it.
                "textStyle": {"link": {"url": url}} if url else {},
                "fields": "link",
            }
        }
        await google_request("POST", DOCS_BATCH.format(doc_id=doc_id), json_body={"requests": [request]})
    except (GoogleConfigError, GoogleAPIError) as exc:
        return await explain_doc_error(exc, doc_id)
    if url:
        return f'Linked "{preview(quote)}" to {url} in doc {doc_id}.'
    return f'Removed the link from "{preview(quote)}" in doc {doc_id}.'


async def replace_text_in_google_doc(doc_url: str, find: str, replace: str, match_case: bool = True) -> str:
    """Find-and-replace every occurrence of a string across a live Google Doc
    (headers, footers, and footnotes included), as the connected account —
    e.g. fix a recurring misspelling, rename a term, or fill {{placeholders}}
    in a copied template. Formatting is kept. Reports how many occurrences
    changed. Needs Editor access; direct edit, not a suggestion."""
    try:
        doc_id = extract_doc_id(doc_url)
    except ValueError as exc:
        return str(exc)
    if not find:
        return "The find text is empty — nothing replaced."
    request = {
        "replaceAllText": {
            "containsText": {"text": find, "matchCase": bool(match_case)},
            "replaceText": replace,
        }
    }
    try:
        result = await google_request(
            "POST", DOCS_BATCH.format(doc_id=doc_id), json_body={"requests": [request]}
        )
    except (GoogleConfigError, GoogleAPIError) as exc:
        return await explain_doc_error(exc, doc_id)
    replies = (result or {}).get("replies") or [{}]
    count = (replies[0].get("replaceAllText") or {}).get("occurrencesChanged", 0)
    return f"Replaced {count} occurrence(s) of '{find}' with '{replace}' in doc {doc_id}."
