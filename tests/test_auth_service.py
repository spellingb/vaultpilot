"""The live auth service (sign-in tools) and the setup doctor."""

from __future__ import annotations

import re
from datetime import timedelta

import pytest

from conftest import ACCESS_TOKEN, NOW, FakeBungie, platform_error
from vaultpilot import authorize, doctor
from vaultpilot.auth.token_store import StoredToken
from vaultpilot.envelope import AuthError, ConfigError
from vaultpilot.tools import registry as r
from vaultpilot.tools.registry import ToolContext

# --- auth_status ---


def test_status_verifies_the_token_with_bungie(live_ctx: ToolContext, bungie: FakeBungie):
    data = r.auth_status(live_ctx)["data"]
    assert data["state"] == "authenticated"
    assert data["verified_with_bungie"] is True
    assert data["account_display_name"] == "FixtureGuardian#0042"
    assert data["platform"] == "steam"
    assert len(bungie.calls("GetMembershipsForCurrentUser")) == 1


def test_status_when_not_configured(live_ctx: ToolContext):
    live_ctx.settings.bungie_client_secret = ""
    data = r.auth_status(live_ctx)["data"]
    assert data["state"] == "not_configured"
    assert data["missing"] == ["BUNGIE_CLIENT_SECRET"]
    assert "bungie.net" in data["hint"]


def test_status_when_not_signed_in(live_ctx: ToolContext, token_store):
    token_store.clear()
    data = r.auth_status(live_ctx)["data"]
    assert data["state"] == "missing_token"
    assert "vaultpilot-authorize" in data["hint"]


def test_status_when_the_sign_in_has_lapsed(live_ctx: ToolContext, token_store):
    token_store.save(StoredToken(access_token="OLD", refresh_token="R",
                                 access_expires_at=NOW - timedelta(days=100),
                                 refresh_expires_at=NOW - timedelta(days=10)))
    assert r.auth_status(live_ctx)["data"]["state"] == "expired"


def test_status_reports_a_token_that_bungie_rejects(live_ctx: ToolContext, bungie: FakeBungie):
    # Looks fine locally, but Bungie no longer honours it (e.g. access was revoked).
    bungie.valid_tokens = set()
    data = r.auth_status(live_ctx)["data"]
    assert data["state"] == "authenticated"
    assert data["verified_with_bungie"] is False
    assert data["problem"].startswith("auth_error")
    assert "vaultpilot-authorize" in data["hint"]


# --- auth_start / auth_complete / auth_logout ---

def test_sign_in_flow_through_the_tools(live_ctx: ToolContext, bungie: FakeBungie, token_store):
    token_store.clear()
    start = r.auth_start(live_ctx)["data"]
    assert start["authorize_url"].startswith(
        "https://www.bungie.net/en/OAuth/Authorize?client_id=12345&response_type=code&state=")
    assert start["callback_url"] == "https://localhost:7777/callback"
    assert len(start["next_steps"]) == 3

    with pytest.raises(AuthError):
        r.auth_complete(live_ctx, "https://localhost:7777/callback?code=abc&state=forged")
    assert token_store.load() is None

    done = r.auth_complete(
        live_ctx, f"  https://localhost:7777/callback?code=abc&state={start['state']}\n")
    assert done["data"]["state"] == "authenticated"
    assert done["data"]["account_display_name"] == "FixtureGuardian#0042"
    assert token_store.load().access_token == ACCESS_TOKEN
    assert "abc" not in str(done) and ACCESS_TOKEN not in str(done)


def test_auth_complete_without_auth_start(live_ctx: ToolContext):
    with pytest.raises(AuthError) as err:
        r.auth_complete(live_ctx, "https://localhost:7777/callback?code=abc&state=x")
    assert "auth_start" in (err.value.hint or "")


def test_auth_start_needs_credentials(live_ctx: ToolContext):
    live_ctx.settings.bungie_api_key = ""
    with pytest.raises(ConfigError):
        r.auth_start(live_ctx)


def test_logout_forgets_the_account(live_ctx: ToolContext, bungie: FakeBungie, token_store):
    r.get_account_summary(live_ctx)
    assert r.auth_logout(live_ctx)["data"] == {"state": "missing_token"}
    assert token_store.load() is None
    with pytest.raises(AuthError):
        r.get_account_summary(live_ctx)  # nothing is served from a cache after sign-out


def test_signing_in_as_someone_else_drops_cached_account_data(live_ctx: ToolContext,
                                                              bungie: FakeBungie):
    r.get_account_summary(live_ctx)
    start = r.auth_start(live_ctx)["data"]
    r.auth_complete(live_ctx, f"https://localhost:7777/callback?code=c&state={start['state']}")
    r.get_account_summary(live_ctx)
    assert len(bungie.calls("GetMembershipsForCurrentUser")) >= 2


# --- doctor ---

def _doctor(live_ctx: ToolContext, capsys, *, download: bool = True) -> tuple[bool, str]:
    report = doctor.Report()
    doctor.run_checks(live_ctx.settings, live_ctx, report, download=download)
    return report.failed, capsys.readouterr().out


def test_doctor_passes_on_a_working_setup(live_ctx: ToolContext, capsys):
    failed, out = _doctor(live_ctx, capsys)
    assert not failed, out
    assert "FixtureGuardian#0042 on steam" in out
    assert "Warlock 2008, Titan 1970" in out
    assert "vault 8/1300" in out
    assert "2 quests/bounties, 5 milestones, 11 triumphs" in out
    assert "FAIL" not in out
    assert "ACCESS-LIVE" not in out


def test_doctor_points_at_missing_credentials_first(live_ctx: ToolContext, capsys):
    live_ctx.settings.bungie_api_key = ""
    failed, out = _doctor(live_ctx, capsys)
    assert failed
    assert "not set: BUNGIE_API_KEY" in out
    assert "definitions cached" in out  # the public part is still checked
    assert "[skip] Sign-in and account checks" in out


