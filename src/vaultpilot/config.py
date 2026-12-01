"""Environment / settings loading.

Values come from environment variables and an optional ``.env`` file. MCP clients
launch the server from an arbitrary working directory, so nothing here depends on
the cwd being the project folder:

- The ``.env`` file is looked up in order: ``$VAULTPILOT_ENV_FILE``, ``./.env``,
  the source checkout's ``.env`` (editable installs), then ``$VAULTPILOT_HOME/.env``.
- Local state (OAuth tokens, the manifest cache) lives under ``$VAULTPILOT_HOME``
  (default ``~/.vaultpilot``), so the authorize CLI and the server always agree on
  where it is. Relative ``TOKEN_STORE_PATH`` / ``MANIFEST_CACHE_DIR`` values are
  resolved against that directory; absolute values are used as given.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from pydantic import PrivateAttr
from pydantic_settings import BaseSettings, SettingsConfigDict

ENV_FILE_VAR = "VAULTPILOT_ENV_FILE"
HOME_VAR = "VAULTPILOT_HOME"

REQUIRED_CREDENTIALS = ("bungie_api_key", "bungie_client_id", "bungie_client_secret")


def default_home() -> Path:
    """Directory holding VaultPilot's local state (tokens, manifest cache)."""
    override = os.environ.get(HOME_VAR)
    return Path(override).expanduser() if override else Path.home() / ".vaultpilot"


def _checkout_root() -> Path | None:
    """The repo root when running from a source checkout / editable install."""
    root = Path(__file__).resolve().parents[2]
    return root if (root / "pyproject.toml").is_file() else None


def find_env_file() -> Path | None:
    """Locate the ``.env`` file to load, or ``None`` if there is none."""
    explicit = os.environ.get(ENV_FILE_VAR)
    if explicit:
        return Path(explicit).expanduser()
    candidates = [Path.cwd() / ".env"]
    root = _checkout_root()
    if root is not None:
        candidates.append(root / ".env")
    candidates.append(default_home() / ".env")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file_encoding="utf-8", extra="ignore")

    # --- Bungie credentials (required in live mode) ---
    bungie_api_key: str = ""
    bungie_client_id: str = ""
    bungie_client_secret: str = ""

    # --- OAuth ---
    # NOTE: Bungie does NOT accept a dynamic `scope` parameter in the authorize
    # URL — granted scope is fixed by the app's checkboxes. This is documentation
    # only. VaultPilot is read + act, so the app must have BOTH read and
    # move/equip scopes enabled.
    bungie_redirect_uri: str = "https://localhost:7777/callback"
    bungie_oauth_scope: str = "ReadDestinyInventoryAndVault,MoveEquipDestinyItems"
    oauth_callback_host: str = "localhost"
    oauth_callback_port: int = 7777

    # Optional: pin the Destiny membership to use when the Bungie account has
    # several unlinked platform accounts. Normally auto-detected.
    bungie_membership_id: str = ""

    # --- Local storage (relative paths resolve against VAULTPILOT_HOME) ---
    token_store_path: str = "tokens.json"
    manifest_cache_dir: str = "manifest"
    manifest_language: str = "en"
    # How often to ask Bungie whether a newer manifest exists.
    manifest_check_interval_hours: float = 6.0

    # --- Behaviour ---
    # "live" talks to Bungie; "mock" serves canned data (demos / development).
    vaultpilot_mode: Literal["live", "mock"] = "live"
    # When true the transfer/equip tools are not registered at all.
    vaultpilot_read_only: bool = False
    # Sent as the User-Agent on Bungie requests.
    vaultpilot_user_agent: str = ""

    # --- Server ---
    mcp_server_name: str = "vaultpilot"
    log_level: str = "INFO"

    _env_file_used: Path | None = PrivateAttr(default=None)

    # --- derived -----------------------------------------------------------

    @property
    def env_file_used(self) -> Path | None:
        """The ``.env`` file these settings were loaded from, if any."""
        return self._env_file_used

    @property
    def home_dir(self) -> Path:
        return default_home()

    def _resolve(self, value: str) -> Path:
        path = Path(value).expanduser()
        return path if path.is_absolute() else self.home_dir / path

    @property
    def token_path(self) -> Path:
        return self._resolve(self.token_store_path)

    @property
    def manifest_dir(self) -> Path:
        return self._resolve(self.manifest_cache_dir)

    @property
    def missing_credentials(self) -> list[str]:
        """Names (as env vars) of required credentials that are not set."""
        return [name.upper() for name in REQUIRED_CREDENTIALS if not getattr(self, name)]

    @property
    def is_mock(self) -> bool:
        return self.vaultpilot_mode == "mock"


def load_settings() -> Settings:
    """Load settings from the environment and the discovered ``.env`` file."""
    env_file = find_env_file()
    settings = Settings(_env_file=env_file)  # type: ignore[call-arg]
    settings._env_file_used = env_file if env_file and env_file.is_file() else None
    return settings
