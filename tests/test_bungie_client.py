"""The Bungie Platform client: headers, envelope decoding, error mapping, retries.

Error shapes mirror what the live API returns (verified against www.bungie.net):
failures are a JSON envelope delivered with HTTP 500, unknown paths are HTML.
"""

from __future__ import annotations

import httpx
import pytest

from conftest import ACCESS_TOKEN, API_KEY, FakeBungie, platform_error, platform_ok
from vaultpilot.bungie.client import BungieClient, error_from_payload
from vaultpilot.envelope import (
    AuthError,
    ConfigError,
    InvalidInputError,
    NotFoundError,
    RateLimitError,
    UpstreamError,
)

MEMBERSHIPS = "/User/GetMembershipsForCurrentUser/"


def test_sends_api_key_bearer_token_and_user_agent(client: BungieClient, bungie: FakeBungie):
    response = client.get(MEMBERSHIPS)
    assert response["primaryMembershipId"]
    sent = bungie.requests[-1]
    assert sent.headers["X-API-Key"] == API_KEY
    assert sent.headers["Authorization"] == f"Bearer {ACCESS_TOKEN}"
    assert sent.headers["User-Agent"].startswith("VaultPilot/")


def test_unauthenticated_calls_send_no_token(client: BungieClient, bungie: FakeBungie):
    bungie.queue("Milestones", platform_ok({"1": {}}))
    client.get("/Destiny2/Milestones/", auth=False)
    assert "Authorization" not in bungie.requests[-1].headers


def test_missing_api_key_is_a_config_error_before_any_request(bungie: FakeBungie, oauth):
    client = BungieClient("", token_provider=oauth, client=bungie.client())
    with pytest.raises(ConfigError):
        client.get(MEMBERSHIPS)
    assert bungie.requests == []


def test_invalid_api_key_maps_to_config_error(bungie: FakeBungie, oauth):
    client = BungieClient("wrong-key", token_provider=oauth, client=bungie.client())
    with pytest.raises(ConfigError) as err:
        client.get(MEMBERSHIPS)
    assert err.value.bungie_status == "ApiInvalidOrExpiredKey"
    assert "BUNGIE_API_KEY" in (err.value.hint or "")


@pytest.mark.parametrize(("status", "expected"), [
    ("AccessNotPermittedByApplicationScope", AuthError),
    ("DestinyPrivacyRestriction", AuthError),
    ("AuthorizationRecordRevoked", AuthError),
    ("RefreshTokenExpired", AuthError),
    ("DestinyAccountNotFound", NotFoundError),
    ("DestinyItemNotFound", NotFoundError),
    ("UserCannotResolveCentralAccount", NotFoundError),
    ("ParameterInvalidRange", InvalidInputError),
    ("PerEndpointRequestThrottleExceeded", RateLimitError),
    ("SystemDisabled", UpstreamError),
    ("DestinyNoRoomInDestination", UpstreamError),
    ("SomethingBungieAddsNextYear", UpstreamError),
])
def test_error_status_mapping(status: str, expected: type):
    exc = error_from_payload({"ErrorCode": 1234, "ErrorStatus": status, "Message": "m"})
    assert type(exc) is expected
    assert exc.bungie_status == status


def test_scope_error_tells_the_user_which_permission_to_enable():
    exc = error_from_payload({"ErrorStatus": "AccessNotPermittedByApplicationScope"})
    assert "Move or equip Destiny gear" in (exc.hint or "")


def test_real_responses_for_accounts_that_do_not_exist():
    """Payloads copied from the live API (HTTP 500 with a JSON envelope)."""
    missing = error_from_payload({
        "ErrorCode": 217, "ThrottleSeconds": 0, "ErrorStatus": "UserCannotResolveCentralAccount",
        "Message": "We couldn't find the account you're looking for. The account may not "
                   "exist, or we may be experiencing technical difficulties.",
        "MessageData": {}})
    assert isinstance(missing, NotFoundError)
    assert "couldn't find the account" in str(missing)

    malformed = error_from_payload({
        "ErrorCode": 8, "ThrottleSeconds": 0, "ErrorStatus": "ParameterInvalidRange",
        "Message": "One or more parameters are outside the range of valid values.  Please "
                   "correct them, and try again.",
        "MessageData": {"destinyMembershipId": "Not a valid Destiny membership ID"}})
    assert isinstance(malformed, InvalidInputError)
    # Bungie names the offending parameter in MessageData; that must reach the reader.
    assert "destinyMembershipId: Not a valid Destiny membership ID" in str(malformed)


