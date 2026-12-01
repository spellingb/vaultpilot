"""MCP server entrypoint (stdio).

Registers every tool from ``tools.registry`` as a thin wrapper bound to a shared
context. The wrappers add the parameter documentation the assistant sees, run
the tool, and turn the result into an MCP ``CallToolResult``:

- success -> the ``{data, meta, warnings}`` envelope, as JSON text and as
  structured content;
- a known failure (``VaultPilotError``) -> the same envelope shape with an
  ``error`` object and the result flagged ``isError``, so the assistant sees
  what went wrong and what to do next instead of a stack trace;
- anything unexpected -> logged with its traceback, reported generically.

Tool functions are synchronous; the SDK runs them on worker threads, so a slow
Bungie call never blocks the protocol loop.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Annotated, Any

from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field

from . import __version__
from .config import Settings, load_settings
from .envelope import Detail, VaultPilotError, envelope, error_envelope, new_request_id
from .runtime import build_context, configure_logging
from .tools import registry as r
from .tools.registry import ToolContext

logger = logging.getLogger("vaultpilot")

INSTRUCTIONS = """\
VaultPilot reads the signed-in player's Destiny 2 account through the official Bungie.net \
API and can move or equip items on request.

How to use it well:
- Start with get_account_summary: it returns the characters and their character_id values, \
which other tools take as arguments.
- List tools return a compact page by default (detail="summary", limit 25, max 100). Ask for \
detail="full" only when you need every field, and pass the returned cursor for the next page.
- Every result is {data, meta, warnings}. Read warnings: they explain truncation and limits.
- A failed call has an "error" with a code, message and usually a hint. Relay the hint — \
for not_configured / auth_error the user has to act (setup or sign-in).
- transfer_item and equip_item change the player's real inventory. Call them only when the \
user asked for that specific move, with the exact item_instance_id from a read tool. They \
are reversible and cannot destroy items; VaultPilot has no tool that deletes or dismantles.
- recommendations_get is advisory. It never acts, and neither should you on its basis \
without the user's go-ahead.
"""

_READ = ToolAnnotations(read_only_hint=True, open_world_hint=True)
_LOCAL = ToolAnnotations(read_only_hint=True, open_world_hint=False)
_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True,
                         open_world_hint=True)
_AUTH = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)

DetailArg = Annotated[Detail, Field(
    description='"summary" (default) returns compact rows; "full" returns every field.')]
LimitArg = Annotated[int, Field(description="Maximum rows to return (1-100).")]
CursorArg = Annotated[str | None, Field(
    description="Paging cursor from a previous response's data.cursor.")]
CharacterFilter = Annotated[str | None, Field(
    description="Only this character (a character_id from get_account_summary).")]
ItemTypeArg = Annotated[str | None, Field(
    description="Filter by kind: weapon, armor, ghost, vehicle, ship, engram, consumable, "
                "mod, emblem, subclass, ...")]
TierArg = Annotated[str | None, Field(
    description="Filter by rarity: Exotic, Legendary, Rare, Uncommon or Common.")]


def _result(payload: dict[str, Any], *, is_error: bool = False) -> CallToolResult:
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return CallToolResult(content=[TextContent(type="text", text=text)],
                          structured_content=payload, is_error=is_error)


def create_server(settings: Settings | None = None, ctx: ToolContext | None = None) -> MCPServer:
    """Build the MCP server. ``ctx`` is injectable so tests can serve mock data."""
    settings = settings or load_settings()
    if ctx is None:
        ctx = build_context(settings)
    context: ToolContext = ctx
    server = MCPServer(settings.mcp_server_name, instructions=INSTRUCTIONS, version=__version__)

    def run(fn: Callable[..., dict[str, Any]], *args: Any, **kwargs: Any) -> CallToolResult:
        """Run a registry function and package its outcome for MCP."""
        request_id = new_request_id()
        try:
            return _result(fn(context, *args, request_id=request_id, **kwargs))
        except VaultPilotError as exc:
            logger.info("%s %s failed: %s: %s", request_id, fn.__name__, exc.code, exc)
            return _result(error_envelope(request_id, exc), is_error=True)
        except Exception:
            logger.exception("%s %s crashed", request_id, fn.__name__)
            crash = VaultPilotError(
                "VaultPilot hit an unexpected internal error.",
                hint=f"Details are in the server log under request id {request_id}.",
            )
            return _result(error_envelope(request_id, crash), is_error=True)

    # --- system ---

    @server.tool(annotations=_LOCAL)
    def ping() -> CallToolResult:
        """Liveness check: confirms the server is running and reports its mode."""
        return _result(envelope(new_request_id(), "summary", {
            "ok": True, "server": settings.mcp_server_name, "version": __version__,
            "mode": context.source}))

    @server.tool(annotations=_READ)
    def manifest_status_get() -> CallToolResult:
        """Status of the local Destiny definitions cache (version, age, download progress)."""
        return run(r.manifest_status_get)

    # --- auth ---

    @server.tool(annotations=_READ)
    def auth_status() -> CallToolResult:
        """Whether VaultPilot is configured and signed in to Bungie, and as whom."""
        return run(r.auth_status)

    @server.tool(annotations=_AUTH)
    def auth_start() -> CallToolResult:
        """Begin signing in to Bungie. Returns a URL for the user to open, plus next steps.

        After approving, the user's browser lands on an address that will not load; they
        copy that address and you pass it to auth_complete.
        """
        return run(r.auth_start)

    @server.tool(annotations=_AUTH)
    def auth_complete(
        redirect_url: Annotated[str, Field(
            description="The full address the browser was sent to after approving access "
                        "(starts with the callback URL and contains code= and state=).")],
    ) -> CallToolResult:
        """Finish the sign-in begun with auth_start, using the address Bungie redirected to."""
        return run(r.auth_complete, redirect_url)

    @server.tool(annotations=_AUTH)
    def auth_logout() -> CallToolResult:
        """Sign out: remove the locally stored Bungie tokens."""
        return run(r.auth_logout)

    # --- reads ---

    @server.tool(annotations=_READ)
    def get_account_summary(detail: DetailArg = "summary") -> CallToolResult:
        """The player's Bungie name, platform, and characters (id, class, power, playtime).

        Call this first: other tools take the character_id values it returns.
        detail="full" adds vault and Postmaster usage.
        """
        return run(r.get_account_summary, detail=detail)

    @server.tool(annotations=_READ)
    def get_vault(
        detail: DetailArg = "summary",
        limit: LimitArg = 25,
        cursor: CursorArg = None,
        item_type: ItemTypeArg = None,
        tier: TierArg = None,
    ) -> CallToolResult:
        """Vault contents: space used, counts by item type and slot, and a page of items.

        Items are ordered by slot, then highest power first.
        """
        return run(r.get_vault, detail=detail, limit=limit, cursor=cursor, item_type=item_type,
                   tier=tier)

    @server.tool(annotations=_READ)
    def get_character_inventory(
        character_id: Annotated[str, Field(
            description="The character to inspect (from get_account_summary).")],
        detail: DetailArg = "summary",
        limit: LimitArg = 25,
        cursor: CursorArg = None,
        item_type: ItemTypeArg = None,
    ) -> CallToolResult:
        """One character's equipped gear, carried items and Postmaster, equipped first."""
        return run(r.get_character_inventory, character_id, detail=detail, limit=limit,
                   cursor=cursor, item_type=item_type)

    @server.tool(annotations=_READ)
    def search_items(
        query: Annotated[str, Field(
            description="Text to find in item names or types, e.g. 'gjallarhorn' or "
                        "'hand cannon'. Empty matches everything.")] = "",
        detail: DetailArg = "summary",
        limit: LimitArg = 25,
        cursor: CursorArg = None,
        item_type: ItemTypeArg = None,
        tier: TierArg = None,
        location: Annotated[str | None, Field(
            description="Only items in: vault, character, or postmaster.")] = None,
        character_id: CharacterFilter = None,
        damage_type: Annotated[str | None, Field(
            description="Element: Kinetic, Arc, Solar, Void, Stasis or Strand.")] = None,
        class_type: Annotated[str | None, Field(
            description="Armor for one class: titan, hunter or warlock.")] = None,
        min_power: Annotated[int | None, Field(
            description="Only items at or above this power level.")] = None,
    ) -> CallToolResult:
        """Find items across the vault and every character. Highest power first.

        Use this to locate an item and get its item_instance_id before moving or equipping.
        """
        return run(r.search_items, query, detail=detail, limit=limit, cursor=cursor,
                   item_type=item_type, tier=tier, location=location,
                   character_id=character_id, damage_type=damage_type, class_type=class_type,
                   min_power=min_power)

    @server.tool(annotations=_READ)
    def get_currencies(detail: DetailArg = "summary") -> CallToolResult:
        """Currency balances such as Glimmer and Bright Dust.

        detail="full" also lists upgrade materials held in the inventory.
        """
        return run(r.get_currencies, detail=detail)

    @server.tool(annotations=_READ)
    def get_quests(
        detail: DetailArg = "summary",
        limit: LimitArg = 25,
        cursor: CursorArg = None,
        character_id: CharacterFilter = None,
        kind: Annotated[str | None, Field(description="quest, bounty or other.")] = None,
        status: Annotated[str | None, Field(
            description="not_started, in_progress, complete (ready to claim) or expired."
        )] = None,
    ) -> CallToolResult:
        """Active quests and bounties with progress. Tracked and nearly finished ones first.

        detail="full" adds descriptions and per-objective progress.
        """
        return run(r.get_quests, detail=detail, limit=limit, cursor=cursor,
                   character_id=character_id, kind=kind, status=status)

    @server.tool(annotations=_READ)
    def get_weekly_priorities(
        detail: DetailArg = "summary",
        limit: LimitArg = 25,
        character_id: CharacterFilter = None,
        include_completed: Annotated[bool, Field(
            description="Also list milestones already finished on every character.")] = False,
    ) -> CallToolResult:
        """Weekly and daily milestones still open, per character, with the reset time.

        detail="full" adds activity and challenge progress, plus one-time milestones.
        """
        return run(r.get_weekly_priorities, detail=detail, limit=limit,
                   character_id=character_id, include_completed=include_completed)

    @server.tool(annotations=_READ)
    def get_triumphs(
        detail: DetailArg = "summary",
        limit: LimitArg = 25,
        cursor: CursorArg = None,
        status: Annotated[str, Field(
            description="in_progress (default), not_started, incomplete, claimable, "
                        "completed, or all.")] = "in_progress",
        query: Annotated[str, Field(
            description="Text to find in triumph names or descriptions.")] = "",
        category: Annotated[str | None, Field(
            description="Only one section of the Triumphs screen, e.g. 'Lifetime' or "
                        "'Legends'. The result's data.categories lists the sections.")] = None,
    ) -> CallToolResult:
        """Triumph score, seal/title progress, and triumphs ordered closest-to-done first.

        Covers the triumphs shown on the in-game Triumphs screen, grouped by its sections.
        """
        return run(r.get_triumphs, detail=detail, limit=limit, cursor=cursor, status=status,
                   query=query, category=category)

    @server.tool(annotations=_READ)
    def recommendations_get(detail: DetailArg = "summary", limit: LimitArg = 25) -> CallToolResult:
        """Conservative, evidence-backed suggestions: power upgrades, open objectives, storage.

        Advisory only — nothing is ever changed. detail="full" adds evidence and caveats.
        """
        return run(r.recommendations_get, detail=detail, limit=limit)

    # --- writes (read + act) ---

    if not settings.vaultpilot_read_only:

        @server.tool(annotations=_WRITE)
        def transfer_item(
            item_instance_id: Annotated[str, Field(
                description="The exact item to move (item_instance_id from a read tool).")],
            destination: Annotated[str, Field(description='"vault" or "character".')],
            character_id: Annotated[str | None, Field(
                description='The receiving character; required when destination is '
                            '"character".')] = None,
        ) -> CallToolResult:
            """Move one item to the vault or to a character. CHANGES THE REAL INVENTORY.

            Reversible and never destructive. Character-to-character moves go via the vault.
            Refuses equipped items and Postmaster items. Returns the before/after location.
            """
            return run(r.transfer_item, item_instance_id, destination,
                       character_id=character_id)

        @server.tool(annotations=_WRITE)
        def equip_item(
            item_instance_id: Annotated[str, Field(
                description="The exact item to equip (item_instance_id from a read tool).")],
            character_id: Annotated[str, Field(
                description="The character that should equip it; the item must already be "
                            "in that character's inventory.")],
        ) -> CallToolResult:
            """Equip an item a character is already carrying. CHANGES THE REAL LOADOUT.

            Reversible: the response names the item it replaced. Only works from orbit, a
            social space, or while the player is offline.
            """
            return run(r.equip_item, item_instance_id, character_id)

    return server


def main() -> None:
    """Console-script entrypoint: run the MCP server over stdio."""
    settings = load_settings()
    configure_logging(settings)
    ctx = build_context(settings)
    if ctx.manifest is not None:
        # Fetch/refresh definitions in the background so the first tool call is fast.
        ctx.manifest.start_background_refresh()
    logger.info("Starting VaultPilot %s MCP server over stdio (%s mode%s)", __version__,
                ctx.source, ", read-only" if settings.vaultpilot_read_only else "")
    missing = [] if settings.is_mock else settings.missing_credentials
    if missing:
        logger.warning("Not configured: %s missing. Tools will return setup instructions.",
                       ", ".join(missing))
    create_server(settings, ctx).run()


if __name__ == "__main__":
    main()
