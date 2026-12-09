from __future__ import annotations

from typing import Optional, Union

from ..client import canvas_paginated, canvas_request, truncation_note
from ..util import format_date, get_course_id
from .files import download_and_extract_text


def _availability(a: dict) -> str:
    return f"Available: {format_date(a.get('unlock_at'))} → {format_date(a.get('lock_at'))}"


def _set_date(fields: dict, key: str, value: Optional[str]) -> None:
    """ISO-8601 sets the date; an empty string clears it (Canvas accepts null)."""
    if value is None:
        return
    fields[key] = value.strip() or None


async def list_assignments(course_identifier: Union[str, int]) -> str:
    """List assignments in a course with due dates and points."""
    course_id = await get_course_id(course_identifier)
    assignments = await canvas_paginated(f"/courses/{course_id}/assignments")
    if not assignments:
        return "No assignments found."
    lines = []
    for a in assignments:
        lines.append(
            f"ID: {a.get('id')}\n"
            f"Name: {a.get('name')}\n"
            f"Due: {format_date(a.get('due_at'))}\n"
            f"{_availability(a)}\n"
            f"Points: {a.get('points_possible')}\n"
            f"Published: {'Yes' if a.get('published') else 'No'}"
        )
    return f"Assignments in course {course_id}:\n\n" + "\n\n".join(lines)


async def get_assignment_details(course_identifier: Union[str, int], assignment_id: Union[str, int]) -> str:
    """Get full details for one assignment, including description."""
    course_id = await get_course_id(course_identifier)
    a = await canvas_request("GET", f"/courses/{course_id}/assignments/{assignment_id}")
    return (
        f"Name: {a.get('name')}\n"
        f"ID: {a.get('id')}\n"
        f"Due: {format_date(a.get('due_at'))}\n"
        f"{_availability(a)}\n"
        f"Points: {a.get('points_possible')}\n"
        f"Submission Types: {', '.join(a.get('submission_types', []))}\n"
        f"Published: {'Yes' if a.get('published') else 'No'}\n\n"
        f"Description:\n{a.get('description', '(none)')}"
    )


async def list_submissions(course_identifier: Union[str, int], assignment_id: Union[str, int]) -> str:
    """List submissions for an assignment with grade/submission status. Shows every
    score, including grades hidden from students (flagged HIDDEN — not posted yet)."""
    course_id = await get_course_id(course_identifier)
    subs = await canvas_paginated(
        f"/courses/{course_id}/assignments/{assignment_id}/submissions",
        {"include[]": "user"},
    )
    if not subs:
        return "No submissions found."
    lines = []
    for s in subs:
        user = s.get("user", {}) or {}
        flags = []
        if s.get("missing"):
            flags.append("MISSING")
        if s.get("late"):
            flags.append("LATE")
        if s.get("excused"):
            flags.append("EXCUSED")
        if "posted_at" in s and not s.get("posted_at") and (
            s.get("score") is not None or s.get("grade") or s.get("excused")
        ):
            flags.append("HIDDEN from student")
        flag_str = f" [{', '.join(flags)}]" if flags else ""
        lines.append(
            f"- {user.get('name', 'Unknown')} (user_id={s.get('user_id')}): "
            f"{s.get('workflow_state')}, score={s.get('score')}, "
            f"submitted_at={format_date(s.get('submitted_at'))}{flag_str}"
        )
    return f"Submissions for assignment {assignment_id}:\n\n" + "\n".join(lines)


