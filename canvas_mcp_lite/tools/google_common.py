"""Pieces shared by the Google Docs, Slides, Forms, and image tools."""

from __future__ import annotations

from typing import Union

from ..google_client import GoogleAPIError, GoogleConfigError, connected_account_email

# Fields the Drive comments API requires us to enumerate explicitly.
COMMENT_FIELDS = (
    "id,content,author(displayName),createdTime,resolved,"
    "quotedFileContent(value),replies(author(displayName),content,createdTime)"
)


async def explain_google_error(
    exc: Union[GoogleConfigError, GoogleAPIError], what: str, no_access_hint: str, api_name: str
) -> str:
    """The message a tool returns for a failed Google call. `what` names the
    file ("Google Doc 1Abc"); `no_access_hint` finishes the sentence "The
    connected instructor Google account (x@y) most likely ..." for 403/404."""
    if isinstance(exc, GoogleConfigError):
        return str(exc)
    if exc.status_code == 403 and "SERVICE_DISABLED" in str(exc):
        return (
            f"The {api_name} isn't enabled in the server's Google Cloud project. The server "
            f"admin needs to enable it at console.cloud.google.com → APIs & Services → Library "
            f"→ {api_name}, wait a minute, and retry."
        )
    if exc.status_code in (403, 404):
        email = await connected_account_email()
        acting_as = f" ({email})" if email else ""
        return (
            f"Can't access {what} (HTTP {exc.status_code}). The connected instructor Google "
            f"account{acting_as} most likely {no_access_hint}"
        )
    return str(exc)
