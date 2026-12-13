import asyncio

import pytest

from canvas_mcp_lite.tools import modules_pages as mp


@pytest.fixture(autouse=True)
def fake_course_id(monkeypatch):
    async def fake(identifier):
        return 100

    monkeypatch.setattr(mp, "get_course_id", fake)


@pytest.fixture
def recorder(monkeypatch):
    calls = []
    result = {"value": {}}

    async def fake_request(method, path, params=None, json_body=None, data=None, **kw):
        calls.append((method, path, json_body))
        return result["value"]

    monkeypatch.setattr(mp, "canvas_request", fake_request)
    return calls, result


def _modules(monkeypatch, modules):
    async def fake_paginated(path, params=None, **kw):
        assert path == "/courses/100/modules"
        assert params == {"include[]": "items"}
        return modules

    monkeypatch.setattr(mp, "canvas_paginated", fake_paginated)


def test_create_module_is_unpublished(recorder):
    calls, result = recorder
    result["value"] = {"id": 3, "name": "Week 1", "published": False}
    out = asyncio.run(mp.create_module(100, "Week 1", position=2))
    assert calls == [("POST", "/courses/100/modules", {"module": {"name": "Week 1", "position": 2}})]
    # Canvas creates modules unpublished; the tool must not opt in to publishing.
    assert calls[0][2]["module"].get("published") in (None, False)
    assert out == "Created module 'Week 1' (ID: 3)"


def test_update_module_fields(recorder):
    calls, result = recorder
    result["value"] = {"name": "W1", "published": True, "position": 1}
    out = asyncio.run(mp.update_module(100, 3, published=True))
    assert calls == [("PUT", "/courses/100/modules/3", {"module": {"published": True}})]
    assert out == "Updated module 'W1' (published: True, position: 1)"


def test_update_module_published_false_is_sent(recorder):
    calls, _ = recorder
    asyncio.run(mp.update_module(100, 3, name="X", published=False, position=4))
    assert calls[0][2] == {"module": {"name": "X", "published": False, "position": 4}}


def test_update_module_nothing(recorder):
    calls, _ = recorder
    assert asyncio.run(mp.update_module(100, 3)).startswith("Nothing to update")
    assert calls == []


def test_add_page_item(recorder):
    calls, result = recorder
    result["value"] = {"id": 9, "title": "Reading"}
    out = asyncio.run(mp.add_module_item(100, 3, "Page", page_url="reading", indent=1))
    assert calls == [("POST", "/courses/100/modules/3/items",
                      {"module_item": {"type": "Page", "page_url": "reading", "indent": 1}})]
    assert out == "Added item 'Reading' to module 3 (item ID: 9)"


def test_add_assignment_and_url_items(recorder):
    calls, _ = recorder
    asyncio.run(mp.add_module_item(100, 3, "Assignment", content_id=44, position=1))
    asyncio.run(mp.add_module_item(100, 3, "ExternalUrl", title="Docs",
                                   external_url="https://example.com"))
    assert calls[0][2] == {"module_item": {"type": "Assignment", "content_id": 44, "position": 1}}
    assert calls[1][2] == {"module_item": {"type": "ExternalUrl", "title": "Docs",
                                           "external_url": "https://example.com"}}


def test_update_module_item(recorder):
    calls, result = recorder
    result["value"] = {"title": "Quiz 1", "published": False}
    out = asyncio.run(mp.update_module_item(100, 3, 9, published=False, indent=0))
    assert calls == [("PUT", "/courses/100/modules/3/items/9",
                      {"module_item": {"published": False, "indent": 0}})]
    assert out == "Updated item 'Quiz 1' (published: False)"


def test_update_module_item_nothing(recorder):
    calls, _ = recorder
    assert asyncio.run(mp.update_module_item(100, 3, 9)).startswith("Nothing to update")
    assert calls == []


def test_create_page_defaults_unpublished(recorder):
    calls, result = recorder
    result["value"] = {"title": "Intro", "url": "intro", "published": False}
    out = asyncio.run(mp.create_page(100, "Intro", "<p>x</p>"))
    assert calls == [("POST", "/courses/100/pages",
                      {"wiki_page": {"title": "Intro", "body": "<p>x</p>", "published": False}})]
    assert out == "Created page 'Intro' (url: intro, published: False)"


