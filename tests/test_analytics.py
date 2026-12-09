import asyncio

import pytest

from canvas_mcp_lite.client import CanvasAPIError
from canvas_mcp_lite.tools import analytics


@pytest.fixture(autouse=True)
def fake_course_id(monkeypatch):
    async def fake(identifier):
        return 100

    monkeypatch.setattr(analytics, "get_course_id", fake)


def _assignment(aid, name, due, points=10, published=True):
    return {"id": aid, "name": name, "due_at": due, "points_possible": points, "published": published}


SUBS = [
    {"assignment_id": 3, "assignment": _assignment(3, "Draft 2", "2026-09-10T04:00:00Z"),
     "workflow_state": "graded", "score": 0, "missing": True, "submitted_at": None},
    {"assignment_id": 1, "assignment": _assignment(1, "Draft 1", "2026-09-01T04:00:00Z"),
     "workflow_state": "graded", "score": 8.5, "late": True, "submitted_at": "2026-09-02T01:00:00Z",
     "graded_at": "2026-09-03T01:00:00Z", "attempt": 2},
    {"assignment_id": 2, "assignment": _assignment(2, "Reading Quiz", "2026-09-05T04:00:00Z"),
     "workflow_state": "submitted", "score": None, "submitted_at": "2026-09-05T01:00:00Z"},
    {"assignment_id": 4, "assignment": _assignment(4, "Final", "2099-12-01T04:00:00Z"),
     "workflow_state": "unsubmitted", "score": None},
    {"assignment_id": 5, "assignment": _assignment(5, "Secret", "2026-09-08T04:00:00Z", published=False),
     "workflow_state": "unsubmitted", "score": None},
    {"assignment_id": 6, "assignment": _assignment(6, "Peer Review", "2026-09-07T04:00:00Z"),
     "workflow_state": "unsubmitted", "score": None, "excused": True},
    {"assignment_id": 7, "assignment": _assignment(7, "Journal 1", "2026-09-03T04:00:00Z"),
     "workflow_state": "unsubmitted", "score": None, "missing": True},
]

ENROLLMENT = {
    "user": {"name": "Sam Student"},
    "grades": {"current_grade": "C", "current_score": 72.5, "final_grade": "F", "final_score": 41.0},
    "last_activity_at": "2026-09-11T14:00:00Z",
    "total_activity_time": 7200,
    "enrollment_state": "active",
}


def _install(monkeypatch, other_enrollments=None, enrollment_error=None, courses_error=None):
    """other_enrollments: {course_id: enrollment dict | None | CanvasAPIError}."""
    other_enrollments = other_enrollments or {}

    async def fake_paginated(path, params=None, max_pages=20):
        if path.endswith("/students/submissions"):
            assert params["student_ids[]"] == "42"
            return list(SUBS)
        if path == "/courses/100/enrollments":
            if enrollment_error:
                raise enrollment_error
            assert params["user_id"] == "42"
            return [ENROLLMENT]
        if path == "/courses":
            if courses_error:
                raise courses_error
            assert params["enrollment_type"] == "teacher"
            return [{"id": 100, "course_code": "THIS"}] + [
                {"id": cid, "course_code": f"ENGL-{cid}", "name": "Writing"} for cid in other_enrollments
            ]
        if path.startswith("/courses/") and path.endswith("/enrollments"):
            cid = int(path.split("/")[2])
            assert params["user_id"] == "42"
            val = other_enrollments[cid]
            if isinstance(val, Exception):
                raise val
            return [val] if val else []
        raise AssertionError(path)

    async def fake_request(method, path, params=None, json_body=None, data=None):
        raise AssertionError("no single requests expected")

    monkeypatch.setattr(analytics, "canvas_paginated", fake_paginated)
    monkeypatch.setattr(analytics, "canvas_request", fake_request)