async def get_submission_content(
    course_identifier: Union[str, int], assignment_id: Union[str, int], user_id: Union[str, int]
) -> str:
    """Pull what a student actually submitted for an assignment — extracts readable text from
    uploaded files (PDF/DOCX/text), or returns the typed text / URL for other submission types.
    Also includes the submission comment thread (students often paste links there).
    Use this before grade_submission or grade_with_rubric so you're grading the real content."""
    course_id = await get_course_id(course_identifier)
    sub = await canvas_request(
        "GET",
        f"/courses/{course_id}/assignments/{assignment_id}/submissions/{user_id}",
        params={"include[]": ["submission_history", "submission_comments"]},
    )

    submission_type = sub.get("submission_type")
    header = (
        f"Student user_id={user_id} | type={submission_type} | "
        f"submitted_at={format_date(sub.get('submitted_at'))} | "
        f"attempt={sub.get('attempt')}\n"
    )
    attempts = [h for h in (sub.get("submission_history") or []) if h.get("submitted_at")]
    if len(attempts) > 1 or (sub.get("attempt") or 0) > 1:
        stamps = ", ".join(format_date(h.get("submitted_at")) for h in attempts) or "timestamps unavailable"
        header += (
            f"NOTE: this student has submitted {sub.get('attempt') or len(attempts)} times "
            f"({stamps}). The content below is the MOST RECENT submission; earlier attempts "
            f"are superseded.\n"
        )

    comments = sub.get("submission_comments", []) or []
    comments_block = ""
    if comments:
        comment_lines = [
            f"[{format_date(c.get('created_at'))}] {c.get('author_name', '?')}: {c.get('comment', '')}"
            for c in comments
        ]
        comments_block = "\n\nSubmission comments:\n" + "\n".join(comment_lines)

    if submission_type is None:
        return header + "\nNothing submitted yet." + comments_block

    if submission_type == "online_text_entry":
        return header + f"\n{sub.get('body', '(empty)')}" + comments_block

    if submission_type == "online_url":
        return header + f"\nSubmitted URL: {sub.get('url')}" + comments_block

    if submission_type == "discussion_topic":
        entries = sub.get("discussion_entries", []) or []
        if not entries:
            return header + "\nNo discussion entries found on this submission." + comments_block
        parts = [header]
        for e in entries:
            parts.append(f"[{format_date(e.get('created_at'))}] {e.get('user_name', '?')}:\n{e.get('message', '')}")
        return "\n\n".join(parts) + comments_block

    if submission_type == "online_upload":
        attachments = sub.get("attachments", []) or []
        if not attachments:
            return header + "\nNo attachments found on this submission." + comments_block
        parts = [header]
        for att in attachments:
            text = await download_and_extract_text(
                att["url"], att.get("content-type", ""), att.get("display_name", att.get("filename", "file"))
            )
            parts.append(text)
        return "\n\n---\n\n".join(parts) + comments_block

    return header + (
        f"\nSubmission type '{submission_type}' isn't supported for content extraction "
        f"(only online_text_entry, online_url, and online_upload are). Raw data: "
        f"{ {k: sub.get(k) for k in ['url', 'media_comment_id', 'body']} }"
    ) + comments_block


async def list_ungraded_submissions(course_identifier: Union[str, int]) -> str:
    """The grading queue: every submitted-but-ungraded submission in a course,
    grouped by assignment. Start here for 'what do I need to grade?'"""
    course_id = await get_course_id(course_identifier)
    assignments = await canvas_paginated(f"/courses/{course_id}/assignments")
    needing = [a for a in assignments if (a.get("needs_grading_count") or 0) > 0]
    if not needing:
        return "Nothing to grade — no assignments have ungraded submissions."

    sections = []
    for a in needing:
        subs = await canvas_paginated(
            f"/courses/{course_id}/assignments/{a['id']}/submissions",
            {"include[]": "user", "workflow_state": "submitted"},
        )
        ungraded = [s for s in subs if s.get("workflow_state") in ("submitted", "pending_review")]
        lines = [
            f"- {(s.get('user') or {}).get('name', 'Unknown')} (user_id={s.get('user_id')}), "
            f"submitted {format_date(s.get('submitted_at'))}"
            f"{' [LATE]' if s.get('late') else ''}"
            f"{' [RESUBMITTED: attempt ' + str(s.get('attempt')) + ']' if (s.get('attempt') or 0) > 1 else ''}"
            for s in ungraded
        ]
        sections.append(
            f"{a.get('name')} (assignment_id={a.get('id')}, due {format_date(a.get('due_at'))}) — "
            f"{len(ungraded)} to grade:\n" + "\n".join(lines)
        )
    return f"Grading queue for course {course_id}:\n\n" + "\n\n".join(sections)


async def list_missing_submissions(course_identifier: Union[str, int]) -> str:
    """List students with missing (past-due, not submitted) work across all assignments
    in a course, grouped by assignment. Use for 'who hasn't turned in X?'"""
    course_id = await get_course_id(course_identifier)
    subs = await canvas_paginated(
        f"/courses/{course_id}/students/submissions",
        {"student_ids[]": "all", "include[]": ["user", "assignment"], "workflow_state": "unsubmitted"},
    )
    missing = [s for s in subs if s.get("missing")]
    if not missing:
        return "No missing submissions." + truncation_note(subs)

    by_assignment: dict[str, list[str]] = {}
    for s in missing:
        a_name = (s.get("assignment") or {}).get("name", f"assignment {s.get('assignment_id')}")
        student = (s.get("user") or {}).get("name", f"user_id={s.get('user_id')}")
        by_assignment.setdefault(a_name, []).append(student)

    sections = [
        f"{name} — {len(students)} missing:\n" + "\n".join(f"- {s}" for s in sorted(students))
        for name, students in by_assignment.items()
    ]
    return (
        f"Missing submissions in course {course_id}:\n\n"
        + "\n\n".join(sections)
        + truncation_note(subs)
    )


