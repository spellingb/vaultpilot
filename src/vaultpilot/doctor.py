"""``vaultpilot-doctor`` — check a VaultPilot setup end to end, one step at a time.

Each step exercises a real piece of the chain (configuration -> Bungie
reachability -> definitions cache -> sign-in -> account -> inventory) and prints
what it found. The first failing step says what to fix; steps that depend on it
are skipped. Nothing is modified: every call is a read.

Exit status is 0 when everything needed for the read tools works.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import json
import os
import platform
import sys
from collections.abc import Callable
from pathlib import Path

from . import __version__
from .config import ENV_FILE_VAR, Settings, load_settings
from .envelope import VaultPilotError
from .runtime import build_context, configure_logging
from .tools.registry import ToolContext

OK, WARN, FAIL, SKIP = "ok", "warn", "FAIL", "skip"


class Report:
    def __init__(self) -> None:
        self.failed = False

    def line(self, status: str, title: str, detail: str = "") -> None:
        print(f"[{status:^4}] {title}" + (f": {detail}" if detail else ""))
        self.failed = self.failed or status == FAIL

    def run(self, title: str, step: Callable[[], str]) -> bool:
        """Run one step; report ok/FAIL. Returns whether it passed."""
        try:
            detail = step()
        except VaultPilotError as exc:
            self.line(FAIL, title, f"{exc.code}: {exc}")
            if exc.hint:
                print(f"       -> {exc.hint}")
            return False
        except Exception as exc:  # a bug in VaultPilot, not a setup problem
            self.line(FAIL, title, f"unexpected {type(exc).__name__}: {exc}")
            return False
        self.line(OK, title, detail)
        return True


def _server_command() -> str:
    """Absolute path of the ``vaultpilot`` launcher next to this interpreter."""
    candidate = Path(sys.executable).parent / (
        "vaultpilot.exe" if sys.platform == "win32" else "vaultpilot")
    return str(candidate) if candidate.exists() else "vaultpilot"


def _describe_setup(settings: Settings, report: Report) -> None:
    try:
        mcp_version = importlib.metadata.version("mcp")
    except importlib.metadata.PackageNotFoundError:  # pragma: no cover
        mcp_version = "not installed"
    report.line(OK, "VaultPilot", f"{__version__} on Python {platform.python_version()}, "
                                  f"MCP SDK {mcp_version}")
    env_file = settings.env_file_used
    explicit = os.environ.get(ENV_FILE_VAR)
    if env_file:
        report.line(OK, "Configuration file", str(env_file))
    elif explicit:
        report.line(WARN, "Configuration file",
                    f"{ENV_FILE_VAR}={explicit} does not exist; using environment "
                    "variables only")
    else:
        report.line(WARN, "Configuration file",
                    "no .env found (looked in the current folder, the project folder and "
                    f"{settings.home_dir}); using environment variables only")
    report.line(OK, "Local data folder",
                f"{settings.home_dir} (tokens: {settings.token_path.name}, "
                f"definitions: {settings.manifest_dir.name}/)")


def run_checks(settings: Settings, ctx: ToolContext, report: Report, *,
               download: bool = True) -> None:
    _describe_setup(settings, report)

    if settings.is_mock:
        report.line(WARN, "Mode", "mock (VAULTPILOT_MODE=mock): canned data, nothing to check")
        return

    # --- credentials ---
    missing = settings.missing_credentials
    if missing:
        report.line(FAIL, "Bungie credentials", f"not set: {', '.join(missing)}")
        print("       -> Create an app at https://www.bungie.net/en/Application and copy its "
              "API Key, OAuth client_id and client_secret into .env (see README: Setup).")
    else:
        note = "" if settings.bungie_client_id.isdigit() else (
            " — but BUNGIE_CLIENT_ID should be a number; check you copied 'OAuth client_id'")
        report.line(WARN if note else OK, "Bungie credentials", "API key, client id and "
                    "client secret are set" + note)

    # --- definitions (public; needs no credentials) ---
    manifest = ctx.manifest
    assert manifest is not None

    def definitions() -> str:
        status = manifest.refresh() if download else manifest.status()
        if status.state != "ready":
            raise VaultPilotError(
                f"definitions are {status.state}" + (
                    f": {status.last_error}" if status.last_error else ""),
                hint="Re-run without --no-download while online.")
        note = f" (last update check failed: {status.last_error})" if status.last_error else ""
        return (f"{sum(status.tables.values())} definitions, version {status.version}, "
                f"checked {status.checked_at}{note}")

    definitions_ok = report.run("Bungie.net reachable, Destiny definitions cached", definitions)

    if missing:
        report.line(SKIP, "Sign-in and account checks", "fix the credentials first")
        return

    # --- sign-in ---
    auth = ctx.auth_service.get_status()
    state = auth.get("state")
    if state != "authenticated":
        report.line(FAIL, "Signed in to Bungie", f"{state}")
        print("       -> Run `vaultpilot-authorize` and approve access in the browser.")
        report.line(SKIP, "Account and inventory checks", "sign in first")
        return
    if auth.get("verified_with_bungie"):
        report.line(OK, "Signed in to Bungie",
                    f"{auth.get('account_display_name')} on {auth.get('platform')}; sign-in "
                    f"valid until {auth.get('sign_in_expires_at', 'unknown')}")
    else:
        report.line(FAIL, "Signed in to Bungie", str(auth.get("problem")))
        if auth.get("hint"):
            print(f"       -> {auth['hint']}")
        report.line(SKIP, "Account and inventory checks", "the token did not work")
        return

    if not definitions_ok:
        report.line(SKIP, "Account and inventory checks", "definitions are needed first")
        return

    # --- reads ---
    def characters() -> str:
        profile = ctx.profile_service.get_profile()
        if not profile.characters:
            raise VaultPilotError("the account has no Destiny 2 characters")
        return ", ".join(f"{c.class_type.title()} {c.light_level}" for c in profile.characters)

    def inventory() -> str:
        snapshot = ctx.profile_service.get_items()
        vault = sum(1 for i in snapshot.items if i.location == "vault")
        unknown = sum(1 for i in snapshot.items if i.name.startswith("Unknown item"))
        note = f"; {unknown} item(s) not in the definitions" if unknown else ""
        return (f"{len(snapshot.items)} items read, vault {vault}/{snapshot.vault_capacity}"
                f"{note}")

    def progress() -> str:
        quests = ctx.profile_service.get_quests()
        milestones = ctx.profile_service.get_milestones()
        triumphs = ctx.profile_service.get_triumphs()
        return (f"{len(quests)} quests/bounties, {len(milestones)} milestones, "
                f"{len(triumphs.triumphs)} triumphs")

    report.run("Characters", characters)
    report.run("Vault and inventory (needs the 'Read your Destiny 2 information' permission)",
               inventory)
    report.run("Quests, milestones and triumphs", progress)

    if settings.vaultpilot_read_only:
        report.line(OK, "Move/equip tools", "disabled (VAULTPILOT_READ_ONLY=true)")
    else:
        report.line(WARN, "Move/equip tools",
                    "enabled, but not tested here — the doctor never changes your inventory. "
                    "They need the 'Move or equip Destiny gear' permission on the Bungie app")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check a VaultPilot setup end to end.")
    parser.add_argument("--no-download", action="store_true",
                        help="Do not download or update Destiny definitions.")
    args = parser.parse_args(argv)

    settings = load_settings()
    configure_logging(settings)
    report = Report()
    run_checks(settings, build_context(settings), report, download=not args.no_download)

    print()
    if report.failed:
        print("Not ready yet — fix the first FAIL above, then run vaultpilot-doctor again.")
        return 1
    command = _server_command()
    print("Ready. Point your MCP client at the server, for example:")
    print(f"  Claude Code:    claude mcp add vaultpilot -- {command}")
    print("  Claude Desktop: add to claude_desktop_config.json ->")
    print("    " + json.dumps({"mcpServers": {"vaultpilot": {"command": command}}}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
