"""Auth service protocol, the live implementation, and a mock.

The live service drives the Bungie OAuth2 authorization-code flow:

1. ``start_auth`` returns the URL the user opens in a browser.
2. After approving, Bungie redirects the browser to the app's registered
   Redirect URL (``https://localhost:7777/callback?code=...``). Nothing needs to
   be listening there — the page fails to load, and the address bar holds
   everything required.
3. ``complete_auth`` takes that address, checks the ``state`` nonce, and trades
   the one-time ``code`` for tokens, which are stored locally.

The ``vaultpilot-authorize`` CLI performs the same steps from a terminal.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol, TypedDict

from ..auth.manager import OAuthManager
from ..config import Settings
from ..domain import AccountRef
from ..envelope import ConfigError, VaultPilotError

SETUP_HINT = (
    "Create a Bungie app at https://www.bungie.net/en/Application and put its API key, "
    "OAuth client_id and client_secret in a .env file (see the README's Setup section)."
)


class AuthStartResult(TypedDict, total=False):
    authorize_url: str
    state: str
    callback_url: str
    next_steps: list[str]


class AuthStatus(TypedDict, total=False):
    state: str  # "authenticated" | "missing_token" | "expired" | "not_configured"
    account_display_name: str


class AuthService(Protocol):
    def start_auth(self) -> AuthStartResult: ...
    def complete_auth(self, redirect_url: str) -> AuthStatus: ...
    def get_status(self) -> AuthStatus: ...
    def logout(self) -> AuthStatus: ...


class LiveAuthService:
    """Real OAuth against Bungie, backed by the local token store."""

    def __init__(
        self,
        settings: Settings,
        manager: OAuthManager,
        *,
        whoami: Callable[[], AccountRef] | None = None,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self._settings = settings
        self._manager = manager
        self._whoami = whoami
        self._on_change = on_change  # drop cached account data when the sign-in changes

    def _require_configured(self) -> None:
        missing = self._settings.missing_credentials
        if missing:
            raise ConfigError(
                f"VaultPilot is not configured: {', '.join(missing)} not set.", hint=SETUP_HINT
            )

    def start_auth(self) -> AuthStartResult:
        self._require_configured()
        url, state = self._manager.start_authorization()
        return {
            "authorize_url": url,
            "state": state,
            "callback_url": self._settings.bungie_redirect_uri,
            "next_steps": [
                "Open authorize_url in a browser and approve access.",
                "The browser is then sent to an address starting with the callback_url. "
                "That page will fail to load — this is expected.",
                "Copy the full address from the browser's address bar and pass it to "
                "auth_complete.",
            ],
        }

    def complete_auth(self, redirect_url: str) -> AuthStatus:
        self._require_configured()
        self._manager.complete_from_redirect(redirect_url.strip())
        if self._on_change:
            self._on_change()
        return self.get_status()

    def get_status(self) -> AuthStatus:
        missing = self._settings.missing_credentials
        if missing:
            return {"state": "not_configured", "missing": missing,  # type: ignore[typeddict-unknown-key]
                    "hint": SETUP_HINT}
        status: dict[str, Any] = dict(self._manager.status())
        if status["state"] == "authenticated" and self._whoami is not None:
            # Prove the token works by asking Bungie who we are.
            try:
                account = self._whoami()
                status["account_display_name"] = account.display_name
                status["platform"] = account.membership_type
                status["verified_with_bungie"] = True
            except VaultPilotError as exc:
                status["verified_with_bungie"] = False
                status["problem"] = f"{exc.code}: {exc}"
                if exc.hint:
                    status["hint"] = exc.hint
        elif status["state"] != "authenticated":
            status["hint"] = "Sign in with `vaultpilot-authorize` or the auth_start tool."
        return status  # type: ignore[return-value]

    def logout(self) -> AuthStatus:
        self._manager.logout()
        if self._on_change:
            self._on_change()
        return {"state": "missing_token"}


class MockAuthService:
    """In-memory mock. No real OAuth, no network, no tokens."""

    def __init__(self) -> None:
        self._authenticated = False

    def start_auth(self) -> AuthStartResult:
        self._authenticated = True
        return {
            "authorize_url": "https://www.bungie.net/en/OAuth/Authorize?client_id=mock&response_type=code",
            "state": "mock-state-123",
            "callback_url": "https://localhost:7777/callback",
        }

    def complete_auth(self, redirect_url: str) -> AuthStatus:
        self._authenticated = True
        return self.get_status()

    def get_status(self) -> AuthStatus:
        if not self._authenticated:
            return {"state": "missing_token"}
        return {"state": "authenticated", "account_display_name": "MockGuardian#1234"}

    def logout(self) -> AuthStatus:
        self._authenticated = False
        return {"state": "missing_token"}
