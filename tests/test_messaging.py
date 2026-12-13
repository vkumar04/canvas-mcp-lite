import asyncio

import pytest

from canvas_mcp_lite import util
from canvas_mcp_lite.tools import messaging


@pytest.fixture
def recorder(monkeypatch):
    calls = []
    response = {"value": [{"id": 1}]}

    async def fake_request(method, path, params=None, json_body=None, data=None, **kw):
        calls.append({"method": method, "path": path, "params": params, "json": json_body})
        return response["value"]

    monkeypatch.setattr(messaging, "canvas_request", fake_request)

    async def fake_course_id(identifier):
        assert identifier == "CS101"
        return 100

    # send_message imports get_course_id lazily from util, so patch it there.
    monkeypatch.setattr(util, "get_course_id", fake_course_id)
    return calls, response


def test_send_message_individual_payload(recorder):
    calls, response = recorder
    response["value"] = [{"id": 1}, {"id": 2}]
    out = asyncio.run(messaging.send_message(" 11, 12 ,,", "Hi there"))
    assert calls == [{"method": "POST", "path": "/conversations", "params": None, "json": {
        "recipients": ["11", "12"], "body": "Hi there", "group_conversation": False}}]
    assert out == "Sent message to 2 recipient(s), created 2 conversation(s)."


def test_send_message_group_with_subject_and_course(recorder):
    calls, response = recorder
    response["value"] = {"id": 5}
    out = asyncio.run(messaging.send_message(
        "11,12", "Team update", subject="Project", course_identifier="CS101", group_conversation=True))
    assert calls[0]["json"] == {
        "recipients": ["11", "12"], "body": "Team update", "group_conversation": True,
        "subject": "Project", "context_code": "course_100"}
    assert "created 1 conversation(s)" in out


def test_send_message_requires_recipients(recorder):
    calls, _ = recorder
    assert asyncio.run(messaging.send_message(" , ", "Hi")) == "No recipients provided."
    assert calls == []


def test_list_conversations_formatting(monkeypatch):
    async def fake_paginated(path, params=None, **kw):
        assert (path, params) == ("/conversations", {"scope": "unread"})
        return [{
            "id": 3, "subject": None, "last_message": "See you Monday",
            "last_message_at": "2026-09-01T14:00:00Z",
            "participants": [{"name": "Ana"}, None, {"name": "Ben"}],
        }]

    monkeypatch.setattr(messaging, "canvas_paginated", fake_paginated)
    out = asyncio.run(messaging.list_conversations("unread"))
    assert out.startswith("Conversations (unread):")
    assert "ID: 3\nSubject: (no subject)\nParticipants: Ana, Ben\n" in out
    assert "Last message: See you Monday" in out
    assert "Updated: 2026-09-01 14:00 UTC" in out


def test_list_conversations_empty(monkeypatch):
    async def fake_paginated(path, params=None, **kw):
        return []

    monkeypatch.setattr(messaging, "canvas_paginated", fake_paginated)
    assert asyncio.run(messaging.list_conversations()) == "No conversations in scope 'inbox'."


def test_get_conversation_details(monkeypatch):
    async def fake_request(method, path, **kw):
        assert (method, path) == ("GET", "/conversations/3")
        return {"subject": "Late work", "messages": [
            {"created_at": "2026-09-02T09:30:00Z", "author_id": 42, "body": "Can I resubmit?"}]}

    monkeypatch.setattr(messaging, "canvas_request", fake_request)
    out = asyncio.run(messaging.get_conversation_details(3))
    assert out.startswith("Subject: Late work")
    assert "[2026-09-02 09:30 UTC] 42: Can I resubmit?" in out
