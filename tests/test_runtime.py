"""``runtime.build_context`` — the wiring the real server uses."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from conftest import ACCESS_TOKEN, FakeBungie
from vaultpilot.auth.token_store import FileTokenStore, StoredToken
from vaultpilot.config import Settings
from vaultpilot.runtime import build_context, configure_logging
from vaultpilot.tools import registry as r


def test_mock_mode_builds_a_self_contained_context(settings: Settings):
    settings.vaultpilot_mode = "mock"
    ctx = build_context(settings)
    assert ctx.source == "mock" and ctx.manifest is None
    assert r.get_account_summary(ctx)["data"]["account"]["display_name"] == "MockGuardian"


def test_live_wiring_end_to_end(settings: Settings, bungie: FakeBungie):
    """Tokens and definitions are found under VAULTPILOT_HOME, and a tool call works."""
    # build_context wires the real system clock, so the stored sign-in is dated from it.
    issued = datetime.now(UTC)
    FileTokenStore(settings.token_path).save(StoredToken(
        access_token=ACCESS_TOKEN, refresh_token="R",
        access_expires_at=issued + timedelta(hours=1),
        refresh_expires_at=issued + timedelta(days=90)))
    ctx = build_context(settings, http=bungie.client())
    assert ctx.source == "live" and ctx.settings is settings

    vault = r.get_vault(ctx, limit=1)
    assert vault["data"]["capacity"] == 1300
    assert vault["meta"]["manifestVersion"].startswith("fixture.")
    # First use downloaded the definitions into the configured cache folder.
    assert (settings.manifest_dir / "index.json").is_file()
    assert r.auth_status(ctx)["data"]["account_display_name"] == "FixtureGuardian#0042"


def test_building_a_live_context_touches_no_network(settings: Settings, bungie: FakeBungie):
    settings.bungie_api_key = ""
    ctx = build_context(settings, http=bungie.client())
    assert bungie.requests == []
    assert r.auth_status(ctx)["data"]["state"] == "not_configured"
    assert bungie.requests == []


def test_logging_keeps_http_request_lines_out_of_the_log(settings: Settings):
    configure_logging(settings)
    assert logging.getLogger("httpx").level >= logging.WARNING
