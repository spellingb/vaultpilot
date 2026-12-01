"""Ties OAuth config + token store together and guarantees a fresh token.

``OAuthManager.valid_access_token()`` is what the Bungie API client calls before
every request: it returns a non-expired access token, transparently refreshing
when needed, and raises ``AuthError`` when the user must re-authorize.

The token file is re-read on every call, so signing in again from the
``vaultpilot-authorize`` CLI is picked up by a running server without a
restart. Refreshes are serialized: Bungie issues a new refresh token each time,
so two threads refreshing at once would race.

The clock (``now``) and the ``httpx.Client`` are both injectable so the refresh
path is fully unit-testable against fixtures.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import datetime
from typing import Any

import httpx

from ..envelope import AuthError
from .callback import parse_callback
from .oauth import OAuthConfig, build_authorize_url, exchange_code, generate_state, refresh_tokens
from .token_store import FileTokenStore, StoredToken, utc_now

SIGN_IN_HINT = "Sign in with `vaultpilot-authorize` (or the auth_start tool)."


class OAuthManager:
    def __init__(
        self,
        config: OAuthConfig,
        store: FileTokenStore,
        *,
        now: Callable[[], datetime] = utc_now,
        client: httpx.Client | None = None,
    ) -> None:
        self._config = config
        self._store = store
        self._now = now
        self._client = client  # if set, reused for token calls (tests inject a mock)
        self._lock = threading.RLock()
        self._pending_state: str | None = None

    @property
    def config(self) -> OAuthConfig:
        return self._config

    # --- authorization (interactive, runs on the user's machine) ---

    def start_authorization(self) -> tuple[str, str]:
        """Return ``(authorize_url, state)`` for the browser step."""
        state = generate_state()
        with self._lock:
            self._pending_state = state
        return build_authorize_url(self._config, state), state

    def complete_authorization(self, code: str) -> StoredToken:
        """Exchange the captured ``code`` and persist the resulting tokens."""
        resp = exchange_code(self._config, code, client=self._client)
        token = StoredToken.from_response(resp, self._now())
        with self._lock:
            self._store.save(token)
            self._pending_state = None
        return token

    def complete_from_redirect(self, redirect_url: str) -> StoredToken:
        """Finish a flow begun with ``start_authorization`` from the pasted redirect URL."""
        with self._lock:
            state = self._pending_state
        if state is None:
            raise AuthError(
                "No sign-in is in progress.",
                hint="Call auth_start first, open its URL, then pass the page you are "
                "redirected to.",
            )
        return self.complete_authorization(parse_callback(redirect_url, expected_state=state))

    # --- token freshness ---

    def valid_access_token(self) -> str:
        """Return a non-expired access token, refreshing if necessary."""
        with self._lock:
            token = self._store.load()
            if token is None:
                raise AuthError("Not signed in to Bungie.", hint=SIGN_IN_HINT)
            if not token.access_expired(self._now()):
                return token.access_token
            return self._refresh(token).access_token

    def force_refresh(self) -> str:
        """Refresh now, even if the access token still looks valid locally."""
        with self._lock:
            token = self._store.load()
            if token is None:
                raise AuthError("Not signed in to Bungie.", hint=SIGN_IN_HINT)
            return self._refresh(token).access_token

    def _refresh(self, token: StoredToken) -> StoredToken:
        if token.refresh_token is None or token.refresh_expired(self._now()):
            raise AuthError("The Bungie sign-in has expired. Re-authorization required.",
                            hint=SIGN_IN_HINT)
        resp = refresh_tokens(self._config, token.refresh_token, client=self._client)
        refreshed = StoredToken.from_response(resp, self._now())
        # Bungie may omit a new refresh token; keep the old one if so.
        if refreshed.refresh_token is None:
            refreshed.refresh_token = token.refresh_token
            refreshed.refresh_expires_at = token.refresh_expires_at
        if refreshed.membership_id is None:
            refreshed.membership_id = token.membership_id
        self._store.save(refreshed)
        return refreshed

    # --- introspection ---

    def status(self) -> dict[str, Any]:
        """Where the sign-in stands, with nothing secret in it."""
        token = self._store.load()
        if token is None:
            return {"state": "missing_token"}
        now = self._now()
        access_ok = not token.access_expired(now)
        can_refresh = token.refresh_token is not None and not token.refresh_expired(now)
        info: dict[str, Any] = {
            "state": "authenticated" if access_ok or can_refresh else "expired",
            "access_token_expires_at": token.access_expires_at.isoformat(),
            "refreshes_automatically": can_refresh,
        }
        if token.refresh_expires_at is not None:
            info["sign_in_expires_at"] = token.refresh_expires_at.isoformat()
        if token.membership_id:
            info["bungie_membership_id"] = _mask(token.membership_id)
        return info

    def logout(self) -> None:
        with self._lock:
            self._store.clear()
            self._pending_state = None


def _mask(value: str) -> str:
    """Show only the tail of an identifier."""
    return value if len(value) <= 4 else "..." + value[-4:]
