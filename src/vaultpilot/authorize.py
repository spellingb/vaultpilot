"""Interactive CLI to sign in to Bungie. Run this on your own machine.

    vaultpilot-authorize            # manual paste (default, no TLS cert needed)
    vaultpilot-authorize --serve    # auto loopback (needs an https cert)

Manual mode sidesteps the one awkward part of the loopback flow: Bungie requires
an *https* redirect, which would mean a TLS cert for a local server. Instead you
open the printed URL, approve, and are sent to ``https://localhost:7777/...``,
which fails to load — that is expected. Copy that address from the browser's
address bar and paste it here; VaultPilot pulls the one-time ``code`` out of it.

Tokens are saved under ``VAULTPILOT_HOME`` (default ``~/.vaultpilot``), where
the MCP server finds them no matter which directory it is launched from.
"""

from __future__ import annotations

import argparse
import webbrowser

import httpx

from .auth.callback import parse_callback, wait_for_code
from .bungie.client import BungieClient
from .bungie.profile import ProfileApi
from .config import load_settings
from .envelope import VaultPilotError
from .runtime import build_manifest, build_oauth_manager, configure_logging
from .shaping import shape_account


def main(argv: list[str] | None = None, *, http: httpx.Client | None = None) -> int:
    """Run the sign-in flow. ``http`` is injectable so tests can stand in for Bungie."""
    parser = argparse.ArgumentParser(description="Sign VaultPilot in to Bungie.")
    parser.add_argument("--serve", action="store_true",
                        help="Run a local https callback server instead of manual paste.")
    parser.add_argument("--certfile", help="TLS cert for --serve (https redirect).")
    parser.add_argument("--keyfile", help="TLS key for --serve.")
    parser.add_argument("--no-browser", action="store_true",
                        help="Only print the URL; do not try to open a browser.")
    parser.add_argument("--no-manifest", action="store_true",
                        help="Skip pre-downloading Destiny's item definitions.")
    args = parser.parse_args(argv)

    settings = load_settings()
    configure_logging(settings)
    source = settings.env_file_used or "environment variables only (no .env file found)"
    print(f"Configuration: {source}")
    if settings.missing_credentials:
        print(f"Missing credentials: {', '.join(settings.missing_credentials)}")
        print("Add them to a .env file (copy .env.example) — see the README's Setup section.")
        return 1

    http = http or httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0),
                                follow_redirects=True)
    mgr = build_oauth_manager(settings, http)
    authorize_url, state = mgr.start_authorization()

    print("\nOpen this URL in your browser and approve access:\n")
    print(f"  {authorize_url}\n")
    if not args.no_browser:
        try:
            webbrowser.open(authorize_url)
        except Exception:  # pragma: no cover - environment dependent
            pass

    try:
        if args.serve:
            print(f"Waiting for redirect on {settings.bungie_redirect_uri} ...")
            code = wait_for_code(
                settings.oauth_callback_host, settings.oauth_callback_port, state,
                certfile=args.certfile, keyfile=args.keyfile,
            )
        else:
            print("After approving you are sent to a page that will not load "
                  f"({settings.bungie_redirect_uri}?code=...). That is expected.")
            pasted = input("Paste the full address from the browser's address bar here:\n  ")
            code = parse_callback(pasted.strip(), expected_state=state)

        token = mgr.complete_authorization(code)
    except VaultPilotError as exc:
        print(f"\nSign-in failed: {exc}")
        if exc.hint:
            print(f"  -> {exc.hint}")
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled.")
        return 1

    print(f"\nSigned in. Tokens saved to {settings.token_path}")
    print(f"  access token valid until {token.access_expires_at.isoformat()} "
          "(renewed automatically)")
    if token.refresh_expires_at:
        print(f"  sign-in lasts until {token.refresh_expires_at.isoformat()} "
              "(extended each time it is used)")

    # Prove the whole chain works: API key + token -> who is this?
    try:
        client = BungieClient(settings.bungie_api_key, token_provider=mgr, client=http,
                              user_agent=settings.vaultpilot_user_agent)
        api = ProfileApi(client, preferred_membership_id=settings.bungie_membership_id)
        account = shape_account(api.membership())
        print(f"  Bungie account: {account.display_name} ({account.membership_type})")
    except VaultPilotError as exc:
        print(f"\nSigned in, but a test call to Bungie failed: {exc}")
        if exc.hint:
            print(f"  -> {exc.hint}")
        print("Run `vaultpilot-doctor` for a full check.")
        return 1

    if not args.no_manifest:
        print("\nDownloading Destiny item definitions (one time, a few seconds) ...")
        try:
            status = build_manifest(settings, http).refresh()
            print(f"  ready: {sum(status.tables.values())} definitions, version {status.version}")
        except VaultPilotError as exc:
            print(f"  skipped ({exc}); the server will fetch them on first use.")

    print("\nAll set. Run `vaultpilot-doctor` any time to re-check the setup.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
