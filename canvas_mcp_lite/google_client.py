"""Minimal Google Drive API client for the Google Docs grading tools.

Auth model: the instructor runs `canvas-mcp-google-auth` ONCE, in their own
browser on their own machine, to mint a long-lived OAuth refresh token for
their Google account. That token (plus the OAuth client id/secret) goes into
the server's environment — .env locally, or env vars on Railway. From then on
the server mints short-lived access tokens itself; no interactive Google login
ever happens where the server runs.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any, Optional

import httpx
from dotenv import load_dotenv

from .client import _request_with_retry

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_DRIVE_API = "https://www.googleapis.com/drive/v3"
# Anchored comments live on the Docs API, not Drive. The drive scope already
# authorizes it, so connected accounts don't need to re-consent.
GOOGLE_DOCS_API = "https://docs.googleapis.com/v1"
# Slides API (read + in-place edit of presentations). Same drive scope.
GOOGLE_SLIDES_API = "https://slides.googleapis.com/v1"
GOOGLE_DRIVE_SCOPE = "https://www.googleapis.com/auth/drive"

SETUP_MESSAGE = (
    "The instructor's Google account isn't connected yet. Run the "
    "google_docs_status tool to see what's missing, then connect_google_docs to "
    "get a sign-in link the instructor opens in their browser — approving it "
    "activates Google Docs, Slides, and Forms access. (Local stdio servers can run the "
    "`canvas-mcp-google-auth` terminal command instead.)"
)


class GoogleConfigError(RuntimeError):
    """Google credentials missing or no longer valid — setup/re-auth needed."""


class GoogleAPIError(Exception):
    def __init__(self, status_code: int, message: str, url: str):
        self.status_code = status_code
        self.url = url
        super().__init__(f"Google API error {status_code} for {url}: {message}")


# Refresh token minted through the in-chat connect_google_docs flow this
# process lifetime — takes precedence over the (possibly stale) env value.
_runtime_refresh_token: Optional[str] = None


def set_runtime_refresh_token(token: str) -> None:
    global _runtime_refresh_token, _access_token, _token_expires_at
    _runtime_refresh_token = token
    _access_token = None
    _token_expires_at = 0.0


def _credentials() -> tuple[str, str, str]:
    client_id = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "")
    client_secret = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "")
    refresh_token = _runtime_refresh_token or os.environ.get("GOOGLE_OAUTH_REFRESH_TOKEN", "")
    if not (client_id and client_secret and refresh_token):
        raise GoogleConfigError(SETUP_MESSAGE)
    return client_id, client_secret, refresh_token


# Access tokens last ~1 hour; cache one per process and refresh just before expiry.
_access_token: Optional[str] = None
_token_expires_at: float = 0.0


async def _get_access_token(force: bool = False) -> str:
    global _access_token, _token_expires_at
    if _access_token and not force and time.time() < _token_expires_at - 60:
        return _access_token

    client_id, client_secret, refresh_token = _credentials()
    async with httpx.AsyncClient(timeout=30.0) as client:
        response = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )
    if response.status_code >= 400:
        # invalid_grant means the refresh token was revoked or expired
        # (e.g. OAuth consent screen still in "Testing" mode caps tokens at 7 days).
        if "invalid_grant" in response.text:
            raise GoogleConfigError(
                "The stored Google refresh token is no longer valid, so the "
                "instructor needs to reconnect: run the connect_google_docs tool and "
                "open the sign-in link it returns (a local stdio server runs "
                "`canvas-mcp-google-auth` instead), then save the new "
                "GOOGLE_OAUTH_REFRESH_TOKEN in the server's environment. (If this keeps happening, publish "
                "the OAuth consent screen: apps left in 'Testing' mode expire "
                "refresh tokens after 7 days.)"
            )
        raise GoogleAPIError(response.status_code, response.text, GOOGLE_TOKEN_URL)

    body = response.json()
    _access_token = body["access_token"]
    _token_expires_at = time.time() + int(body.get("expires_in", 3600))
    return _access_token


def _google_throttled(response: httpx.Response) -> bool:
    """Google's rate limiter: 429, or a 403 whose reason is a rate limit
    (Drive reports per-user quota that way). Rejected before doing any work."""
    if response.status_code == 429:
        return True
    return response.status_code == 403 and "ateLimitExceeded" in response.text


def _network_error(method: str, url: str, exc: httpx.HTTPError) -> GoogleAPIError:
    detail = f"network error talking to Google ({exc.__class__.__name__})"
    if method.upper() not in ("GET", "HEAD") and isinstance(exc, httpx.TimeoutException):
        detail += (
            "; the change may still have been applied, so read the file again "
            "before retrying"
        )
    return GoogleAPIError(0, detail, url)


async def google_request(
    method: str,
    path: str,
    params: Optional[dict[str, Any]] = None,
    json_body: Optional[dict[str, Any]] = None,
    raw: bool = False,
) -> Any:
    """Single Google API call (path is relative to the Drive v3 base, or an
    absolute https URL for non-Drive endpoints like docs.google.com). Raises
    GoogleAPIError on non-2xx or a network failure; retries once on 401 with a
    fresh access token. Transient failures retry on the same terms as Canvas
    calls: reads on timeouts, 5xx, and rate limits; writes only when Google
    provably did nothing (connection errors, rate limits), since a resent
    batchUpdate or comment would apply twice.
    raw=True returns response text (for file exports) instead of parsed JSON."""
    url = path if path.startswith("https://") else GOOGLE_DRIVE_API + path
    response: Optional[httpx.Response] = None
    for attempt in range(2):
        token = await _get_access_token(force=attempt > 0)
        async with httpx.AsyncClient(timeout=60.0) as client:
            try:
                response = await _request_with_retry(
                    client,
                    method,
                    url,
                    throttled=_google_throttled,
                    params=params,
                    json=json_body,
                    headers={"Authorization": f"Bearer {token}"},
                )
            except httpx.HTTPError as exc:
                raise _network_error(method, url, exc) from exc
        if response.status_code != 401:
            break
    assert response is not None
    if response.status_code >= 400:
        raise GoogleAPIError(response.status_code, response.text, str(response.url))
    if raw:
        return response.text
    if not response.content:
        return None
    return response.json()


async def connected_account_email() -> str:
    """Email of the Google account the server is acting as ('' if unavailable)."""
    try:
        about = await google_request("GET", "/about", params={"fields": "user(emailAddress)"})
        return (about.get("user") or {}).get("emailAddress", "")
    except (GoogleConfigError, GoogleAPIError, httpx.HTTPError):
        return ""


_DOC_ID_PATTERNS = [
    # https://docs.google.com/document/d/<id>/edit, /file/d/<id>/view, etc.
    re.compile(r"/(?:document|file|spreadsheets|presentation)/(?:u/\d+/)?d/([A-Za-z0-9_-]{10,})"),
    # https://drive.google.com/open?id=<id>
    re.compile(r"[?&]id=([A-Za-z0-9_-]{10,})"),
]


def extract_doc_id(url_or_id: str) -> str:
    """Pull the Drive file ID out of a Google Docs/Drive URL, or pass a bare ID through.
    Raises ValueError when nothing ID-shaped is found (e.g. published /d/e/2PACX links,
    which point at a read-only rendering, not the commentable document)."""
    candidate = url_or_id.strip()
    for pattern in _DOC_ID_PATTERNS:
        match = pattern.search(candidate)
        if match:
            return match.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{20,}", candidate):
        return candidate
    raise ValueError(
        f"Couldn't find a Google Doc ID in {url_or_id!r}. Expected a link like "
        "https://docs.google.com/document/d/<id>/... — note that published "
        "'/d/e/2PACX-...' links are read-only renderings and can't be commented on; "
        "ask the student for the sharing link instead."
    )


async def google_download(url: str, max_bytes: int = 25 * 1024 * 1024) -> tuple[bytes, str]:
    """(bytes, content_type) for a short-lived Google content URL, such as a Docs
    image `contentUri`. Those URLs are already tagged with the requesting account,
    so the plain GET goes first; a 401/403 is retried with the OAuth token.
    Raises GoogleAPIError on failure or when the file is larger than max_bytes."""
    response: Optional[httpx.Response] = None
    async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
        for authenticated in (False, True):
            headers = {"Authorization": f"Bearer {await _get_access_token()}"} if authenticated else {}
            try:
                response = await _request_with_retry(
                    client, "GET", url, throttled=_google_throttled, headers=headers
                )
            except httpx.HTTPError as exc:
                raise _network_error("GET", url, exc) from exc
            if response.status_code not in (401, 403):
                break
    assert response is not None
    if response.status_code >= 400:
        raise GoogleAPIError(response.status_code, response.text[:200], url)
    if len(response.content) > max_bytes:
        raise GoogleAPIError(413, f"file is {len(response.content)} bytes (limit {max_bytes})", url)
    return response.content, response.headers.get("content-type", "").split(";")[0].strip()
