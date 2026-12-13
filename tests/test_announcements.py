import asyncio

import pytest

from canvas_mcp_lite.tools import announcements
from canvas_mcp_lite.client import CanvasAPIError


@pytest.fixture(autouse=True)
def fake_course_id(monkeypatch):
    async def fake(identifier):
        return 100

    monkeypatch.setattr(announcements, "get_course_id", fake)


@pytest.fixture
def recorder(monkeypatch):
    calls = []
    responses = {}

    async def fake_request(method, path, params=None, json_body=None, data=None, **kw):
        calls.append((method, path, json_body))
        value = responses.get(path, {})
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(announcements, "canvas_request", fake_request)
    return calls, responses


def test_create_posts_now_by_default(recorder):
    calls, responses = recorder
    responses["/courses/100/discussion_topics"] = {
        "id": 9, "title": "Welcome", "posted_at": "2026-09-01T12:00:00Z"}
    out = asyncio.run(announcements.create_announcement("CS101", "Welcome", "<p>Hi</p>"))
    assert calls == [("POST", "/courses/100/discussion_topics",
                      {"title": "Welcome", "message": "<p>Hi</p>", "is_announcement": True})]
    assert out == "Created announcement 'Welcome' (ID: 9). Posted: 2026-09-01 12:00 UTC"


def test_create_delayed(recorder):
    calls, responses = recorder
    responses["/courses/100/discussion_topics"] = {
        "id": 9, "title": "Exam", "delayed_post_at": "2099-01-01T08:00:00Z",
        "posted_at": "2026-09-01T12:00:00Z"}
    out = asyncio.run(announcements.create_announcement(
        100, "Exam", "Soon", delayed_post_at="2099-01-01T08:00:00Z"))
    assert calls[0][2]["delayed_post_at"] == "2099-01-01T08:00:00Z"
    assert "Delayed until: 2099-01-01 08:00 UTC (not yet visible to students)" in out


def test_update_sends_only_given_fields(recorder):
    calls, responses = recorder
    responses["/courses/100/discussion_topics/9"] = {"id": 9, "title": "New"}
    out = asyncio.run(announcements.update_announcement(100, 9, title="New"))
    assert calls == [("PUT", "/courses/100/discussion_topics/9", {"title": "New"})]
    assert out.startswith("Updated announcement 'New' (ID: 9).")


def test_update_nothing(recorder):
    calls, _ = recorder
    assert asyncio.run(announcements.update_announcement(100, 9)).startswith("Nothing to update")
    assert calls == []


def test_delete_reads_nested_title(recorder):
    calls, responses = recorder
    responses["/courses/100/discussion_topics/9"] = {"discussion_topic": {"title": "Old"}}
    assert asyncio.run(announcements.delete_announcement(100, 9)) == "Deleted announcement 'Old'."
    assert calls == [("DELETE", "/courses/100/discussion_topics/9", None)]


def test_bulk_delete_reports_partial_failures(recorder):
    calls, responses = recorder
    responses["/courses/100/discussion_topics/1"] = {"title": "A"}
    responses["/courses/100/discussion_topics/2"] = CanvasAPIError(404, "not found", "/x")
    responses["/courses/100/discussion_topics/3"] = {}
    out = asyncio.run(announcements.bulk_delete_announcements(100, "1, 2,,3 "))
    assert [c[1] for c in calls] == [f"/courses/100/discussion_topics/{i}" for i in (1, 2, 3)]
    assert all(c[0] == "DELETE" for c in calls)
    assert out.startswith("Bulk delete of 3 announcement(s):")
    assert "Deleted 'A' (ID 1)" in out
    assert "FAILED to delete ID 2" in out
    assert "Deleted '3' (ID 3)" in out


def test_list_shows_posting_status(monkeypatch):
    async def fake_paginated(path, params=None, **kw):
        assert path == "/courses/100/discussion_topics"
        assert params == {"only_announcements": True}
        return [
            {"id": 1, "title": "Live", "posted_at": "2026-09-01T12:00:00Z"},
            {"id": 2, "title": "Later", "posted_at": "2026-09-01T12:00:00Z",
             "delayed_post_at": "2099-01-01T00:00:00Z"},
            {"id": 3, "title": "Draft"},
        ]

    monkeypatch.setattr(announcements, "canvas_paginated", fake_paginated)
    out = asyncio.run(announcements.list_announcements(100))
    assert "ID: 1\nTitle: Live\nPosted: 2026-09-01 12:00 UTC" in out
    assert "ID: 2\nTitle: Later\nDelayed until: 2099-01-01 00:00 UTC" in out
    assert "ID: 3\nTitle: Draft\nNot posted (draft)" in out


def test_list_empty(monkeypatch):
    async def fake_paginated(path, params=None, **kw):
        return []

    monkeypatch.setattr(announcements, "canvas_paginated", fake_paginated)
    assert asyncio.run(announcements.list_announcements(100)) == "No announcements found."


@pytest.mark.parametrize("fn", [announcements.delete_announcement,
                                announcements.bulk_delete_announcements])
def test_delete_docstrings_warn_irreversible(fn):
    doc = fn.__doc__.lower()
    assert "cannot be undone" in doc or "permanent" in doc