def test_edit_page_content_only_given_fields(recorder):
    calls, result = recorder
    result["value"] = {"title": "Intro", "url": "intro"}
    out = asyncio.run(mp.edit_page_content(100, "intro", body="<p>new</p>"))
    assert calls == [("PUT", "/courses/100/pages/intro", {"wiki_page": {"body": "<p>new</p>"}})]
    assert out == "Updated page 'Intro' (url: intro)"


def test_edit_page_allows_empty_body(recorder):
    calls, _ = recorder
    asyncio.run(mp.edit_page_content(100, "intro", body=""))
    assert calls[0][2] == {"wiki_page": {"body": ""}}


def test_edit_page_nothing(recorder):
    calls, _ = recorder
    assert asyncio.run(mp.edit_page_content(100, "intro")).startswith("Nothing to update")
    assert calls == []


@pytest.mark.parametrize("published,label", [(True, "Published"), (False, "Unpublished")])
def test_update_page_settings(recorder, published, label):
    calls, result = recorder
    result["value"] = {"title": "Intro", "published": published}
    out = asyncio.run(mp.update_page_settings(100, "intro", published))
    assert calls == [("PUT", "/courses/100/pages/intro", {"wiki_page": {"published": published}})]
    assert out == f"Page 'Intro' is now {label}"


def test_get_page_content(monkeypatch):
    async def fake_request(method, path, **kw):
        assert (method, path) == ("GET", "/courses/100/pages/intro")
        return {"title": "Intro", "published": False, "updated_at": None, "body": "<p>b</p>"}

    monkeypatch.setattr(mp, "canvas_request", fake_request)
    out = asyncio.run(mp.get_page_content(100, "intro"))
    assert out == "Title: Intro\nStatus: Unpublished\nUpdated: N/A\n\n<p>b</p>"


def test_list_pages(monkeypatch):
    async def fake_paginated(path, params=None, **kw):
        assert path == "/courses/100/pages"
        return [{"url": "intro", "title": "Intro", "published": True,
                 "updated_at": "2026-09-01T00:00:00Z"}]

    monkeypatch.setattr(mp, "canvas_paginated", fake_paginated)
    out = asyncio.run(mp.list_pages(100))
    assert "URL: intro\nTitle: Intro\nStatus: Published\nUpdated: 2026-09-01 00:00 UTC" in out


def test_list_modules(monkeypatch):
    _modules(monkeypatch, [{"name": "Week 1", "id": 3, "position": 1, "published": True,
                            "items": [{}, {}]},
                           {"name": "Week 2", "id": 4, "position": 2, "items": None}])
    out = asyncio.run(mp.list_modules(100))
    assert "**Week 1**\n  ID: 3 | Position: 1\n  Published: Yes\n  Items: 2" in out
    assert "**Week 2**\n  ID: 4 | Position: 2\n  Published: No\n  Items: 0" in out


def test_list_modules_empty(monkeypatch):
    _modules(monkeypatch, [])
    assert asyncio.run(mp.list_modules(100)) == "No modules found."


def test_get_course_structure(monkeypatch):
    _modules(monkeypatch, [
        {"name": "Week 1", "id": 3, "published": True, "items": [
            {"type": "Page", "title": "Reading", "id": 9, "published": True, "page_url": "reading"},
            {"type": "Assignment", "title": "HW1", "id": 10},
        ]},
        {"name": "Week 2", "id": 4},
    ])
    out = asyncio.run(mp.get_course_structure(100))
    assert out.splitlines() == [
        "Course 100 structure (2 modules):",
        "",
        "[x] Week 1 (id=3)",
        "    [x] Page: Reading (id=9, page_url=reading)",
        "    [ ] Assignment: HW1 (id=10)",
        "[ ] Week 2 (id=4)",
    ]


def test_delete_page_and_module(recorder):
    calls, result = recorder
    result["value"] = {}
    assert asyncio.run(mp.delete_page(100, "intro")) == "Deleted page 'intro'."
    result["value"] = {"name": "Week 1"}
    assert asyncio.run(mp.delete_module(100, 3)) == "Deleted module 'Week 1'."
    assert calls == [("DELETE", "/courses/100/pages/intro", None),
                     ("DELETE", "/courses/100/modules/3", None)]


@pytest.mark.parametrize("fn", [mp.delete_page, mp.delete_module])
def test_delete_docstrings_say_permanent(fn):
    assert "permanent" in fn.__doc__.lower()