def test_student_grades_report(monkeypatch):
    _install(monkeypatch)
    out = asyncio.run(analytics.get_student_grades(100, 42))
    assert out.startswith("Grade record for Sam Student (user_id 42) in course 100")
    assert "Current grade: C (72.5%)" in out and "Final if missing work stays zero: F (41%)" in out
    assert "Total activity time: 2.0 h" in out
    # summary counts
    assert "6 published assignments: 1 graded above zero, 1 zero(s), 1 submitted awaiting grade, 1 missing, 1 excused, 1 not yet due" in out
    assert "1 unpublished assignment(s) hidden" in out
    # per-row statuses
    assert "- Draft 1 (due 2026-09-01 04:00 UTC): 8.5/10 (late) [submitted 2026-09-02 01:00 UTC; graded 2026-09-03 01:00 UTC; 2 attempts]" in out
    assert "- Draft 2 (due 2026-09-10 04:00 UTC): 0/10 — marked missing" in out
    assert "- Reading Quiz (due 2026-09-05 04:00 UTC): submitted, not yet graded" in out
    assert "- Journal 1 (due 2026-09-03 04:00 UTC): MISSING" in out
    assert "- Peer Review (due 2026-09-07 04:00 UTC): excused" in out
    assert "- Final (due 2099-12-01 04:00 UTC): not yet due" in out
    assert "Secret" not in out
    # due-date order
    assert out.index("- Draft 1") < out.index("- Journal 1") < out.index("- Reading Quiz") < out.index("- Draft 2") < out.index("- Final (due")
    assert "Other courses" not in out


def test_other_courses_listed_and_current_course_skipped(monkeypatch):
    _install(monkeypatch, other_enrollments={
        200: {"grades": {"current_grade": "B", "current_score": 85, "final_score": 80},
              "last_activity_at": "2026-09-12T10:00:00Z", "enrollment_state": "active"},
        300: None,  # taught by me, student not enrolled
        400: CanvasAPIError(403, "nope", "/courses/400/enrollments"),  # lookup refused -> skipped
    })
    out = asyncio.run(analytics.get_student_grades(100, 42, include_other_courses=True))
    assert "Other courses you teach" in out
    assert "- ENGL-200 Writing (id 200): current B (85%), final-if-zeros 80%, last activity 2026-09-12 10:00 UTC, enrollment active" in out
    assert "(id 300)" not in out and "(id 400)" not in out
    assert "(id 100)" not in out


def test_other_courses_none_found(monkeypatch):
    _install(monkeypatch, other_enrollments={200: None})
    out = asyncio.run(analytics.get_student_grades(100, 42, include_other_courses=True))
    assert out.rstrip().endswith("- none")


def test_other_courses_listing_failure_is_reported_not_raised(monkeypatch):
    _install(monkeypatch, courses_error=CanvasAPIError(401, "unauthorized", "/courses"))
    out = asyncio.run(analytics.get_student_grades(100, 42, include_other_courses=True))
    assert "unavailable (could not list your courses: 401)" in out
    assert "Grade record for Sam Student" in out


def test_enrollment_lookup_failure_still_lists_assignments(monkeypatch):
    _install(monkeypatch, enrollment_error=CanvasAPIError(500, "boom", "/courses/100/enrollments"))
    out = asyncio.run(analytics.get_student_grades(100, 42))
    assert "Grade record for user 42" in out
    assert "enrollment lookup failed: 500" in out
    assert "- Draft 1 (due" in out


def test_pts_formatting():
    assert analytics._pts(10.0) == "10"
    assert analytics._pts(8.5) == "8.5"
    assert analytics._pts(None) == "?"
    assert analytics._pts("A") == "A"


# --- hidden (unposted) grades -------------------------------------------------

def test_student_grades_flags_hidden_grades(monkeypatch):
    hidden_sub = dict(SUBS[1], posted_at=None)
    posted_sub = dict(SUBS[0], posted_at="2026-09-11T00:00:00Z")
    enrollment = dict(ENROLLMENT, grades=dict(
        ENROLLMENT["grades"], unposted_current_grade="B", unposted_current_score=81.0,
        unposted_final_grade="D", unposted_final_score=60.0))

    async def fake_paginated(path, params=None, max_pages=20):
        if path.endswith("/students/submissions"):
            return [hidden_sub, posted_sub, SUBS[3]]
        if path == "/courses/100/enrollments":
            return [enrollment]
        raise AssertionError(path)

    monkeypatch.setattr(analytics, "canvas_paginated", fake_paginated)
    out = asyncio.run(analytics.get_student_grades(100, 42))
    assert "Including grades hidden from the student: current B (81%) | final D (60%)" in out
    draft1 = next(l for l in out.splitlines() if l.startswith("- Draft 1"))
    assert "HIDDEN from student" in draft1
    draft2 = next(l for l in out.splitlines() if l.startswith("- Draft 2"))
    assert "HIDDEN" not in draft2
    assert "1 grade(s) hidden from the student" in out


def test_student_grades_omits_unposted_line_when_equal(monkeypatch):
    enrollment = dict(ENROLLMENT, grades=dict(
        ENROLLMENT["grades"], unposted_current_grade="C", unposted_current_score=72.5,
        unposted_final_grade="F", unposted_final_score=41.0))

    async def fake_paginated(path, params=None, max_pages=20):
        if path.endswith("/students/submissions"):
            return []
        return [enrollment]

    monkeypatch.setattr(analytics, "canvas_paginated", fake_paginated)
    out = asyncio.run(analytics.get_student_grades(100, 42))
    assert "hidden from the student" not in out