def test_origin_header_rejection_points_at_the_app_setting():
    exc = error_from_payload({"ErrorStatus": "OriginHeaderDoesNotMatchKey"})
    assert isinstance(exc, ConfigError) and "Origin Header" in (exc.hint or "")


def test_maintenance_has_a_plain_message():
    exc = error_from_payload({"ErrorStatus": "SystemDisabled", "Message": "..."})
    assert "maintenance" in str(exc)


def test_error_envelope_with_http_500_is_decoded(client: BungieClient, bungie: FakeBungie):
    bungie.queue("GetMemberships", platform_error(1601, "DestinyAccountNotFound", http=500))
    with pytest.raises(NotFoundError):
        client.get(MEMBERSHIPS)


def test_html_error_page_becomes_upstream_error(client: BungieClient):
    with pytest.raises(UpstreamError) as err:
        client.get("/Destiny2/NoSuchEndpoint/")
    assert "HTTP 404" in str(err.value)


def test_short_throttle_is_waited_out_and_retried(bungie: FakeBungie, oauth):
    slept: list[float] = []
    client = BungieClient(API_KEY, token_provider=oauth, client=bungie.client(),
                          sleep=slept.append)
    bungie.queue("GetMemberships", platform_error(
        36, "ThrottleLimitExceededMomentarily", throttle=2))
    assert client.get(MEMBERSHIPS)["primaryMembershipId"]
    assert slept == [2.0]


def test_long_throttle_is_reported_not_slept_through(client: BungieClient, bungie: FakeBungie):
    bungie.queue("GetMemberships", platform_error(
        35, "ThrottleLimitExceededMinutes", throttle=120))
    with pytest.raises(RateLimitError) as err:
        client.get(MEMBERSHIPS)
    assert err.value.retry_after == 120


def test_rejected_token_triggers_one_refresh_then_succeeds(
        client: BungieClient, bungie: FakeBungie, token_store):
    # Bungie no longer accepts the stored token although it looks unexpired locally.
    bungie.valid_tokens = set()

    def accept_after_refresh(request: httpx.Request) -> httpx.Response:
        response = FakeBungie._token(bungie, request)
        bungie.valid_tokens = {ACCESS_TOKEN}
        return response

    bungie._token = accept_after_refresh  # type: ignore[method-assign]
    assert client.get(MEMBERSHIPS)["primaryMembershipId"]
    assert len(bungie.calls("OAuth/Token")) == 1
    assert token_store.load().refresh_token == "REFRESH-NEW"


def test_token_still_rejected_after_refresh_is_an_auth_error(
        client: BungieClient, bungie: FakeBungie):
    bungie.valid_tokens = set()
    with pytest.raises(AuthError) as err:
        client.get(MEMBERSHIPS)
    assert "vaultpilot-authorize" in (err.value.hint or "")
    assert len(bungie.calls("OAuth/Token")) == 1  # refreshed once, not in a loop


def test_get_retries_transport_errors(bungie: FakeBungie, oauth):
    attempts = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        if "GetMemberships" in request.url.path:
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise httpx.ConnectError("boom", request=request)
        return bungie.handle(request)

    client = BungieClient(API_KEY, token_provider=oauth,
                          client=httpx.Client(transport=httpx.MockTransport(flaky)),
                          sleep=lambda _s: None)
    assert client.get(MEMBERSHIPS)["primaryMembershipId"]
    assert attempts["n"] == 3


def test_post_is_never_retried_after_a_transport_error(bungie: FakeBungie, oauth):
    """A write that timed out may have been applied; replaying it is not safe."""
    attempts = {"n": 0}

    def dead(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        raise httpx.ReadTimeout("timeout", request=request)

    client = BungieClient(API_KEY, token_provider=oauth,
                          client=httpx.Client(transport=httpx.MockTransport(dead)),
                          sleep=lambda _s: None)
    with pytest.raises(UpstreamError) as err:
        client.post("/Destiny2/Actions/Items/TransferItem/", json={})
    assert attempts["n"] == 1
    assert "may or may not have been applied" in str(err.value)
