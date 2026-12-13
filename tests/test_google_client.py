import asyncio

import httpx
import pytest

from canvas_mcp_lite import client, google_client
from canvas_mcp_lite.google_client import GoogleAPIError, GoogleConfigError

REAL_ASYNC_CLIENT = httpx.AsyncClient
REAL_GET_TOKEN = google_client._get_access_token


@pytest.fixture(autouse=True)
def fake_google(monkeypatch):
    monkeypatch.setattr(client, "BACKOFF_BASE_SECONDS", 0)

    async def fake_token(force=False):
        return "tok"

    monkeypatch.setattr(google_client, "_get_access_token", fake_token)


def _serve(monkeypatch, *responses):
    """Answer successive requests with the given responses (or exceptions)."""
    seen = []
    queue = list(responses)

    def handler(request):
        seen.append(request.method)
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(
        google_client.httpx,
        "AsyncClient",
        lambda **kw: REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kw),
    )
    return seen


def test_reads_retry_on_5xx_and_rate_limits(monkeypatch):
    seen = _serve(
        monkeypatch,
        httpx.Response(503),
        httpx.Response(403, json={"error": {"errors": [{"reason": "userRateLimitExceeded"}]}}),
        httpx.Response(200, json={"ok": True}),
    )
    assert asyncio.run(google_client.google_request("GET", "/files/x")) == {"ok": True}
    assert seen == ["GET", "GET", "GET"]


def test_writes_retry_rate_limits_but_not_5xx(monkeypatch):
    seen = _serve(monkeypatch, httpx.Response(429), httpx.Response(200, json={}))
    asyncio.run(google_client.google_request("POST", "https://docs.googleapis.com/v1/documents/x:batchUpdate"))
    assert seen == ["POST", "POST"]

    seen = _serve(monkeypatch, httpx.Response(500, text="boom"))
    with pytest.raises(GoogleAPIError) as exc:
        asyncio.run(google_client.google_request("POST", "https://docs.googleapis.com/v1/documents/x:batchUpdate"))
    assert exc.value.status_code == 500 and seen == ["POST"]  # a resent batchUpdate would apply twice


def test_permission_403_is_not_retried(monkeypatch):
    seen = _serve(monkeypatch, httpx.Response(403, json={"error": {"errors": [{"reason": "forbidden"}]}}))
    with pytest.raises(GoogleAPIError):
        asyncio.run(google_client.google_request("GET", "/files/x"))
    assert seen == ["GET"]


def test_network_errors_become_google_api_errors(monkeypatch):
    _serve(monkeypatch, httpx.ReadTimeout("slow"))
    with pytest.raises(GoogleAPIError, match="may still have been applied"):
        asyncio.run(google_client.google_request("POST", "/files/x/comments", json_body={}))

    seen = _serve(monkeypatch, httpx.ConnectError("down"))
    with pytest.raises(GoogleAPIError, match="network error") as exc:
        asyncio.run(google_client.google_request("GET", "/files/x"))
    assert exc.value.status_code == 0 and len(seen) == client.MAX_RETRIES


def test_revoked_refresh_token_points_to_in_chat_reconnect(monkeypatch):
    monkeypatch.setattr(google_client, "_credentials", lambda: ("id", "secret", "refresh"))
    _serve(monkeypatch, httpx.Response(400, json={"error": "invalid_grant"}))
    with pytest.raises(GoogleConfigError, match="connect_google_docs"):
        asyncio.run(REAL_GET_TOKEN(force=True))