async def create_assignment(
    course_identifier: Union[str, int],
    name: str,
    description: str = "",
    points_possible: Optional[float] = None,
    due_at: Optional[str] = None,
    published: bool = False,
    submission_types: Optional[str] = None,
    unlock_at: Optional[str] = None,
    lock_at: Optional[str] = None,
) -> str:
    """Create an assignment. Dates are ISO-8601 (e.g. 2026-10-09T23:59:59-04:00). Defaults to unpublished.
    unlock_at/lock_at set the "Available from"/"Available until" window; the due date must fall inside it.
    submission_types is a comma-separated string, e.g. "online_upload,online_text_entry" or "on_paper"."""
    course_id = await get_course_id(course_identifier)
    fields: dict = {"name": name, "description": description, "published": published}
    if points_possible is not None:
        fields["points_possible"] = points_possible
    _set_date(fields, "due_at", due_at)
    _set_date(fields, "unlock_at", unlock_at)
    _set_date(fields, "lock_at", lock_at)
    if submission_types is not None:
        fields["submission_types"] = [t.strip() for t in submission_types.split(",") if t.strip()]
    a = await canvas_request(
        "POST", f"/courses/{course_id}/assignments", json_body={"assignment": fields}
    )
    return f"Created assignment '{a.get('name')}' (ID: {a.get('id')}, published: {a.get('published')})"


async def update_assignment(
    course_identifier: Union[str, int],
    assignment_id: Union[str, int],
    name: Optional[str] = None,
    description: Optional[str] = None,
    points_possible: Optional[float] = None,
    due_at: Optional[str] = None,
    published: Optional[bool] = None,
    peer_reviews: Optional[bool] = None,
    automatic_peer_reviews: Optional[bool] = None,
    unlock_at: Optional[str] = None,
    lock_at: Optional[str] = None,
) -> str:
    """Update an assignment's name, description, points, dates, published state, and/or peer review settings.
    Dates are ISO-8601. unlock_at/lock_at are the "Available from"/"Available until" window; Canvas rejects a
    due date outside it, so when moving a due date past the current lock_at, pass a later lock_at in the same
    call (or "" to clear it). Check get_assignment_details for the current window.
    peer_reviews=True must be set before assign_peer_review will work on this assignment."""
    course_id = await get_course_id(course_identifier)
    fields: dict = {}
    if name is not None:
        fields["name"] = name
    if description is not None:
        fields["description"] = description
    if points_possible is not None:
        fields["points_possible"] = points_possible
    _set_date(fields, "due_at", due_at)
    _set_date(fields, "unlock_at", unlock_at)
    _set_date(fields, "lock_at", lock_at)
    if published is not None:
        fields["published"] = published
    if peer_reviews is not None:
        fields["peer_reviews"] = peer_reviews
    if automatic_peer_reviews is not None:
        fields["automatic_peer_reviews"] = automatic_peer_reviews
    if not fields:
        return "Nothing to update — provide at least one field."
    a = await canvas_request(
        "PUT",
        f"/courses/{course_id}/assignments/{assignment_id}",
        json_body={"assignment": fields},
    )
    return (
        f"Updated assignment '{a.get('name')}' (due: {format_date(a.get('due_at'))}, "
        f"available {format_date(a.get('unlock_at'))} → {format_date(a.get('lock_at'))}, "
        f"published: {a.get('published')})"
    )


async def delete_assignment(course_identifier: Union[str, int], assignment_id: Union[str, int]) -> str:
    """Permanently delete an assignment and its submissions/grades. This cannot be undone."""
    course_id = await get_course_id(course_identifier)
    a = await canvas_request("DELETE", f"/courses/{course_id}/assignments/{assignment_id}")
    return f"Deleted assignment '{a.get('name', assignment_id)}'."


def _parse_iso(value: Optional[str]):
    from datetime import datetime

    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None
    except ValueError:
        return None


def _parse_ids(student_ids: Union[str, int, list]) -> list[int]:
    if isinstance(student_ids, (list, tuple)):
        raw = student_ids
    else:
        raw = str(student_ids).split(",")
    return [int(str(s).strip()) for s in raw if str(s).strip()]


def _format_override(o: dict, names: dict[int, str]) -> str:
    if o.get("student_ids"):
        who = ", ".join(f"{names.get(s, 'student')} ({s})" for s in o["student_ids"])
    elif o.get("course_section_id"):
        who = f"Section {o['course_section_id']}"
    elif o.get("group_id"):
        who = f"Group {o['group_id']}"
    else:
        who = "(unknown target)"
    return (
        f"Override ID: {o.get('id')}\n"
        f"Title: {o.get('title')}\n"
        f"For: {who}\n"
        f"Due: {format_date(o.get('due_at'))}\n"
        f"Available: {format_date(o.get('unlock_at'))} → {format_date(o.get('lock_at'))}"
    )


