"""OAuth tests — fixtures only, no network, deterministic clock."""

from __future__ import annotations

import os
import stat
import threading
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from vaultpilot.auth.callback import parse_callback
from vaultpilot.auth.manager import OAuthManager
from vaultpilot.auth.oauth import OAuthConfig, build_authorize_url, exchange_code, refresh_tokens
from vaultpilot.auth.token_store import FileTokenStore, StoredToken
from vaultpilot.envelope import AuthError, UpstreamError

T0 = datetime(2026, 6, 25, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
def config():
    return OAuthConfig(
        client_id="cid",
        client_secret="csecret",
        api_key="apikey",
        redirect_uri="https://localhost:7777/callback",
    )


def _token_client(expected_grant: str, *, with_refresh: bool = True,
                  calls: list[dict] | None = None) -> httpx.Client:
    """An httpx.Client whose transport asserts the request and returns a token."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/App/OAuth/Token/")
        assert request.headers["X-API-Key"] == "apikey"
        assert request.headers["Authorization"].startswith("Basic ")
        body = parse_qs(request.content.decode())
        assert body["grant_type"][0] == expected_grant
        if calls is not None:
            calls.append({k: v[0] for k, v in body.items()})
        payload = {
            "access_token": "ACCESS-1",
            "token_type": "Bearer",
            "expires_in": 3600,
            "membership_id": "999",
        }
        if with_refresh:
            payload["refresh_token"] = "REFRESH-1"
            payload["refresh_expires_in"] = 7776000
        return httpx.Response(200, json=payload)

    return httpx.Client(transport=httpx.MockTransport(handler))


def _rejecting_client(status: int, body: dict | str) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(body, dict):
            return httpx.Response(status, json=body)
        return httpx.Response(status, text=body)

    return httpx.Client(transport=httpx.MockTransport(handler))


# --- authorize URL ---

def test_build_authorize_url_sends_only_the_documented_parameters(config):
    url = build_authorize_url(config, state="xyz")
    assert url.startswith("https://www.bungie.net/en/OAuth/Authorize?")
    q = parse_qs(urlparse(url).query)
    # Bungie fixes scope and redirect target in the app's settings; neither is sent.
    assert q == {"client_id": ["cid"], "response_type": ["code"], "state": ["xyz"]}


# --- token exchange + refresh ---

def test_exchange_code(config):
    resp = exchange_code(config, "the-code", client=_token_client("authorization_code"))
    assert resp.access_token == "ACCESS-1"
    assert resp.refresh_token == "REFRESH-1"
    assert resp.membership_id == "999"


def test_refresh_tokens(config):
    resp = refresh_tokens(config, "REFRESH-1", client=_token_client("refresh_token"))
    assert resp.access_token == "ACCESS-1"


@pytest.mark.parametrize(("description", "hint_fragment"), [
    # The real endpoint's reply to a non-numeric client id (observed on www.bungie.net).
    ("Cannot parse client_id", "BUNGIE_CLIENT_ID must be the numeric"),
    ("AuthorizationCodeInvalid", "already used or has expired"),
    ("ApplicationTokenKeyIdDoesNotExist", "do not match a Bungie app"),
    ("something new", "vaultpilot-authorize"),
])
def test_token_endpoint_rejections_become_auth_errors_with_guidance(
        config, description, hint_fragment):
    client = _rejecting_client(400, {"error": "invalid_request",
                                     "error_description": description})
    with pytest.raises(AuthError) as err:
        exchange_code(config, "code", client=client)
    assert description in str(err.value) and "HTTP 400" in str(err.value)
    assert hint_fragment in (err.value.hint or "")
    assert "csecret" not in str(err.value)  # never echo credentials


def test_token_endpoint_non_json_failure_is_still_an_auth_error(config):
    with pytest.raises(AuthError):
        exchange_code(config, "code", client=_rejecting_client(500, "<html>oops</html>"))


def test_token_endpoint_unreachable_is_an_upstream_error(config):
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    with pytest.raises(UpstreamError):
        exchange_code(config, "code",
                      client=httpx.Client(transport=httpx.MockTransport(down)))


def test_token_endpoint_garbage_success_body_is_an_upstream_error(config):
    with pytest.raises(UpstreamError):
        exchange_code(config, "code", client=_rejecting_client(200, {"unexpected": True}))


# --- token store ---

def test_token_store_roundtrip_and_perms(tmp_path, config):
    store = FileTokenStore(tmp_path / "tok.json")
    assert store.load() is None
    resp = exchange_code(config, "c", client=_token_client("authorization_code"))
    token = StoredToken.from_response(resp, T0)
    store.save(token)

    loaded = store.load()
    assert loaded is not None
    assert loaded.access_token == "ACCESS-1"
    assert loaded.access_expires_at == T0 + timedelta(seconds=3600)
    # owner-only perms on POSIX
    mode = stat.S_IMODE(os.stat(tmp_path / "tok.json").st_mode)
    assert mode == 0o600

    store.clear()
    assert store.load() is None


def test_token_store_creates_a_private_folder_and_leaves_no_temp_file(tmp_path):
    store = FileTokenStore(tmp_path / "state" / "tokens.json")
    store.save(StoredToken(access_token="A", access_expires_at=T0))
    assert stat.S_IMODE(os.stat(tmp_path / "state").st_mode) == 0o700
    assert [p.name for p in (tmp_path / "state").iterdir()] == ["tokens.json"]


def test_token_store_overwrite_keeps_owner_only_permissions(tmp_path):
    path = tmp_path / "tok.json"
    store = FileTokenStore(path)
    store.save(StoredToken(access_token="A", access_expires_at=T0))
    os.chmod(path, 0o644)  # someone loosened it
    store.save(StoredToken(access_token="B", access_expires_at=T0))
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert store.load().access_token == "B"


def test_corrupt_token_file_reads_as_not_signed_in(tmp_path):
    path = tmp_path / "tok.json"
    path.write_text("{ not json")
    assert FileTokenStore(path).load() is None


# --- expiry / refresh logic via the manager (injected clock) ---

def _manager(config, tmp_path, *, now, grant, with_refresh=True):
    store = FileTokenStore(tmp_path / "tok.json")
    return OAuthManager(config, store, now=lambda: now,
                        client=_token_client(grant, with_refresh=with_refresh)), store


def test_valid_token_returns_fresh_without_refresh(config, tmp_path):
    mgr, store = _manager(config, tmp_path, now=T0, grant="authorization_code")
    mgr.complete_authorization("code")  # saves ACCESS-1 valid for 1h
    # Same instant: token is fresh, no refresh needed.
    assert mgr.valid_access_token() == "ACCESS-1"


def _seed(store: FileTokenStore, *, refresh_days: int = 90) -> None:
    """An already-expired access token with a refresh token valid for ``refresh_days``."""
    store.save(StoredToken(
        access_token="OLD",
        refresh_token="REFRESH-0",
        access_expires_at=T0,
        refresh_expires_at=T0 + timedelta(days=refresh_days),
        membership_id="999",
    ))


def test_expired_access_triggers_refresh(config, tmp_path):
    store = FileTokenStore(tmp_path / "tok.json")
    _seed(store)
    later = T0 + timedelta(hours=2)
    calls: list[dict] = []
    mgr = OAuthManager(config, store, now=lambda: later,
                       client=_token_client("refresh_token", calls=calls))
    assert mgr.valid_access_token() == "ACCESS-1"  # refreshed
    assert calls == [{"grant_type": "refresh_token", "refresh_token": "REFRESH-0"}]
    saved = store.load()
    assert saved.access_token == "ACCESS-1"  # persisted
    assert saved.refresh_token == "REFRESH-1"  # the rotated refresh token is kept
    assert saved.access_expires_at == later + timedelta(hours=1)


def test_refresh_response_without_a_new_refresh_token_keeps_the_old_one(config, tmp_path):
    store = FileTokenStore(tmp_path / "tok.json")
    _seed(store)
    mgr = OAuthManager(config, store, now=lambda: T0 + timedelta(hours=2),
                       client=_token_client("refresh_token", with_refresh=False))
    mgr.valid_access_token()
    saved = store.load()
    assert saved.refresh_token == "REFRESH-0"
    assert saved.refresh_expires_at == T0 + timedelta(days=90)


def test_access_token_is_refreshed_slightly_before_it_expires(config, tmp_path):
    store = FileTokenStore(tmp_path / "tok.json")
    _seed(store)
    calls: list[dict] = []
    almost = T0 - timedelta(seconds=30)  # 30s of life left: not enough for a slow request
    mgr = OAuthManager(config, store, now=lambda: almost,
                       client=_token_client("refresh_token", calls=calls))
    assert mgr.valid_access_token() == "ACCESS-1"
    assert len(calls) == 1


def test_force_refresh_ignores_local_expiry(config, tmp_path):
    mgr, store = _manager(config, tmp_path, now=T0, grant="authorization_code")
    mgr.complete_authorization("code")
    forced = OAuthManager(config, store, now=lambda: T0,
                          client=_token_client("refresh_token"))
    assert forced.force_refresh() == "ACCESS-1"


def test_missing_token_raises(config, tmp_path):
    mgr = OAuthManager(config, FileTokenStore(tmp_path / "none.json"), now=lambda: T0)
    with pytest.raises(AuthError) as err:
        mgr.valid_access_token()
    assert "vaultpilot-authorize" in (err.value.hint or "")
    with pytest.raises(AuthError):
        mgr.force_refresh()


def test_dead_refresh_token_requires_reauth(config, tmp_path):
    store = FileTokenStore(tmp_path / "tok.json")
    _seed(store, refresh_days=1)
    way_later = T0 + timedelta(days=400)
    mgr = OAuthManager(config, store, now=lambda: way_later)
    with pytest.raises(AuthError):
        mgr.valid_access_token()


def test_revoked_refresh_token_surfaces_as_auth_error_and_keeps_the_file(config, tmp_path):
    store = FileTokenStore(tmp_path / "tok.json")
    _seed(store)
    mgr = OAuthManager(config, store, now=lambda: T0 + timedelta(hours=2),
                       client=_rejecting_client(400, {
                           "error": "invalid_grant",
                           "error_description": "AuthorizationRecordRevoked"}))
    with pytest.raises(AuthError):
        mgr.valid_access_token()
    assert store.load().refresh_token == "REFRESH-0"  # nothing was thrown away


def test_token_file_replaced_by_the_cli_is_picked_up_without_a_restart(config, tmp_path):
    mgr, store = _manager(config, tmp_path, now=T0, grant="authorization_code")
    mgr.complete_authorization("code")
    store.save(StoredToken(access_token="FROM-CLI", access_expires_at=T0 + timedelta(hours=1)))
    assert mgr.valid_access_token() == "FROM-CLI"


def test_concurrent_callers_refresh_only_once(config, tmp_path):
    """Bungie rotates the refresh token on use, so parallel refreshes must not race."""
    store = FileTokenStore(tmp_path / "tok.json")
    _seed(store)
    clock = {"now": T0 + timedelta(hours=2)}
    calls: list[dict] = []
    mgr = OAuthManager(config, store, now=lambda: clock["now"],
                       client=_token_client("refresh_token", calls=calls))
    results: list[str] = []
    threads = [threading.Thread(target=lambda: results.append(mgr.valid_access_token()))
               for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == ["ACCESS-1"] * 8
    assert len(calls) == 1


# --- status / logout ---

def test_status_never_contains_token_values(config, tmp_path):
    mgr, store = _manager(config, tmp_path, now=T0, grant="authorization_code")
    assert mgr.status() == {"state": "missing_token"}
    mgr.complete_authorization("code")
    status = mgr.status()
    assert status["state"] == "authenticated" and status["refreshes_automatically"] is True
    assert status["bungie_membership_id"] == "999"  # short ids are shown whole
    assert "ACCESS-1" not in str(status) and "REFRESH-1" not in str(status)


def test_status_masks_long_ids_and_reports_expiry(config, tmp_path):
    store = FileTokenStore(tmp_path / "tok.json")
    store.save(StoredToken(access_token="A", refresh_token="R", access_expires_at=T0,
                           refresh_expires_at=T0 + timedelta(days=1),
                           membership_id="1234567890"))
    fresh = OAuthManager(config, store, now=lambda: T0 + timedelta(hours=1))
    assert fresh.status()["state"] == "authenticated"  # access expired, but refreshable
    assert fresh.status()["bungie_membership_id"] == "...7890"
    stale = OAuthManager(config, store, now=lambda: T0 + timedelta(days=2))
    assert stale.status()["state"] == "expired"


def test_logout_removes_the_token_file(config, tmp_path):
    mgr, store = _manager(config, tmp_path, now=T0, grant="authorization_code")
    mgr.complete_authorization("code")
    mgr.logout()
    assert store.load() is None and mgr.status() == {"state": "missing_token"}


# --- redirect handling ---

def test_complete_from_redirect_checks_state_and_exchanges_the_code(config, tmp_path):
    calls: list[dict] = []
    store = FileTokenStore(tmp_path / "tok.json")
    mgr = OAuthManager(config, store, now=lambda: T0,
                       client=_token_client("authorization_code", calls=calls))
    with pytest.raises(AuthError):  # nothing in progress yet
        mgr.complete_from_redirect("https://localhost:7777/callback?code=abc&state=x")

    url, state = mgr.start_authorization()
    assert f"state={state}" in url
    with pytest.raises(AuthError):  # someone else's state
        mgr.complete_from_redirect("https://localhost:7777/callback?code=abc&state=WRONG")
    assert store.load() is None

    mgr.complete_from_redirect(f"https://localhost:7777/callback?code=abc&state={state}")
    assert calls == [{"grant_type": "authorization_code", "code": "abc"}]
    assert store.load().access_token == "ACCESS-1"
    with pytest.raises(AuthError):  # the state is single-use
        mgr.complete_from_redirect(f"https://localhost:7777/callback?code=abc&state={state}")


def test_parse_callback_extracts_code():
    code = parse_callback("/callback?code=abc123&state=S", expected_state="S")
    assert code == "abc123"


def test_parse_callback_full_url():
    code = parse_callback("https://localhost:7777/callback?code=z&state=S", expected_state="S")
    assert code == "z"


def test_parse_callback_state_mismatch():
    with pytest.raises(AuthError):
        parse_callback("/callback?code=abc&state=WRONG", expected_state="S")


def test_parse_callback_bungie_error():
    with pytest.raises(AuthError):
        parse_callback("/callback?error=access_denied&state=S", expected_state="S")


def test_parse_callback_rejects_text_that_is_not_a_redirect():
    for pasted in ("I approved it!", "abc123", "https://localhost:7777/callback"):
        with pytest.raises(AuthError) as err:
            parse_callback(pasted, expected_state="S")
        assert "not the address Bungie redirected to" in str(err.value)
        assert "code=" in (err.value.hint or "")
    with pytest.raises(AuthError):
        parse_callback("https://localhost:7777/callback?state=S", expected_state="S")
