"""Wiring: build the ``ToolContext`` the tools run against.

Live mode (the default) assembles the real stack — token store, OAuth manager,
Bungie client, manifest cache, profile service. Mock mode
(``VAULTPILOT_MODE=mock``) serves canned data with no network at all.

Nothing here talks to the network: building a live context with missing
credentials succeeds, and the tools then answer with setup instructions.
"""

from __future__ import annotations

import logging
from datetime import timedelta

import httpx

from .auth.manager import OAuthManager
from .auth.oauth import OAuthConfig
from .auth.token_store import FileTokenStore
from .bungie.client import BungieClient
from .bungie.manifest import Manifest
from .bungie.profile import ProfileApi
from .config import Settings
from .services import LiveAuthService, LiveProfileService, RuleBasedRecommendationEngine
from .tools.registry import ToolContext, build_default_context


def configure_logging(settings: Settings) -> None:
    """Log to stderr (stdout carries the MCP protocol), keeping HTTP chatter quiet."""
    level = getattr(logging, settings.log_level.upper(), logging.INFO)
    logging.basicConfig(level=level, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    # httpx logs every request URL at INFO; that is noise at best.
    logging.getLogger("httpx").setLevel(max(level, logging.WARNING))
    logging.getLogger("httpcore").setLevel(max(level, logging.WARNING))


def build_oauth_manager(settings: Settings, http: httpx.Client | None = None) -> OAuthManager:
    config = OAuthConfig(
        client_id=settings.bungie_client_id,
        client_secret=settings.bungie_client_secret,
        api_key=settings.bungie_api_key,
        redirect_uri=settings.bungie_redirect_uri,
    )
    return OAuthManager(config, FileTokenStore(settings.token_path), client=http)


def build_manifest(settings: Settings, http: httpx.Client | None = None) -> Manifest:
    return Manifest(
        settings.manifest_dir,
        http=http,
        language=settings.manifest_language,
        check_interval=timedelta(hours=settings.manifest_check_interval_hours),
        user_agent=settings.vaultpilot_user_agent,
    )


def build_context(settings: Settings, *, http: httpx.Client | None = None) -> ToolContext:
    """The context for ``settings.vaultpilot_mode``. ``http`` is injectable for tests."""
    if settings.is_mock:
        return build_default_context()

    http = http or httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0),
                                follow_redirects=True)
    oauth = build_oauth_manager(settings, http)
    client = BungieClient(settings.bungie_api_key, token_provider=oauth, client=http,
                          user_agent=settings.vaultpilot_user_agent)
    manifest = build_manifest(settings, http)
    api = ProfileApi(client, preferred_membership_id=settings.bungie_membership_id)
    profile = LiveProfileService(client, api, manifest)
    auth = LiveAuthService(settings, oauth, whoami=profile.whoami, on_change=api.forget)
    return ToolContext(
        auth_service=auth,
        profile_service=profile,
        recommendation_engine=RuleBasedRecommendationEngine(profile),
        source="live",
        manifest=manifest,
        settings=settings,
    )
