import asyncio

import pytest

from canvas_mcp_lite.tools import courses


@pytest.fixture(autouse=True)
def fake_course_id(monkeypatch):
    async def fake(identifier):
        return 100

    monkeypatch.setattr(courses, "get_course_id", fake)


def _paginated(monkeypatch, expected_path, expected_params, result):
    async def fake(path, params=None, **kw):
        assert path == expected_path
        assert params == expected_params
        return result

    monkeypatch.setattr(courses, "canvas_paginated", fake)


def _request(monkeypatch, expected_path, result, expected_params=None):
    async def fake(method, path, params=None, **kw):
        assert (method, path, params) == ("GET", expected_path, expected_params)
        return result

    monkeypatch.setattr(courses, "canvas_request", fake)


def test_list_courses(monkeypatch):
    _paginated(monkeypatch, "/courses", {"enrollment_state": "active", "include[]": "term"}, [
        {"course_code": "CS101", "name": "Intro", "id": 1, "enrollments": [{"type": "teacher"}]},
        {"course_code": "HIST", "name": "History", "id": 2},
    ])
    out = asyncio.run(courses.list_courses())
    assert "Code: CS101\nName: Intro\nID: 1\nYour role: teacher" in out
    assert "Code: HIST\nName: History\nID: 2\nYour role: unknown" in out


def test_list_courses_empty(monkeypatch):
    _paginated(monkeypatch, "/courses", {"enrollment_state": "active", "include[]": "term"}, [])
    assert asyncio.run(courses.list_courses()) == "No courses found."


def test_get_course_details(monkeypatch):
    _request(monkeypatch, "/courses/100", {
        "course_code": "CS101", "name": "Intro", "id": 100, "start_at": "2026-08-20T00:00:00Z",
        "end_at": None, "time_zone": "America/Chicago", "default_view": "modules",
        "workflow_state": "available"})
    out = asyncio.run(courses.get_course_details("CS101"))
    assert "Start Date: 2026-08-20 00:00 UTC\nEnd Date: N/A\n" in out
    assert "Time Zone: America/Chicago" in out
    assert "Workflow State: available" in out


def test_get_syllabus(monkeypatch):
    _request(monkeypatch, "/courses/100", {"syllabus_body": "<p>Rules</p>"},
             {"include[]": "syllabus_body"})
    assert asyncio.run(courses.get_syllabus(100)) == "<p>Rules</p>"


def test_get_syllabus_empty(monkeypatch):
    _request(monkeypatch, "/courses/100", {"syllabus_body": None}, {"include[]": "syllabus_body"})
    assert asyncio.run(courses.get_syllabus(100)) == "No syllabus body set for this course."


def test_get_front_page(monkeypatch):
    _request(monkeypatch, "/courses/100/front_page", {
        "title": "Home", "updated_at": "2026-09-01T00:00:00Z", "published": True, "body": "<h1>Hi</h1>"})
    out = asyncio.run(courses.get_front_page(100))
    assert out == "Title: Home\nUpdated: 2026-09-01 00:00 UTC\nPublished: True\n\n<h1>Hi</h1>"


def test_list_users(monkeypatch):
    _paginated(monkeypatch, "/courses/100/users",
               {"enrollment_type[]": "ta", "include[]": "enrollments"},
               [{"name": "Ana", "id": 5, "login_id": "ana1"}, {"name": "Ben", "id": 6}])
    out = asyncio.run(courses.list_users(100, "ta"))
    assert out.startswith("2 ta(s):")
    assert "- Ana (ID: 5, login: ana1)" in out
    assert "- Ben (ID: 6, login: N/A)" in out


def test_list_users_empty(monkeypatch):
    _paginated(monkeypatch, "/courses/100/users",
               {"enrollment_type[]": "student", "include[]": "enrollments"}, [])
    assert asyncio.run(courses.list_users(100)) == "No users found with enrollment type 'student'."


def test_list_sections(monkeypatch):
    _paginated(monkeypatch, "/courses/100/sections", {"include[]": "total_students"},
               [{"name": "Sec 1", "id": 1, "total_students": 24}, {"name": "Sec 2", "id": 2}])
    out = asyncio.run(courses.list_sections(100))
    assert "- Sec 1 (ID: 1, 24 students)" in out
    assert "- Sec 2 (ID: 2, N/A students)" in out
