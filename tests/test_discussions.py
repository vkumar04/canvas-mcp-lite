import asyncio

import pytest

from canvas_mcp_lite.tools import discussions


@pytest.fixture(autouse=True)
def fake_course_id(monkeypatch):
    async def fake(identifier):
        return 100

    monkeypatch.setattr(discussions, "get_course_id", fake)


@pytest.fixture
def recorder(monkeypatch):
    calls = []
    result = {"value": {"id": 1, "title": "T"}}

    async def fake_request(method, path, params=None, json_body=None, data=None, **kw):
        calls.append((method, path, json_body))
        return result["value"]

    monkeypatch.setattr(discussions, "canvas_request", fake_request)
    return calls, result


def test_create_topic_defaults_unpublished(recorder):
    calls, _ = recorder
    asyncio.run(discussions.create_discussion_topic(100, "Week 1", "Discuss"))
    assert calls[0][2]["published"] is False


def test_create_topic_payload(recorder):
    calls, result = recorder
    result["value"] = {"id": 7, "title": "Week 1"}
    out = asyncio.run(discussions.create_discussion_topic(100, "Week 1", "Discuss", published=False))
    assert calls == [("POST", "/courses/100/discussion_topics",
                      {"title": "Week 1", "message": "Discuss", "published": False})]
    assert "is_announcement" not in calls[0][2]
    assert out == "Created discussion topic 'Week 1' (ID: 7)"


def test_post_entry(recorder):
    calls, result = recorder
    result["value"] = {"id": 55}
    out = asyncio.run(discussions.post_discussion_entry(100, 7, "My post"))
    assert calls == [("POST", "/courses/100/discussion_topics/7/entries", {"message": "My post"})]
    assert out == "Posted entry (ID: 55) to topic 7."


def test_reply_to_entry(recorder):
    calls, result = recorder
    result["value"] = {"id": 56}
    out = asyncio.run(discussions.reply_to_discussion_entry(100, 7, 55, "Nice"))
    assert calls == [("POST", "/courses/100/discussion_topics/7/entries/55/replies", {"message": "Nice"})]
    assert out == "Posted reply (ID: 56) to entry 55."


def test_delete_topic(recorder):
    calls, result = recorder
    result["value"] = {}
    assert asyncio.run(discussions.delete_discussion_topic(100, 7)) == "Deleted topic '7'."
    assert calls == [("DELETE", "/courses/100/discussion_topics/7", None)]
    assert "permanent" in discussions.delete_discussion_topic.__doc__.lower()


def test_list_topics_excludes_announcements(monkeypatch):
    async def fake_paginated(path, params=None, **kw):
        assert path == "/courses/100/discussion_topics"
        return [
            {"id": 1, "title": "Week 1", "published": True, "discussion_subentry_count": 4},
            {"id": 2, "title": "News", "is_announcement": True},
            {"id": 3, "title": "Draft"},
        ]

    monkeypatch.setattr(discussions, "canvas_paginated", fake_paginated)
    out = asyncio.run(discussions.list_discussion_topics(100))
    assert "ID: 1\nTitle: Week 1\nPublished: Yes\nReply Count: 4" in out
    assert "ID: 3\nTitle: Draft\nPublished: No\nReply Count: 0" in out
    assert "News" not in out


def test_list_topics_only_announcements(monkeypatch):
    async def fake_paginated(path, params=None, **kw):
        return [{"id": 2, "is_announcement": True}]

    monkeypatch.setattr(discussions, "canvas_paginated", fake_paginated)
    assert asyncio.run(discussions.list_discussion_topics(100)) == "No discussion topics found."


def test_topic_details(monkeypatch):
    async def fake_request(method, path, **kw):
        assert (method, path) == ("GET", "/courses/100/discussion_topics/7")
        return {"title": "Week 1", "published": False, "posted_at": None, "message": "<p>Q</p>"}

    monkeypatch.setattr(discussions, "canvas_request", fake_request)
    out = asyncio.run(discussions.get_discussion_topic_details(100, 7))
    assert out == "Title: Week 1\nPublished: No\nPosted: N/A\n\n<p>Q</p>"


def test_list_entries(monkeypatch):
    async def fake_paginated(path, params=None, **kw):
        assert path == "/courses/100/discussion_topics/7/entries"
        return [{"id": 55, "user_id": 9, "recent_replies": [{}, {}],
                 "created_at": "2026-09-03T10:00:00Z", "message": "First!"},
                {"id": 56, "user_id": 10, "message": "Second"}]

    monkeypatch.setattr(discussions, "canvas_paginated", fake_paginated)
    out = asyncio.run(discussions.list_discussion_entries(100, 7))
    assert "ID: 55 | user_id=9 | 2 recent replies | posted 2026-09-03 10:00 UTC\nFirst!" in out
    assert "ID: 56 | user_id=10 | 0 recent replies | posted N/A\nSecond" in out


def test_list_entries_empty(monkeypatch):
    async def fake_paginated(path, params=None, **kw):
        return []

    monkeypatch.setattr(discussions, "canvas_paginated", fake_paginated)
    assert asyncio.run(discussions.list_discussion_entries(100, 7)) == "No entries found."
