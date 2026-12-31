import asyncio

import pytest

from canvas_mcp_lite.tools import google_slides_color as color
from test_google_slides import PRES_ID, SLIDES_URL, _batch_requests, _fake, _presentation

RED = {"rgbColor": {"red": 1.0, "green": 0.0, "blue": 0.0}}


def _run(tool, *args, **kwargs):
    return asyncio.run(tool(SLIDES_URL, *args, **kwargs))


@pytest.mark.parametrize("value", ["#FF0000", "f00", "Red"])
def test_parse_color_hex_and_names(value):
    assert color._parse_color(value) == RED


def test_parse_color_theme():
    assert color._parse_color("accent1") == {"themeColor": "ACCENT1"}


def test_text_color_whole_box_cell_and_table(monkeypatch):
    calls = _fake(monkeypatch)
    assert "Set text color" in _run(color.set_google_slides_text_color, "t1, tbl1", "red")
    (requests,) = _batch_requests(calls)
    styles = [r["updateTextStyle"] for r in requests]
    assert styles[0] == {
        "objectId": "t1",
        "textRange": {"type": "ALL"},
        "style": {"foregroundColor": {"opaqueColor": RED}},
        "fields": "foregroundColor",
    }
    # Only the cell with text: styling an empty one is an API error.
    assert [s.get("cellLocation") for s in styles[1:]] == [{"rowIndex": 0, "columnIndex": 0}]


def test_text_color_passage_and_default(monkeypatch):
    calls = _fake(monkeypatch)
    _run(color.set_google_slides_text_color, "t1", "default", quoted_text="claim")
    ((request,),) = _batch_requests(calls)
    style = request["updateTextStyle"]
    assert style["textRange"] == {"type": "FIXED_RANGE", "startIndex": 10, "endIndex": 15}
    assert style["style"] == {} and style["fields"] == "foregroundColor"


def test_fill_slide_shape_and_cell(monkeypatch):
    calls = _fake(monkeypatch)
    _run(color.set_google_slides_fill_color, "s1,t1,tbl1:0:1", "red")
    ((page, shape, cell),) = _batch_requests(calls)
    fill = {"solidFill": {"color": RED}}
    assert page["updatePageProperties"]["pageProperties"] == {"pageBackgroundFill": fill}
    assert shape["updateShapeProperties"]["fields"] == "shapeBackgroundFill.solidFill.color"
    assert cell["updateTableCellProperties"]["tableRange"] == {
        "location": {"rowIndex": 0, "columnIndex": 1}, "rowSpan": 1, "columnSpan": 1,
    }


def test_fill_none_clears(monkeypatch):
    calls = _fake(monkeypatch)
    _run(color.set_google_slides_fill_color, "s1,t1", "none")
    ((page, shape),) = _batch_requests(calls)
    assert page["updatePageProperties"]["pageProperties"] == {}
    assert page["updatePageProperties"]["fields"] == "pageBackgroundFill"
    assert shape["updateShapeProperties"]["shapeProperties"] == {
        "shapeBackgroundFill": {"propertyState": "NOT_RENDERED"}
    }


@pytest.mark.parametrize(
    "tool, args, message",
    [
        (color.set_google_slides_text_color, ("t1", "chartreuse-ish"), "isn't a color"),
        (color.set_google_slides_text_color, ("t1,nope", "red"), "No element"),
        (color.set_google_slides_text_color, ("empty1", "red"), "no text to color"),
        (color.set_google_slides_text_color, ("img1", "red"), "not a text element"),
        (color.set_google_slides_text_color, ("t1,b1", "red", "claim"), "one object ID"),
        (color.set_google_slides_text_color, ("", "red"), "empty"),
        (color.set_google_slides_fill_color, ("t1,img1", "red"), "can't be filled"),
        (color.set_google_slides_fill_color, ("tbl1:9:9", "red"), "valid table cell"),
    ],
)
def test_bad_input_changes_nothing(monkeypatch, tool, args, message):
    calls = _fake(monkeypatch)
    assert message in _run(tool, *args)
    assert _batch_requests(calls) == []


def test_colors_resolve_theme_and_inheritance(monkeypatch):
    deck = _presentation()
    white, dark = {"red": 1, "green": 1, "blue": 1}, {"red": 0.2, "green": 0.2, "blue": 0.2}
    deck["masters"] = [
        {
            "objectId": "m1",
            "pageProperties": {
                "colorScheme": {"colors": [{"type": "LIGHT1", "color": white}, {"type": "DARK1", "color": dark}]},
                "pageBackgroundFill": {"solidFill": {"color": {"themeColor": "LIGHT1"}}},
            },
        }
    ]
    deck["layouts"][0]["layoutProperties"]["masterObjectId"] = "m1"
    deck["layouts"][0]["pageElements"] = [
        {
            "objectId": "layTitle",
            "shape": {
                "text": {
                    "textElements": [
                        {"textRun": {"content": "\n", "style": {"foregroundColor": {"opaqueColor": {"themeColor": "DARK1"}}}}}
                    ]
                }
            },
        }
    ]
    title, body = deck["slides"][0]["pageElements"][:2]
    title["shape"]["placeholder"]["parentObjectId"] = "layTitle"
    body["shape"]["text"]["textElements"][1]["textRun"]["style"] = {
        "foregroundColor": {"opaqueColor": {"rgbColor": {"red": 1, "green": 1}}}
    }
    _fake(monkeypatch, presentation=deck)
    out = _run(color.get_google_slides_colors, "s1")
    assert PRES_ID in out and "Slide 2" not in out
    assert "background: #FFFFFF (LIGHT1)" in out
    assert "text #333333 (DARK1) [inherited], contrast 12.6:1 on slide background: \"What is a claim?\"" in out
    assert "text #FFFF00, contrast 1.1:1 on slide background — LOW: \"Arguable\"" in out
    assert "No slide" in _run(color.get_google_slides_colors, "nope")
