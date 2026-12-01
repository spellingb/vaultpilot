"""HTTP client for the Bungie.net Platform API.

What this layer owns:

- The ``X-API-Key`` header on every request, plus ``Authorization: Bearer`` for
  calls that act on the signed-in player.
- Decoding Bungie's response envelope. Bungie reports failures in the JSON body
  (``ErrorCode`` / ``ErrorStatus`` / ``Message``) and typically pairs them with
  an HTTP 500, so the HTTP status alone says very little — the body is always
  consulted first.
- Mapping those failures onto VaultPilot's error taxonomy.
- Modest, safe retries: throttling responses (the request was rejected, not
  executed) are retried for any method; transport errors and gateway failures
  are retried for ``GET`` only, because a ``POST`` that timed out may still have
  been applied.
- One transparent token refresh when Bungie says the access token is no good.

The ``httpx.Client`` is injectable so tests can drive it with
``httpx.MockTransport`` and no network.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol

import httpx

from .. import __version__
from ..envelope import (
    AuthError,
    ConfigError,
    InvalidInputError,
    NotFoundError,
    RateLimitError,
    UpstreamError,
    VaultPilotError,
)

logger = logging.getLogger("vaultpilot.bungie")

PLATFORM_URL = "https://www.bungie.net/Platform"
DEFAULT_USER_AGENT = f"VaultPilot/{__version__}"

REAUTH_HINT = "Re-authorize with `vaultpilot-authorize` (or the auth_start tool), then try again."

# Bungie ErrorStatus names, grouped by what they mean for us. Names (not the
# numeric codes) are matched because they are stable and self-describing.
_API_KEY_STATUSES = {
    "ApiInvalidOrExpiredKey",
    "ApiKeyMissingFromRequest",
    "OriginHeaderDoesNotMatchKey",
    "ApplicationDisabled",
    "ApplicationNotConfiguredForOAuth",
    "ApplicationNotConfiguredForBungieAuth",
}
# The access token was rejected; a refresh may fix it.
_TOKEN_REJECTED_STATUSES = {
    "WebAuthRequired",
    "AccessTokenHasExpired",
    "OAuthAccessTokenExpired",
    "AuthenticationInvalid",
}
# The grant itself is gone; only a fresh authorization helps.
_REAUTH_STATUSES = {
    "RefreshTokenExpired",
    "RefreshTokenNotYetValid",
    "ProvidedTokenNotValidRefreshToken",
    "TokenPreviouslyRevoked",
    "TokenInvalidMembership",
    "AuthorizationCodeInvalid",
    "AuthorizationCodeStale",
    "WebAuthModuleAsyncFailed",
}
_SCOPE_STATUSES = {"AccessNotPermittedByApplicationScope", "DestinyPrivacyRestriction"}
# What the live API answers for an account that does not exist (the "...NotFound"
# statuses are matched by suffix).
_NOT_FOUND_STATUSES = {"UserCannotResolveCentralAccount", "UserCannotFindRequestedUser"}
# The request itself was malformed; MessageData says which parameter.
_BAD_REQUEST_STATUSES = {"ParameterInvalidRange", "ParameterParseFailure", "InvalidParameters",
                         "BadRequest"}
_TRANSIENT_STATUSES = {
    "DestinyServiceFailure",
    "DestinyShardRelayClientTimeout",
    "DestinyShardRelayProxyTimeout",
    "DestinyDirectBabelClientTimeout",
    "DestinyUnexpectedError",
    "ServiceRetired",
    "UnhandledException",
    "ExternalServiceTimeout",
}


class TokenProvider(Protocol):
    """Whatever hands out OAuth access tokens (``auth.manager.OAuthManager``)."""

    def valid_access_token(self) -> str: ...
    def force_refresh(self) -> str: ...


def _is_throttle(status: str) -> bool:
    return "Throttle" in status


def error_from_payload(payload: Mapping[str, Any], http_status: int = 0) -> VaultPilotError:
    """Translate a Bungie error envelope into the VaultPilot error taxonomy."""
    status = str(payload.get("ErrorStatus") or "Unknown")
    message = str(payload.get("Message") or "").strip()
    text = f"Bungie API error {status}" + (f": {message}" if message else "")
    details = payload.get("MessageData")
    if isinstance(details, Mapping) and details:  # e.g. which parameter was rejected
        text += " (" + "; ".join(f"{key}: {value}" for key, value in details.items()) + ")"

    if status == "OriginHeaderDoesNotMatchKey":
        return ConfigError(
            text,
            hint="The Bungie app's 'Origin Header' setting is rejecting this request. On "
            "https://www.bungie.net/en/Application clear that field (or set it to *) and save.",
            bungie_status=status,
        )
    if status in _API_KEY_STATUSES:
        return ConfigError(
            text,
            hint="Check BUNGIE_API_KEY (and that the app is active) at "
            "https://www.bungie.net/en/Application.",
            bungie_status=status,
        )
    if status in _SCOPE_STATUSES:
        return AuthError(
            text,
            hint="Your Bungie app is missing a permission this call needs. On "
            "https://www.bungie.net/en/Application enable 'Read your Destiny 2 information "
            "(Vault, Inventory, and Vendors)' and 'Move or equip Destiny gear and other "
            "items', save, then re-authorize.",
            bungie_status=status,
        )
    if (
        status in _TOKEN_REJECTED_STATUSES
        or status in _REAUTH_STATUSES
        or status.startswith("AuthorizationRecord")
    ):
        return AuthError(text, hint=REAUTH_HINT, bungie_status=status)
    if _is_throttle(status):
        wait = payload.get("ThrottleSeconds") or None
        return RateLimitError(
            text,
            hint="Bungie is rate limiting requests; wait a moment before retrying.",
            bungie_status=status,
            retry_after=float(wait) if wait else None,
        )
    if status == "SystemDisabled":
        return UpstreamError(
            "Bungie.net's Destiny API is offline (usually scheduled maintenance).",
            hint="Try again later; see https://help.bungie.net for maintenance windows.",
            bungie_status=status,
        )
    if status.endswith("NotFound") or status in _NOT_FOUND_STATUSES:
        return NotFoundError(text, bungie_status=status)
    if status in _BAD_REQUEST_STATUSES:
        return InvalidInputError(text, bungie_status=status)
    return UpstreamError(text, bungie_status=status)


class BungieClient:
    """Thin, synchronous Bungie Platform client. Safe to share across threads."""

    def __init__(
        self,
        api_key: str,
        *,
        token_provider: TokenProvider | None = None,
        client: httpx.Client | None = None,
        base_url: str = PLATFORM_URL,
        user_agent: str = "",
        max_retries: int = 2,
        max_throttle_wait: float = 5.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._api_key = api_key
        self._tokens = token_provider
        self._http = client or httpx.Client(
            timeout=httpx.Timeout(30.0, connect=10.0), follow_redirects=True
        )
        self._base_url = base_url.rstrip("/")
        self._user_agent = user_agent or DEFAULT_USER_AGENT
        self._max_retries = max_retries
        self._max_throttle_wait = max_throttle_wait
        self._sleep = sleep

    @property
    def http(self) -> httpx.Client:
        """The underlying client (reused for manifest content downloads)."""
        return self._http

    @property
    def user_agent(self) -> str:
        return self._user_agent

    def get(self, path: str, *, params: Mapping[str, Any] | None = None, auth: bool = True) -> Any:
        """GET a Platform endpoint and return its ``Response`` payload."""
        return self._request("GET", path, params=params, auth=auth)

    def post(self, path: str, *, json: Mapping[str, Any], auth: bool = True) -> Any:
        """POST to a Platform endpoint and return its ``Response`` payload."""
        return self._request("POST", path, json=json, auth=auth)

    # --- internals ---------------------------------------------------------

    def _headers(self, auth: bool) -> dict[str, str]:
        if not self._api_key:
            raise ConfigError(
                "BUNGIE_API_KEY is not set.",
                hint="Add your Bungie app's API key to .env (see README: Setup).",
            )
        headers = {
            "X-API-Key": self._api_key,
            "User-Agent": self._user_agent,
            "Accept": "application/json",
        }
        if auth:
            if self._tokens is None:
                raise AuthError("This call needs a signed-in Bungie account.", hint=REAUTH_HINT)
            headers["Authorization"] = f"Bearer {self._tokens.valid_access_token()}"
        return headers

    def _backoff(self, attempt: int) -> None:
        self._sleep(min(0.5 * (2**attempt), 4.0))

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
        auth: bool = True,
    ) -> Any:
        url = f"{self._base_url}/{path.lstrip('/')}"
        idempotent = method == "GET"
        attempt = 0
        refreshed = False

        while True:
            headers = self._headers(auth)
            try:
                resp = self._http.request(method, url, params=params, json=json, headers=headers)
            except httpx.HTTPError as exc:
                if idempotent and attempt < self._max_retries:
                    logger.warning("Bungie %s %s failed (%s); retrying", method, path,
                                   type(exc).__name__)
                    self._backoff(attempt)
                    attempt += 1
                    continue
                note = "" if idempotent else (
                    " The request may or may not have been applied — re-read the inventory "
                    "before retrying."
                )
                raise UpstreamError(
                    f"Could not reach Bungie.net ({type(exc).__name__}).{note}"
                ) from exc

            payload = _json_object(resp)

            if payload is None or "ErrorCode" not in payload:
                # Not a Platform envelope: an edge/gateway error page, or a bad path.
                if resp.status_code == 401 and auth and not refreshed and self._tokens:
                    self._tokens.force_refresh()
                    refreshed = True
                    continue
                if resp.status_code >= 500 and idempotent and attempt < self._max_retries:
                    self._backoff(attempt)
                    attempt += 1
                    continue
                if resp.status_code == 401:
                    raise AuthError("Bungie rejected the access token (HTTP 401).",
                                    hint=REAUTH_HINT)
                raise UpstreamError(
                    f"Bungie.net returned HTTP {resp.status_code} without a readable API "
                    f"response for {method} {path}."
                )

            if payload.get("ErrorCode") == 1:
                return payload.get("Response")

            status = str(payload.get("ErrorStatus") or "Unknown")

            if _is_throttle(status):
                wait = float(payload.get("ThrottleSeconds") or 1)
                if attempt < self._max_retries and wait <= self._max_throttle_wait:
                    logger.info("Bungie throttled %s %s (%s); waiting %.0fs", method, path,
                                status, wait)
                    self._sleep(wait)
                    attempt += 1
                    continue
                raise error_from_payload(payload, resp.status_code)

            if auth and status in _TOKEN_REJECTED_STATUSES and not refreshed and self._tokens:
                # The token looked valid locally but Bungie disagrees: refresh once.
                self._tokens.force_refresh()
                refreshed = True
                continue

            if status in _TRANSIENT_STATUSES and idempotent and attempt < self._max_retries:
                self._backoff(attempt)
                attempt += 1
                continue

            raise error_from_payload(payload, resp.status_code)


def _json_object(resp: httpx.Response) -> dict[str, Any] | None:
    """The response body as a JSON object, or ``None`` if it is anything else."""
    try:
        body = resp.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None