def test_doctor_says_to_authorize_when_not_signed_in(live_ctx: ToolContext, capsys,
                                                     token_store):
    token_store.clear()
    failed, out = _doctor(live_ctx, capsys)
    assert failed
    assert "missing_token" in out and "vaultpilot-authorize" in out
    assert "[skip] Account and inventory checks" in out


def test_doctor_explains_a_missing_inventory_permission(live_ctx: ToolContext, capsys,
                                                        bungie: FakeBungie):
    bungie.profile["profileInventory"] = {"privacy": 2}
    failed, out = _doctor(live_ctx, capsys)
    assert failed
    assert "[ ok ] Characters" in out  # public data still works
    assert "[FAIL] Vault and inventory" in out
    assert "Read your Destiny 2 information" in out


def test_doctor_reports_bungie_being_down(live_ctx: ToolContext, capsys, bungie: FakeBungie):
    bungie.queue("/Profile/", *[platform_error(5, "SystemDisabled")] * 12)
    failed, out = _doctor(live_ctx, capsys)
    assert failed and "maintenance" in out


def test_doctor_flags_a_non_numeric_client_id(live_ctx: ToolContext, capsys):
    live_ctx.settings.bungie_client_id = "my-app"
    _, out = _doctor(live_ctx, capsys)
    assert "BUNGIE_CLIENT_ID should be a number" in out


def test_doctor_main_exits_nonzero_when_unconfigured(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("VAULTPILOT_HOME", str(tmp_path))
    monkeypatch.setenv("VAULTPILOT_ENV_FILE", str(tmp_path / "none.env"))
    for name in ("BUNGIE_API_KEY", "BUNGIE_CLIENT_ID", "BUNGIE_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    assert doctor.main(["--no-download"]) == 1
    out = capsys.readouterr().out
    assert "Not ready yet" in out


def test_doctor_main_in_mock_mode_prints_client_configuration(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("VAULTPILOT_HOME", str(tmp_path))
    monkeypatch.setenv("VAULTPILOT_ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.setenv("VAULTPILOT_MODE", "mock")
    assert doctor.main([]) == 0
    out = capsys.readouterr().out
    assert "claude mcp add vaultpilot" in out and '"mcpServers"' in out


def test_authorize_cli_stops_early_without_credentials(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("VAULTPILOT_HOME", str(tmp_path))
    monkeypatch.setenv("VAULTPILOT_ENV_FILE", str(tmp_path / "none.env"))
    for name in ("BUNGIE_API_KEY", "BUNGIE_CLIENT_ID", "BUNGIE_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    assert authorize.main(["--no-browser"]) == 1
    assert "Missing credentials: BUNGIE_API_KEY" in capsys.readouterr().out


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    """Credentials via the environment, state in a temp home, a predictable state nonce."""
    monkeypatch.setenv("VAULTPILOT_HOME", str(tmp_path))
    monkeypatch.setenv("VAULTPILOT_ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.setenv("BUNGIE_API_KEY", "test-api-key")
    monkeypatch.setenv("BUNGIE_CLIENT_ID", "12345")
    monkeypatch.setenv("BUNGIE_CLIENT_SECRET", "shh")
    monkeypatch.setattr("vaultpilot.auth.manager.generate_state", lambda: "STATE123")
    return tmp_path


def test_authorize_cli_full_flow(cli_env, monkeypatch, capsys, bungie: FakeBungie):
    pasted = "https://localhost:7777/callback?code=one-time-code&state=STATE123"
    monkeypatch.setattr("builtins.input", lambda _prompt="": pasted)
    assert authorize.main(["--no-browser"], http=bungie.client()) == 0

    out = capsys.readouterr().out
    assert "client_id=12345&response_type=code&state=STATE123" in out
    assert f"Tokens saved to {cli_env / 'tokens.json'}" in out
    assert "Bungie account: FixtureGuardian#0042 (steam)" in out
    assert re.search(r"ready: \d+ definitions, version fixture\.", out)
    assert ACCESS_TOKEN not in out and "one-time-code" not in out and "shh" not in out
    # The server will find both the token and the definitions in the same home folder.
    assert (cli_env / "tokens.json").is_file()
    assert (cli_env / "manifest" / "index.json").is_file()
    exchange = bungie.calls("OAuth/Token")[0]
    assert b"code=one-time-code" in exchange.content


def test_authorize_cli_rejects_a_pasted_url_with_the_wrong_state(cli_env, monkeypatch, capsys,
                                                                bungie: FakeBungie):
    monkeypatch.setattr("builtins.input",
                        lambda _prompt="": "https://localhost:7777/callback?code=c&state=EVIL")
    assert authorize.main(["--no-browser", "--no-manifest"], http=bungie.client()) == 1
    assert "State mismatch" in capsys.readouterr().out
    assert not (cli_env / "tokens.json").exists()
    assert bungie.calls("OAuth/Token") == []


def test_authorize_cli_explains_a_rejected_code(cli_env, monkeypatch, capsys,
                                                bungie: FakeBungie):
    import httpx

    bungie.queue("OAuth/Token", httpx.Response(400, json={
        "error": "invalid_grant", "error_description": "AuthorizationCodeInvalid"}))
    monkeypatch.setattr(
        "builtins.input",
        lambda _prompt="": "https://localhost:7777/callback?code=stale&state=STATE123")
    assert authorize.main(["--no-browser", "--no-manifest"], http=bungie.client()) == 1
    out = capsys.readouterr().out
    assert "Sign-in failed" in out and "already used or has expired" in out
    assert not (cli_env / "tokens.json").exists()
