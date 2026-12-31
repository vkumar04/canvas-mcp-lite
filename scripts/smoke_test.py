"""Live smoke test: run the Google tools (and optionally Canvas reads) against
the real APIs, on throwaway files that are deleted afterward.

Unit tests fake every Google and Canvas response, so they can't tell when an
API changes under us. This script can, and it also reports which fallbacks
fired: anchored comments (a Docs API Developer Preview feature), the
undocumented revision-history endpoints behind get_google_doc_forensics, and
the DocViewer flow behind the peer-review annotation tools.

Usage (from the repo root):
    .venv/bin/python scripts/smoke_test.py                  # Google, creds from .env
    .venv/bin/python scripts/smoke_test.py --from-railway   # Google + Canvas creds from Railway vars (in memory only)
    .venv/bin/python scripts/smoke_test.py --canvas         # also check the Canvas token with read-only calls
    .venv/bin/python scripts/smoke_test.py --canvas --annotations COURSE ASSIGNMENT USER
                                                            # also read one submission's DocViewer annotations

Everything it creates is in the connected Google account's Drive, titled
"zz canvas-mcp smoke test (delete me)", and is deleted in a finally block
(a crashed run can leave one behind; search Drive for that title).
Canvas checks are read-only. Exit status is 1 if any step FAILs.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import traceback
from typing import Any, Awaitable, Callable

TITLE = "zz canvas-mcp smoke test (delete me)"
PUBLIC_IMAGE = "https://www.google.com/images/branding/googlelogo/2x/googlelogo_color_272x92dp.png"
results: list[tuple[str, str, str]] = []  # (status, step, detail)


def record(status: str, step: str, detail: str = "") -> None:
    results.append((status, step, detail))
    line = f"{status:<4} {step}" + (f": {detail}" if detail else "")
    print(line[:300], flush=True)


async def step(name: str, call: Awaitable[Any], expect: str | Callable[[Any], bool], warn_if: str = "") -> Any:
    """Run one tool call; PASS when the reply contains `expect` (or expect(reply)
    is true), WARN when it contains `warn_if` (a fallback fired), FAIL otherwise."""
    try:
        reply = await call
    except Exception as exc:  # a tool should return an error string, never raise
        record("FAIL", name, f"raised {exc.__class__.__name__}: {exc}")
        return None
    text = reply if isinstance(reply, str) else " ".join(r for r in reply if isinstance(r, str))
    if warn_if and warn_if in text:
        record("WARN", name, text.splitlines()[-1])
    elif (expect(reply) if callable(expect) else expect in text):
        record("PASS", name)
    else:
        record("FAIL", name, " / ".join(text.splitlines()[:3]))
    return reply


def load_railway_env() -> None:
    """Use the deployed server's credentials, in this process's memory only.
    Must run before canvas_mcp_lite is imported (client.py reads the env then)."""
    raw = subprocess.run(["railway", "variables", "--json"], capture_output=True, text=True, check=True).stdout
    variables = json.loads(raw)
    for key in ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "GOOGLE_OAUTH_REFRESH_TOKEN",
                "CANVAS_API_URL", "CANVAS_API_TOKEN"):
        os.environ[key] = variables[key]


async def smoke_doc(gr, docs_api, created: list[str]) -> None:
    from canvas_mcp_lite.tools import google_doc_forensics, google_doc_images, google_docs

    doc = await gr("POST", f"{docs_api}/documents", json_body={"title": TITLE})
    doc_id = doc["documentId"]
    created.append(doc_id)
    body = "Smoke Heading\nThe thesis is weak here.\n\nSee the course syllabus for details.\nDrop this part. Through here.\n"
    await gr("POST", f"{docs_api}/documents/{doc_id}:batchUpdate", json_body={"requests": [
        {"insertText": {"location": {"index": 1}, "text": body}},
        {"updateParagraphStyle": {"range": {"startIndex": 1, "endIndex": 14},
                                  "paragraphStyle": {"namedStyleType": "HEADING_1"}, "fields": "namedStyleType"}},
        {"insertInlineImage": {"location": {"index": 40}, "uri": PUBLIC_IMAGE}},
    ]})

    await step("docs: read_google_doc", google_docs.read_google_doc(doc_id), "The thesis is weak here.")
    await step(
        "docs: get_google_doc_images",
        google_doc_images.get_google_doc_images(doc_id),
        lambda r: isinstance(r, list) and any(not isinstance(b, str) for b in r) and "Smoke Heading" in r[1],
    )
    await step(
        "docs: comment_on_google_doc (anchored)",
        google_docs.comment_on_google_doc(doc_id, "Smoke-test comment.", quoted_text="thesis is weak"),
        "Posted",
        warn_if="Not anchored to the text",
    )
    await step("docs: list_google_doc_comments", google_docs.list_google_doc_comments(doc_id), "Smoke-test comment.")
    await step("docs: edit_google_doc_text (replace)",
               google_docs.edit_google_doc_text(doc_id, "weak", "strong"), "replaced")
    await step("docs: edit_google_doc_text (delete through)",
               google_docs.edit_google_doc_text(doc_id, "Drop this part.", "", through_text="Through here."), "deleted")
    await step("docs: insert_text_in_google_doc", google_docs.insert_text_in_google_doc(doc_id, "Appended line."),
               "Appended")
    await step("docs: link_text_in_google_doc",
               google_docs.link_text_in_google_doc(doc_id, "course syllabus", "https://example.edu/syllabus"), "Linked")
    await step("docs: replace_text_in_google_doc",
               google_docs.replace_text_in_google_doc(doc_id, "Appended", "Added"), "Replaced 1 occurrence")

    final = await gr("GET", f"{docs_api}/documents/{doc_id}")
    runs = [
        el["textRun"]
        for item in final["body"]["content"]
        for el in (item.get("paragraph") or {}).get("elements", [])
        if "textRun" in el
    ]
    text = "".join(r["content"] for r in runs)
    linked = [r["content"] for r in runs if (r.get("textStyle") or {}).get("link", {}).get("url")]
    expected = "The thesis is strong here." in text and "Drop this" not in text and "Added line." in text
    record("PASS" if expected and linked == ["course syllabus"] else "FAIL", "docs: final document state",
           "" if expected else repr(text[:200]))

    await step(
        "docs: get_google_doc_forensics (undocumented endpoints)",
        google_doc_forensics.get_google_doc_forensics(doc_id),
        "Revision",
        warn_if="coarse only",
    )


async def smoke_slides(gr, slides_api, created: list[str]) -> None:
    from canvas_mcp_lite.tools import google_slides as gs
    from canvas_mcp_lite.tools import google_slides_color as gc

    spec = [{"title": "Smoke deck", "layout": "title"},
            {"title": "Claims", "body": "- Arguable claim\n- Specific claim", "notes": "Say hi"}]
    reply = await step("slides: create_google_slides", gs.create_google_slides(TITLE, json.dumps(spec)), "Created")
    match = re.search(r"/presentation/d/([\w-]+)", reply or "")
    if not match:
        record("FAIL", "slides: deck id", "no link in reply; skipping the rest")
        return
    pid = match.group(1)
    created.append(pid)

    deck = await gr("GET", f"{slides_api}/presentations/{pid}")
    slide = deck["slides"][1]
    shapes = {e.get("shape", {}).get("placeholder", {}).get("type"): e["objectId"] for e in slide["pageElements"]}
    title_id, body_id = shapes.get("TITLE"), shapes.get("BODY")

    await step("slides: read_google_slides", gs.read_google_slides(pid), "Arguable claim")
    await step("slides: update_google_slide_text", gs.update_google_slide_text(pid, title_id, "Claims, revised"),
               "Updated text")
    await step("slides: edit_google_slide_text", gs.edit_google_slide_text(pid, body_id, "Arguable", "Debatable"),
               "replaced")
    await step("slides: link_text_in_google_slides",
               gs.link_text_in_google_slides(pid, body_id, "Specific claim", "https://example.edu"), "Linked")
    sid = slide["objectId"]
    await step("slides: set_google_slides_text_color", gc.set_google_slides_text_color(pid, title_id, "#FFFF00"), "Set text")
    await step("slides: set_google_slides_text_color (words)",
               gc.set_google_slides_text_color(pid, body_id, "ACCENT1", "Debatable"), "Set text")
    await step("slides: set_google_slides_fill_color",
               gc.set_google_slides_fill_color(pid, f"{sid},{body_id}", "#112233"), "Set fill")
    await step("slides: get_google_slides_colors", gc.get_google_slides_colors(pid, sid), "background: #112233")
    await step("slides: colors read back", gc.get_google_slides_colors(pid, sid), "text #FFFF00")
    await step("slides: box fill reads back", gc.get_google_slides_colors(pid, sid), f"id={body_id}] fill: #112233")
    await step("slides: clear fill", gc.set_google_slides_fill_color(pid, f"{sid},{body_id}", "none"), "Set fill")
    await step("slides: reset text color", gc.set_google_slides_text_color(pid, title_id, "default"), "Set text")
    await step("slides: box fill cleared", gc.get_google_slides_colors(pid, sid), f"id={body_id}] fill: none")
    await step("slides: background cleared", gc.get_google_slides_colors(pid, sid), "background: #FFFFFF")
    await step("slides: text color reset", gc.get_google_slides_colors(pid, sid), "[inherited]")
    await step("slides: replace_text_in_google_slides", gs.replace_text_in_google_slides(pid, "Debatable", "Contestable"),
               "Replaced 1 occurrence")
    await step("slides: update_google_slide_notes", gs.update_google_slide_notes(pid, slide["objectId"], "New notes"),
               "Updated speaker notes")
    added = await step("slides: add_google_slide", gs.add_google_slide(pid, "Extra", "Body text", notes="n"),
                       "Added slide")
    new_id = re.search(r"slide_id: ([\w-]+)", added or "")
    if new_id:
        await step("slides: move_google_slide", gs.move_google_slide(pid, new_id.group(1), 1), "Moved")
        dup = await step("slides: duplicate_google_slide", gs.duplicate_google_slide(pid, new_id.group(1)), "Duplicated")
        dup_id = re.search(r"new slide_id ([\w-]+)", dup or "")
        if dup_id:
            await step("slides: delete_google_slide", gs.delete_google_slide(pid, dup_id.group(1)), "Deleted slide")
    await step("slides: delete_google_slide_element", gs.delete_google_slide_element(pid, title_id), "Deleted from deck")
    await step("slides: comment_on_google_slides", gs.comment_on_google_slides(pid, "Smoke-test deck comment."), "Posted")
    await step("slides: list_google_slides_comments", gs.list_google_slides_comments(pid), "Smoke-test deck comment.")

    deck = await gr("GET", f"{slides_api}/presentations/{pid}")
    body = next(e for s in deck["slides"] for e in s.get("pageElements", []) if e["objectId"] == body_id)
    runs = [t["textRun"] for t in body["shape"]["text"]["textElements"] if "textRun" in t]
    text = "".join(r["content"] for r in runs)
    linked = [r["content"] for r in runs if (r.get("style") or {}).get("link", {}).get("url")]
    ok = "Contestable claim" in text and linked == ["Specific claim"]
    record("PASS" if ok else "FAIL", "slides: final deck state", "" if ok else repr((text, linked)))


async def smoke_form(created: list[str]) -> None:
    from canvas_mcp_lite.tools import google_forms as gf

    questions = [
        {"type": "multiple_choice", "title": "Pick B", "options": ["A", "B"], "points": 1, "correct": ["B"]},
        {"type": "short_answer", "title": "Say yes", "points": 1, "correct": ["yes"]},
    ]
    reply = await step("forms: create_google_form (quiz)",
                       gf.create_google_form(TITLE, "Smoke test", json.dumps(questions), is_quiz=True), "Created")
    match = re.search(r"form_id: ([\w-]+)", reply or "")
    if not match:
        record("FAIL", "forms: form id", "no form_id in reply; skipping the rest")
        return
    form_id = match.group(1)
    created.append(form_id)
    item_ids = re.findall(r"item_id ([\w-]+)", reply)

    await step("forms: read_google_form", gf.read_google_form(form_id), "Pick B")
    await step("forms: add_google_form_questions",
               gf.add_google_form_questions(form_id, json.dumps([{"type": "paragraph", "title": "Reflect"}])), "Added 1")
    if item_ids:
        await step("forms: update_google_form_question",
                   gf.update_google_form_question(form_id, item_ids[0], json.dumps({"points": 3})), "Updated item")
        await step("forms: delete_google_form_question", gf.delete_google_form_question(form_id, item_ids[1]),
                   "Deleted item")
    await step("forms: update_google_form (unpublish)", gf.update_google_form(form_id, published=False), "Updated form")
    await step("forms: list_google_form_responses", gf.list_google_form_responses(form_id), "No responses yet")


async def smoke_canvas(annotations: list[str] | None) -> None:
    from canvas_mcp_lite.client import CanvasAPIError, canvas_request
    from canvas_mcp_lite.tools import courses, peer_review

    try:
        me = await canvas_request("GET", "/users/self")
        record("PASS", "canvas: token works", f"acting as {me.get('name')}")
    except CanvasAPIError as exc:
        hint = " (refresh CANVAS_API_TOKEN)" if exc.status_code == 401 else ""
        record("FAIL", "canvas: token works", f"HTTP {exc.status_code}{hint}")
        return
    except RuntimeError as exc:
        record("FAIL", "canvas: token works", str(exc))
        return
    await step("canvas: list_courses", courses.list_courses(), "ID:")
    if annotations:
        course, assignment, user = annotations
        await step(
            "canvas: get_submission_annotations (DocViewer flow)",
            peer_review.get_submission_annotations(course, assignment, user, reviewers_only=False),
            lambda r: "Couldn't read DocViewer annotations" not in r,
        )


class _SkipGoogle(Exception):
    pass


async def main(args: argparse.Namespace) -> int:
    if args.from_railway:
        load_railway_env()
    from canvas_mcp_lite.google_client import GOOGLE_DOCS_API, GOOGLE_SLIDES_API, google_request

    created: list[str] = []
    if args.canvas_only:
        args.canvas = True
    try:
        if args.canvas_only:
            raise _SkipGoogle
        for name, run in (("docs", smoke_doc(google_request, GOOGLE_DOCS_API, created)),
                          ("slides", smoke_slides(google_request, GOOGLE_SLIDES_API, created)),
                          ("forms", smoke_form(created))):
            try:
                await run
            except Exception as exc:
                record("FAIL", f"{name}: setup", f"{exc.__class__.__name__}: {exc}")
                traceback.print_exc()
    except _SkipGoogle:
        pass
    finally:
        for file_id in created:
            try:
                await google_request("DELETE", f"/files/{file_id}")
            except Exception as exc:
                record("FAIL", "cleanup", f"couldn't delete {file_id} ({exc}); delete it from Drive by hand")
        print(f"\nDeleted {len(created)} throwaway file(s).")

    if args.canvas:
        await smoke_canvas(args.annotations)

    counts = {s: sum(1 for r in results if r[0] == s) for s in ("PASS", "WARN", "FAIL")}
    print(f"\n{counts['PASS']} passed, {counts['WARN']} warnings, {counts['FAIL']} failed")
    for status, name, detail in results:
        if status != "PASS":
            print(f"  {status} {name}: {detail}")
    return 1 if counts["FAIL"] else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--from-railway", action="store_true", help="read Google and Canvas credentials from `railway variables`")
    parser.add_argument("--canvas-only", action="store_true", help="skip the Google steps")
    parser.add_argument("--canvas", action="store_true", help="also run read-only Canvas checks")
    parser.add_argument("--annotations", nargs=3, metavar=("COURSE", "ASSIGNMENT", "USER"),
                        help="with --canvas: read this submission's DocViewer annotations")
    sys.exit(asyncio.run(main(parser.parse_args())))