async def _student_names(course_id: int) -> dict[int, str]:
    users = await canvas_paginated(f"/courses/{course_id}/users", {"enrollment_type[]": "student"})
    return {u["id"]: u.get("name", "") for u in users if "id" in u}


async def list_assignment_overrides(course_identifier: Union[str, int], assignment_id: Union[str, int]) -> str:
    """List an assignment's date overrides — per-student extensions and section/group dates — next to the
    dates everyone else gets. Works for Classic and New Quizzes too, using the quiz's assignment ID."""
    course_id = await get_course_id(course_identifier)
    a = await canvas_request("GET", f"/courses/{course_id}/assignments/{assignment_id}")
    overrides = await canvas_paginated(f"/courses/{course_id}/assignments/{assignment_id}/overrides")
    header = (
        f"Assignment: {a.get('name')} (ID: {a.get('id')})\n"
        f"Everyone else — Due: {format_date(a.get('due_at'))}, {_availability(a)}"
    )
    if not overrides:
        return header + "\n\nNo overrides — everyone has the dates above."
    names = await _student_names(course_id)
    return header + f"\n\n{len(overrides)} override(s):\n\n" + "\n\n".join(
        _format_override(o, names) for o in overrides
    )


async def set_student_due_date(
    course_identifier: Union[str, int],
    assignment_id: Union[str, int],
    student_ids: Union[str, int, list],
    due_at: Optional[str] = None,
    unlock_at: Optional[str] = None,
    lock_at: Optional[str] = None,
    title: Optional[str] = None,
) -> str:
    """Give one or more students their own dates on an assignment (an extension or early/late window)
    without changing anyone else's — this is a Canvas assignment override. student_ids is a Canvas user ID
    or comma-separated list (look them up with list_users). Dates are ISO-8601; "" clears a date for these
    students (e.g. lock_at="" means they are never locked out). Dates you leave out fall back to the
    assignment's own dates, so if the new due date is after the assignment's "Available until" (lock_at),
    also pass a later lock_at or "" or the student will be locked out before it — the tool refuses that case.
    If these exact students already have an override it is updated in place; a student can only be in one
    per-student override per assignment, so remove_assignment_override first to regroup them.
    For quizzes, use the quiz's assignment ID (shown by list_quizzes / list_new_quizzes)."""
    course_id = await get_course_id(course_identifier)
    ids = _parse_ids(student_ids)
    if not ids:
        return "Provide at least one student ID."
    if due_at is None and unlock_at is None and lock_at is None:
        return "Provide at least one of due_at, unlock_at, lock_at."

    base = f"/courses/{course_id}/assignments/{assignment_id}"
    a = await canvas_request("GET", base)
    effective_lock = lock_at if lock_at is not None else a.get("lock_at")
    due, lock = _parse_iso(due_at), _parse_iso(effective_lock)
    if due and lock and due > lock:
        return (
            f"Not set: the new due date {format_date(due_at)} is after the assignment's "
            f"\"Available until\" {format_date(effective_lock)}, so the student would be locked out first. "
            "Pass a later lock_at (or lock_at=\"\" for no lock) in the same call."
        )

    fields: dict = {"student_ids": ids}
    _set_date(fields, "due_at", due_at)
    _set_date(fields, "unlock_at", unlock_at)
    _set_date(fields, "lock_at", lock_at)
    if title:
        fields["title"] = title

    overrides = await canvas_paginated(f"{base}/overrides")
    wanted = set(ids)
    existing = next((o for o in overrides if set(o.get("student_ids") or []) == wanted), None)
    clashes = [
        o for o in overrides
        if o is not existing and wanted & set(o.get("student_ids") or [])
    ]
    if clashes:
        return (
            "Not set: some of these students already have a different override on this assignment:\n\n"
            + "\n\n".join(_format_override(o, {}) for o in clashes)
            + "\n\nUse remove_assignment_override on it first, then set the dates again."
        )

    if existing:
        o = await canvas_request(
            "PUT", f"{base}/overrides/{existing['id']}", json_body={"assignment_override": fields}
        )
        verb = "Updated"
    else:
        o = await canvas_request("POST", f"{base}/overrides", json_body={"assignment_override": fields})
        verb = "Created"
    names = await _student_names(course_id)
    return f"{verb} override on '{a.get('name')}':\n\n" + _format_override(o, names)


async def remove_assignment_override(
    course_identifier: Union[str, int], assignment_id: Union[str, int], override_id: Union[str, int]
) -> str:
    """Permanently delete one assignment override (get the ID from list_assignment_overrides). The students
    or section it covered go back to the assignment's regular dates. This cannot be undone."""
    course_id = await get_course_id(course_identifier)
    o = await canvas_request(
        "DELETE", f"/courses/{course_id}/assignments/{assignment_id}/overrides/{override_id}"
    )
    return f"Removed override '{o.get('title', override_id)}' — those students now have the assignment's regular dates."
