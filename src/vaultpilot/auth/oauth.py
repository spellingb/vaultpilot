"""Bungie OAuth2 authorization-code flow primitives.

Key Bungie facts encoded here (see PLAN.md §2.1):

- Authorize URL: ``https://www.bungie.net/en/OAuth/Authorize``
- Token URL: ``https://www.bungie.net/Platform/App/OAuth/Token/``
- **No ``scope`` or ``redirect_uri`` parameter** is sent — the granted scope and
  the redirect target are both fixed by the app's settings on bungie.net.
- A Confidential app authenticates to the token endpoint with HTTP Basic
  (``client_id``:``client_secret``); every request also sends ``X-API-Key``.
- Access tokens last ~1h; refresh tokens up to 90 days (renewing to a 1-year cap).
- The token endpoint reports failures OAuth-style — HTTP 400 with
  ``{"error": ..., "error_description": ...}`` — not with the Platform envelope.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx
from pydantic import BaseModel, ValidationError

from ..envelope import AuthError, UpstreamError

DEFAULT_AUTHORIZE_URL = "https://www.bungie.net/en/OAuth/Authorize"
DEFAULT_TOKEN_URL = "https://www.bungie.net/Platform/App/OAuth/Token/"

# error_description fragments -> what the user should do about it.
_TOKEN_ERROR_HINTS = (
    ("client_id", "BUNGIE_CLIENT_ID must be the numeric 'OAuth client_id' from your app's "
                  "page at https://www.bungie.net/en/Application."),
    ("ApplicationTokenKeyIdDoesNotExist", "BUNGIE_CLIENT_ID / BUNGIE_CLIENT_SECRET do not "
                                          "match a Bungie app. Re-copy them from "
                                          "https://www.bungie.net/en/Application."),
    ("client_secret", "BUNGIE_CLIENT_SECRET is wrong. Re-copy it from your app's page, and "
                      "make sure the app's OAuth Client Type is 'Confidential'."),
    ("AuthorizationCode", "The authorization code was already used or has expired (they "
                          "last only a few minutes). Start the authorization again."),
)
_DEFAULT_TOKEN_HINT = "Run `vaultpilot-authorize` again to sign in afresh."


@dataclass
class OAuthConfig:
    client_id: str
    client_secret: str
    api_key: str
    redirect_uri: str
    authorize_url: str = DEFAULT_AUTHORIZE_URL
    token_url: str = DEFAULT_TOKEN_URL


class TokenResponse(BaseModel):
    """Parsed Bungie token-endpoint response."""

    access_token: str
    token_type: str = "Bearer"
    expires_in: int
    refresh_token: str | None = None
    refresh_expires_in: int | None = None
    membership_id: str | None = None


def generate_state() -> str:
    """A CSRF state nonce for the authorize request."""
    return secrets.token_urlsafe(24)


def build_authorize_url(config: OAuthConfig, state: str) -> str:
    """Build the Bungie authorize URL the user opens in a browser.

    Only the three documented parameters are sent. Bungie always redirects to
    the single Redirect URL registered on the app, and grants whatever scopes
    the app has ticked.
    """
    params = {
        "client_id": config.client_id,
        "response_type": "code",
        "state": state,
    }
    return f"{config.authorize_url}?{urlencode(params)}"


def _headers(config: OAuthConfig) -> dict[str, str]:
    return {
        "X-API-Key": config.api_key,
        "Content-Type": "application/x-www-form-urlencoded",
    }


def _token_error(resp: httpx.Response) -> AuthError:
    """Describe a token-endpoint rejection without echoing anything secret."""
    error = description = ""
    try:
        body = resp.json()
        if isinstance(body, dict):
            error = str(body.get("error") or body.get("ErrorStatus") or "")
            description = str(body.get("error_description") or body.get("Message") or "")
    except ValueError:
        pass
    detail = ": ".join(part for part in (error, description) if part) or "no details given"
    hint = next((text for needle, text in _TOKEN_ERROR_HINTS if needle in description),
                _DEFAULT_TOKEN_HINT)
    return AuthError(
        f"Bungie rejected the token request (HTTP {resp.status_code}): {detail}", hint=hint
    )


def _post_token(config: OAuthConfig, data: dict[str, str], client: httpx.Client) -> TokenResponse:
    try:
        resp = client.post(
            config.token_url,
            data=data,
            headers=_headers(config),
            auth=httpx.BasicAuth(config.client_id, config.client_secret),
        )
    except httpx.HTTPError as exc:
        raise UpstreamError(
            f"Could not reach Bungie's sign-in service ({type(exc).__name__})."
        ) from exc
    if resp.status_code >= 400:
        raise _token_error(resp)
    try:
        return TokenResponse.model_validate(resp.json())
    except (ValueError, ValidationError) as exc:
        raise UpstreamError("Bungie's sign-in service returned an unexpected response.") from exc


def exchange_code(
    config: OAuthConfig, code: str, *, client: httpx.Client | None = None
) -> TokenResponse:
    """Exchange an authorization ``code`` for access + refresh tokens."""
    data = {"grant_type": "authorization_code", "code": code}
    if client is not None:
        return _post_token(config, data, client)
    with httpx.Client(timeout=30) as owned:
        return _post_token(config, data, owned)


def refresh_tokens(
    config: OAuthConfig, refresh_token: str, *, client: httpx.Client | None = None
) -> TokenResponse:
    """Exchange a ``refresh_token`` for a new access (and refresh) token."""
    data = {"grant_type": "refresh_token", "refresh_token": refresh_token}
    if client is not None:
        return _post_token(config, data, client)
    with httpx.Client(timeout=30) as owned:
        return _post_token(config, data, owned)