def _gradebook_install(monkeypatch):
    enrollments = [
        {"user_id": 1, "user": {"name": "Ann Able", "sortable_name": "Able, Ann"},
         "grades": {"current_grade": "A", "current_score": 95.0,
                    "unposted_current_grade": "B", "unposted_current_score": 85.0}},
        {"user_id": 2, "user": {"name": "Bo Cole", "sortable_name": "Cole, Bo"},
         "grades": {"current_grade": "B", "current_score": 88.0,
                    "unposted_current_grade": "B", "unposted_current_score": 88.0}},
        {"user_id": 1, "user": {"name": "Ann Able", "sortable_name": "Able, Ann"}, "grades": {}},
    ]
    assignments = [
        {"id": 10, "name": "Essay", "due_at": "2026-10-01T00:00:00Z", "points_possible": 20,
         "published": True, "post_manually": True},
        {"id": 11, "name": "Quiz", "due_at": "2026-09-01T00:00:00Z", "points_possible": 10, "published": True},
        {"id": 12, "name": "Draft", "due_at": None, "points_possible": 5, "published": False},
    ]
    subs = [
        {"assignment_id": 10, "user_id": 1, "score": 14, "workflow_state": "graded", "posted_at": None},
        {"assignment_id": 10, "user_id": 2, "score": None, "workflow_state": "submitted",
         "submitted_at": "2026-09-30T00:00:00Z", "posted_at": None},
        {"assignment_id": 11, "user_id": 1, "score": 10, "workflow_state": "graded",
         "posted_at": "2026-09-02T00:00:00Z"},
        {"assignment_id": 11, "user_id": 2, "score": None, "missing": True, "posted_at": None},
        {"assignment_id": 12, "user_id": 1, "score": 4, "posted_at": None},
        {"assignment_id": 11, "user_id": 99, "score": 3, "posted_at": None},  # not an active student
    ]

    async def fake_paginated(path, params=None, max_pages=20):
        if path == "/courses/100/enrollments":
            assert params["type[]"] == "StudentEnrollment"
            return enrollments
        if path == "/courses/100/assignments":
            return assignments
        if path == "/courses/100/students/submissions":
            assert params["student_ids[]"] == "all"
            return subs
        raise AssertionError(path)

    monkeypatch.setattr(analytics, "canvas_paginated", fake_paginated)


def test_gradebook_shows_hidden_grades(monkeypatch):
    _gradebook_install(monkeypatch)
    out = asyncio.run(analytics.get_gradebook(100))
    assert "2 active student(s), 2 published assignment(s). 1 grade(s) hidden" in out
    assert "- Essay (id 10): 1 hidden of 1 graded — manual post policy" in out
    lines = out.splitlines()
    ann = lines.index("Ann Able (user_id 1): student sees A (95%) | with hidden grades B (85%)")
    assert lines[ann + 1] == "  Quiz: 10/10; Essay: 14/20*"
    bo = lines.index("Bo Cole (user_id 2): student sees B (88%) | with hidden grades B (88%)")
    assert lines[bo + 1] == "  Quiz: missing; Essay: ungraded"
    assert ann < bo
    assert "Draft" not in out


def test_gradebook_hidden_only_and_unpublished(monkeypatch):
    _gradebook_install(monkeypatch)
    out = asyncio.run(analytics.get_gradebook(100, hidden_only=True, include_unpublished=True))
    assert "Ann Able" in out and "Bo Cole" not in out
    ann_line = out.splitlines()[out.splitlines().index(next(l for l in out.splitlines() if l.startswith("Ann Able"))) + 1]
    assert ann_line == "  Essay: 14/20*; Draft: 4/5*"


def test_gradebook_hidden_only_none(monkeypatch):
    async def fake_paginated(path, params=None, max_pages=20):
        if path.endswith("/enrollments"):
            return [{"user_id": 1, "user": {"name": "A"}, "grades": {}}]
        if path.endswith("/assignments"):
            return [{"id": 1, "name": "Q", "points_possible": 1, "published": True}]
        return [{"assignment_id": 1, "user_id": 1, "score": 1, "posted_at": "2026-01-01T00:00:00Z"}]

    monkeypatch.setattr(analytics, "canvas_paginated", fake_paginated)
    out = asyncio.run(analytics.get_gradebook(100, hidden_only=True))
    assert "No hidden grades" in out
