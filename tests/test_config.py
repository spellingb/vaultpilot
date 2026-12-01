"""Settings discovery: MCP clients start the server from an arbitrary directory,
so configuration and local state must not depend on the working directory."""

from __future__ import annotations

from pathlib import Path

import pytest

from vaultpilot import config
from vaultpilot.config import load_settings

BUNGIE_VARS = ("BUNGIE_API_KEY", "BUNGIE_CLIENT_ID", "BUNGIE_CLIENT_SECRET",
               "BUNGIE_MEMBERSHIP_ID", "TOKEN_STORE_PATH", "MANIFEST_CACHE_DIR",
               "VAULTPILOT_MODE", "VAULTPILOT_READ_ONLY", "VAULTPILOT_ENV_FILE")


@pytest.fixture
def clean_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """No Bungie variables, an empty cwd, a private home, and no source checkout."""
    for name in BUNGIE_VARS:
        monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    monkeypatch.setenv("VAULTPILOT_HOME", str(home))
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(config, "_checkout_root", lambda: None)
    return tmp_path


def write_env(path: Path, **values: str) -> Path:
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    return path


def test_defaults_without_any_configuration(clean_env: Path):
    settings = load_settings()
    assert settings.env_file_used is None
    assert settings.vaultpilot_mode == "live" and not settings.is_mock
    assert settings.missing_credentials == ["BUNGIE_API_KEY", "BUNGIE_CLIENT_ID",
                                            "BUNGIE_CLIENT_SECRET"]
    assert settings.home_dir == clean_env / "home"
    assert settings.token_path == clean_env / "home" / "tokens.json"
    assert settings.manifest_dir == clean_env / "home" / "manifest"
    assert settings.vaultpilot_read_only is False


def test_env_file_in_the_working_directory(clean_env: Path):
    env = write_env(Path.cwd() / ".env", BUNGIE_API_KEY="k", BUNGIE_CLIENT_ID="1",
                    BUNGIE_CLIENT_SECRET="s")
    settings = load_settings()
    assert settings.env_file_used == env
    assert settings.missing_credentials == []


def test_env_file_in_the_checkout_is_found_from_any_directory(clean_env: Path, monkeypatch):
    """An editable install launched by an MCP client (cwd = /) still finds the repo's .env."""
    repo = clean_env / "repo"
    repo.mkdir()
    env = write_env(repo / ".env", BUNGIE_API_KEY="from-repo")
    monkeypatch.setattr(config, "_checkout_root", lambda: repo)
    settings = load_settings()
    assert settings.env_file_used == env
    assert settings.bungie_api_key == "from-repo"


def test_env_file_in_the_home_folder(clean_env: Path):
    env = write_env(clean_env / "home" / ".env", BUNGIE_API_KEY="from-home")
    assert load_settings().env_file_used == env


def test_search_order_cwd_then_checkout_then_home(clean_env: Path, monkeypatch):
    repo = clean_env / "repo"
    repo.mkdir()
    monkeypatch.setattr(config, "_checkout_root", lambda: repo)
    write_env(clean_env / "home" / ".env", BUNGIE_API_KEY="home")
    assert load_settings().bungie_api_key == "home"
    write_env(repo / ".env", BUNGIE_API_KEY="repo")
    assert load_settings().bungie_api_key == "repo"
    write_env(Path.cwd() / ".env", BUNGIE_API_KEY="cwd")
    assert load_settings().bungie_api_key == "cwd"


def test_explicit_env_file_wins(clean_env: Path, monkeypatch):
    write_env(Path.cwd() / ".env", BUNGIE_API_KEY="cwd")
    chosen = write_env(clean_env / "chosen.env", BUNGIE_API_KEY="chosen")
    monkeypatch.setenv("VAULTPILOT_ENV_FILE", str(chosen))
    settings = load_settings()
    assert settings.bungie_api_key == "chosen" and settings.env_file_used == chosen


def test_real_environment_variables_override_the_env_file(clean_env: Path, monkeypatch):
    write_env(Path.cwd() / ".env", BUNGIE_API_KEY="file")
    monkeypatch.setenv("BUNGIE_API_KEY", "process")
    assert load_settings().bungie_api_key == "process"


def test_state_location_does_not_depend_on_where_the_env_file_was_found(clean_env: Path,
                                                                        monkeypatch):
    """The authorize CLI (run in the repo) and the server (run from /) must agree."""
    write_env(Path.cwd() / ".env", BUNGIE_API_KEY="k")
    from_repo = load_settings().token_path
    monkeypatch.chdir(clean_env)
    assert load_settings().token_path == from_repo == clean_env / "home" / "tokens.json"


def test_relative_paths_resolve_against_home_and_absolute_paths_are_kept(clean_env: Path,
                                                                        monkeypatch):
    monkeypatch.setenv("TOKEN_STORE_PATH", ".tokens.json")
    monkeypatch.setenv("MANIFEST_CACHE_DIR", str(clean_env / "big-disk" / "manifest"))
    settings = load_settings()
    assert settings.token_path == clean_env / "home" / ".tokens.json"
    assert settings.manifest_dir == clean_env / "big-disk" / "manifest"


def test_mode_and_read_only_flags(clean_env: Path, monkeypatch):
    monkeypatch.setenv("VAULTPILOT_MODE", "mock")
    monkeypatch.setenv("VAULTPILOT_READ_ONLY", "true")
    settings = load_settings()
    assert settings.is_mock and settings.vaultpilot_read_only


def test_checkout_root_detects_this_repository():
    root = config._checkout_root()
    assert root is not None and (root / "pyproject.toml").is_file()
