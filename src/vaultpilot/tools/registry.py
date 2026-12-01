"""Tool logic, decoupled from the MCP transport.

Each function here is a plain, directly-testable callable that takes a
``ToolContext`` plus validated inputs and returns the standard envelope. The
MCP server (``server.py``) registers thin wrappers around these. Keeping the
logic out of the decorators is what lets the contract tests run without
importing the MCP SDK.

Tools are thin: validate -> ask a service for domain models -> filter, page and
shape. They contain no Bungie-specific code.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any

from ..bungie.manifest import Manifest
from ..config import Settings
from ..domain import ITEM_KINDS, CharacterSummary, InventoryItem, Milestone, Quest, Triumph
from ..envelope import (
    ConfigError,
    Detail,
    InvalidInputError,
    NotFoundError,
    envelope,
    normalize_limit,
    paginate,
)
from ..services import (
    AuthService,
    MockAuthService,
    MockProfileService,
    ProfileService,
    RecommendationEngine,
    RuleBasedRecommendationEngine,
)
from ..services.auth_service import SETUP_HINT

MOCK_WARNING = "Mock data (VAULTPILOT_MODE=mock) — this is not a real Destiny 2 account."
REVERSIBLE_NOTE = "Reversible transfer; no items were destroyed."

# Display order for gear slots (bucket hashes); anything else sorts after, by name.
_SLOT_ORDER = {h: n for n, h in enumerate((
    1498876634, 2465295065, 953998645,  # kinetic, energy, power weapons
    3448274439, 3551918588, 14239492, 20886954, 1585787867,  # armor
    4023194814, 2025709351, 284967655, 3284755031,  # ghost, vehicle, ship, subclass
))}
# Hidden from a character's default listing unless asked for by item_type.
_COSMETIC_TYPES = frozenset({"emblem", "finisher", "emote", "clan_banner", "seasonal_artifact",
                             "subclass", "other"})
_TRIUMPH_STATUSES = ("all", "incomplete", "in_progress", "not_started", "claimable",
                     "completed")
# Accepted filter values (definitions are English). Common variants map to the canonical one.
_ITEM_TYPES = ITEM_KINDS
_ITEM_TYPE_ALIASES = {
    "weapons": "weapon", "armour": "armor", "armors": "armor", "ghosts": "ghost",
    "ghost shell": "ghost", "sparrow": "vehicle", "sparrows": "vehicle",
    "vehicles": "vehicle", "ships": "ship", "engrams": "engram", "consumables": "consumable",
    "materials": "material", "mods": "mod", "emblems": "emblem", "subclasses": "subclass",
    "finishers": "finisher", "emotes": "emote",
}
_TIERS = frozenset({"exotic", "legendary", "rare", "uncommon", "common", "basic"})
_DAMAGE_TYPES = frozenset({"kinetic", "arc", "solar", "void", "stasis", "strand"})
_CLASS_TYPES = frozenset({"titan", "hunter", "warlock"})
_QUEST_STATUSES = ("not_started", "in_progress", "complete", "expired")


@dataclass
class ToolContext:
    auth_service: AuthService
    profile_service: ProfileService
    recommendation_engine: RecommendationEngine
    source: str = "mock"  # "live" | "mock"
    manifest: Manifest | None = None
    settings: Settings | None = None

    def require_configured(self) -> None:
        """Fail early, with setup instructions, if live mode has no credentials."""
        if self.source != "live" or self.settings is None:
            return
        missing = self.settings.missing_credentials
        if missing:
            raise ConfigError(
                f"VaultPilot is not configured: {', '.join(missing)} not set.", hint=SETUP_HINT
            )


def build_default_context() -> ToolContext:
    """A self-contained mock-backed context (tests, demos, ``VAULTPILOT_MODE=mock``)."""
    profile = MockProfileService()
    return ToolContext(
        auth_service=MockAuthService(),
        profile_service=profile,
        recommendation_engine=RuleBasedRecommendationEngine(profile),
        source="mock",
    )


# --- shared helpers ---------------------------------------------------------


def _warnings(ctx: ToolContext, *extra: str) -> list[str]:
    return [*extra, *([MOCK_WARNING] if ctx.source == "mock" else [])]


def _meta(ctx: ToolContext, retrieved_at: str | None = None) -> dict[str, Any]:
    return {
        "source": ctx.source,
        "retrievedAt": retrieved_at,
        "manifestVersion": ctx.manifest.version if ctx.manifest is not None else None,
    }


def _more(page: list[Any], total: int, cursor: str | None) -> list[str]:
    if cursor is None:
        return []
    return [f"Showing {len(page)} of {total}; pass cursor='{cursor}' for the next page."]


def _characters(ctx: ToolContext) -> list[CharacterSummary]:
    return ctx.profile_service.get_profile().characters


def _legend(characters: list[CharacterSummary]) -> dict[str, str]:
    """character_id -> class, so rows that carry an id can be read at a glance."""
    return {c.character_id: c.class_type for c in characters}


def _require_character(characters: list[CharacterSummary], character_id: str) -> CharacterSummary:
    for character in characters:
        if character.character_id == character_id:
            return character
    known = ", ".join(f"{c.character_id} ({c.class_type})" for c in characters) or "none"
    raise NotFoundError(f"No character with id {character_id} on this account.",
                        hint=f"Valid character ids: {known}.")


def _slot_key(item: InventoryItem) -> tuple[int, str, int, str]:
    return (_SLOT_ORDER.get(item.bucket_hash or 0, len(_SLOT_ORDER)), item.bucket,
            -(item.power or 0), item.name)


def _choice(value: str | None, name: str, allowed: frozenset[str],
            aliases: dict[str, str] | None = None) -> str | None:
    """Normalise an optional filter value; unknown values are an error, not "no matches"."""
    if value is None or not value.strip():
        return None
    wanted = value.strip().lower()
    wanted = (aliases or {}).get(wanted, wanted)
    if wanted not in allowed:
        raise InvalidInputError(f"{name} {value!r} is not recognised.",
                                hint=f"Use one of: {', '.join(sorted(allowed))}.")
    return wanted


def _matches(value: str | None, wanted: str | None) -> bool:
    return wanted is None or (value or "").lower() == wanted


def _filter_items(items: list[InventoryItem], *, item_type: str | None = None,
                  tier: str | None = None) -> list[InventoryItem]:
    return [i for i in items if _matches(i.item_type, item_type) and _matches(i.tier, tier)]


def _item_row(item: InventoryItem, detail: Detail, *, scope: str = "all") -> dict:
    """One item as a row. ``scope`` says what the surrounding listing already implies:
    "vault" and "character" listings do not repeat where every row is."""
    if detail == "full":
        return item.model_dump(exclude_none=True)
    row: dict[str, Any] = {"item_instance_id": item.item_instance_id, "name": item.name,
                           "bucket": item.bucket, "power": item.power}
    if item.type_name:
        row["type"] = item.type_name
    if item.tier:
        row["tier"] = item.tier
    if item.gear_tier:
        row["gear_tier"] = item.gear_tier
    if item.quantity > 1:
        row["quantity"] = item.quantity
    if scope == "all":
        row["location"] = item.location
        if item.character_id:
            row["character_id"] = item.character_id
    elif scope == "character" and item.location == "postmaster":
        row["location"] = "postmaster"
    if item.equipped:
        row["equipped"] = True
    return row


# --- auth & system -------------------------------------------------------


def auth_start(ctx: ToolContext, request_id: str = "req-local") -> dict:
    return envelope(request_id, "summary", ctx.auth_service.start_auth(), _warnings(ctx),
                    source=ctx.source)


def auth_complete(ctx: ToolContext, redirect_url: str, request_id: str = "req-local") -> dict:
    if not redirect_url or not redirect_url.strip():
        raise InvalidInputError(
            "redirect_url is required: the full address the browser was sent to after "
            "approving access.")
    return envelope(request_id, "summary", ctx.auth_service.complete_auth(redirect_url),
                    _warnings(ctx), source=ctx.source)


def auth_status(ctx: ToolContext, request_id: str = "req-local") -> dict:
    return envelope(request_id, "summary", ctx.auth_service.get_status(), _warnings(ctx),
                    source=ctx.source)


def auth_logout(ctx: ToolContext, request_id: str = "req-local") -> dict:
    return envelope(request_id, "summary", ctx.auth_service.logout(), _warnings(ctx),
                    source=ctx.source)


def manifest_status_get(ctx: ToolContext, request_id: str = "req-local") -> dict:
    if ctx.manifest is None:
        data = {"state": "ready", "version": "mock-manifest-v1",
                "built_at": "2026-06-25T00:00:00Z", "stale": False}
        return envelope(request_id, "summary", data, _warnings(ctx), source=ctx.source)
    status = ctx.manifest.status()
    if status.state in ("missing", "error") or status.stale:
        ctx.manifest.start_background_refresh()  # asking about it is a good time to fix it
    warnings = []
    if status.last_error:
        warnings.append(f"Last manifest update failed: {status.last_error}")
    return envelope(request_id, "summary", status.as_dict(), _warnings(ctx, *warnings),
                    source=ctx.source)


# --- reads ---------------------------------------------------------------


def get_account_summary(ctx: ToolContext, request_id: str = "req-local",
                        detail: Detail = "summary") -> dict:
    ctx.require_configured()
    profile = ctx.profile_service.get_profile()
    data = profile.model_dump(exclude_none=True)
    if detail == "full":
        snapshot = ctx.profile_service.get_items()
        vault_used = sum(1 for i in snapshot.items if i.location == "vault")
        held = Counter(i.character_id for i in snapshot.items if i.location == "postmaster")
        data["storage"] = {
            "vault": {"used": vault_used, "capacity": snapshot.vault_capacity},
            "postmaster": {c.character_id: {"used": held.get(c.character_id, 0),
                                            "capacity": snapshot.postmaster_capacity}
                           for c in profile.characters},
        }
    return envelope(request_id, detail, data, _warnings(ctx),
                    **_meta(ctx, profile.retrieved_at))


def get_vault(ctx: ToolContext, request_id: str = "req-local", detail: Detail = "summary",
              limit: int = 25, cursor: str | None = None, item_type: str | None = None,
              tier: str | None = None) -> dict:
    item_type = _choice(item_type, "item_type", _ITEM_TYPES, _ITEM_TYPE_ALIASES)
    tier = _choice(tier, "tier", _TIERS)
    ctx.require_configured()
    eff_limit, warnings = normalize_limit(limit)
    snapshot = ctx.profile_service.get_items()
    vault = [i for i in snapshot.items if i.location == "vault"]
    matching = sorted(_filter_items(vault, item_type=item_type, tier=tier), key=_slot_key)
    page, next_cursor = paginate(matching, eff_limit, cursor)
    data = {
        "used": len(vault),
        "capacity": snapshot.vault_capacity,
        "by_type": dict(Counter(i.item_type for i in vault).most_common()),
        "by_bucket": dict(Counter(i.bucket for i in vault).most_common()),
        "items": [_item_row(i, detail, scope="vault") for i in page],
        "cursor": next_cursor,
        "returned": len(page),
        "total": len(matching),
    }
    warnings += _more(page, len(matching), next_cursor)
    return envelope(request_id, detail, data, _warnings(ctx, *warnings),
                    **_meta(ctx, snapshot.retrieved_at))


def get_character_inventory(ctx: ToolContext, character_id: str,
                            request_id: str = "req-local", detail: Detail = "summary",
                            limit: int = 25, cursor: str | None = None,
                            item_type: str | None = None) -> dict:
    if not character_id:
        raise InvalidInputError("character_id is required.",
                                hint="get_account_summary lists character ids.")
    item_type = _choice(item_type, "item_type", _ITEM_TYPES, _ITEM_TYPE_ALIASES)
    ctx.require_configured()
    eff_limit, warnings = normalize_limit(limit)
    snapshot = ctx.profile_service.get_items()
    character = _require_character(_characters(ctx), character_id)
    held = [i for i in snapshot.items if i.character_id == character_id]
    if item_type is None:
        # Gear and stored items by default; cosmetics only when they are being worn.
        shown = [i for i in held if i.item_type not in _COSMETIC_TYPES
                 or (i.equipped and i.item_type == "subclass")]
    else:
        shown = _filter_items(held, item_type=item_type)
    shown.sort(key=lambda i: (not i.equipped, i.location == "postmaster", *_slot_key(i)))
    page, next_cursor = paginate(shown, eff_limit, cursor)
    data = {
        "character_id": character_id,
        "class_type": character.class_type,
        "light_level": character.light_level,
        "counts": {
            "equipped": sum(1 for i in held if i.equipped),
            "carried": sum(1 for i in held if not i.equipped and i.location == "character"),
            "postmaster": sum(1 for i in held if i.location == "postmaster"),
        },
        "items": [_item_row(i, detail, scope="character") for i in page],
        "cursor": next_cursor,
        "returned": len(page),
        "total": len(shown),
    }
    warnings += _more(page, len(shown), next_cursor)
    return envelope(request_id, detail, data, _warnings(ctx, *warnings),
                    **_meta(ctx, snapshot.retrieved_at))


def search_items(ctx: ToolContext, query: str = "", request_id: str = "req-local",
                 detail: Detail = "summary", limit: int = 25, cursor: str | None = None,
                 item_type: str | None = None, tier: str | None = None,
                 location: str | None = None, character_id: str | None = None,
                 damage_type: str | None = None, class_type: str | None = None,
                 min_power: int | None = None) -> dict:
    if location is not None and location not in ("vault", "character", "postmaster"):
        raise InvalidInputError("location must be 'vault', 'character' or 'postmaster'.")
    item_type = _choice(item_type, "item_type", _ITEM_TYPES, _ITEM_TYPE_ALIASES)
    tier = _choice(tier, "tier", _TIERS)
    damage_type = _choice(damage_type, "damage_type", _DAMAGE_TYPES)
    class_type = _choice(class_type, "class_type", _CLASS_TYPES)
    ctx.require_configured()
    eff_limit, warnings = normalize_limit(limit)
    snapshot = ctx.profile_service.get_items()
    characters = _characters(ctx)
    if character_id:
        _require_character(characters, character_id)
    needle = (query or "").strip().lower()

    def keep(item: InventoryItem) -> bool:
        if needle and needle not in item.name.lower() and needle not in (
                item.type_name or "").lower():
            return False
        if character_id and item.character_id != character_id:
            return False
        if min_power is not None and (item.power is None or item.power < min_power):
            return False
        return (_matches(item.item_type, item_type) and _matches(item.tier, tier)
                and _matches(item.location, location)
                and _matches(item.damage_type, damage_type)
                and (class_type is None or _matches(item.class_type, class_type)))

    matching = sorted((i for i in snapshot.items if keep(i)),
                      key=lambda i: (-(i.power or 0), i.name, i.item_instance_id or ""))
    page, next_cursor = paginate(matching, eff_limit, cursor)
    data = {
        "items": [_item_row(i, detail, scope="all") for i in page],
        "characters": _legend(characters),
        "cursor": next_cursor,
        "returned": len(page),
        "total": len(matching),
    }
    warnings += _more(page, len(matching), next_cursor)
    return envelope(request_id, detail, data, _warnings(ctx, *warnings),
                    **_meta(ctx, snapshot.retrieved_at))


def get_currencies(ctx: ToolContext, request_id: str = "req-local",
                   detail: Detail = "summary") -> dict:
    ctx.require_configured()
    balances = ctx.profile_service.get_currencies()
    if detail == "full":
        data = [b.model_dump(exclude_none=True) for b in balances]
    else:
        data = [{"name": b.name, "quantity": b.quantity} for b in balances
                if b.kind == "currency"]
    return envelope(request_id, detail, data, _warnings(ctx), **_meta(ctx))


def _quest_row(quest: Quest, detail: Detail) -> dict:
    if detail == "full":
        return quest.model_dump(exclude_none=True)
    row: dict[str, Any] = {"id": quest.id, "name": quest.name, "kind": quest.kind,
                           "status": quest.status, "percent_complete": quest.percent_complete,
                           "character_id": quest.character_id}
    if quest.expires_at:
        row["expires_at"] = quest.expires_at
    if quest.tracked:
        row["tracked"] = True
    return row


def get_quests(ctx: ToolContext, request_id: str = "req-local", detail: Detail = "summary",
               limit: int = 25, cursor: str | None = None, character_id: str | None = None,
               kind: str | None = None, status: str | None = None) -> dict:
    if kind is not None and kind not in ("quest", "bounty", "other"):
        raise InvalidInputError("kind must be 'quest', 'bounty' or 'other'.")
    if status is not None and status not in _QUEST_STATUSES:
        raise InvalidInputError(f"status must be one of: {', '.join(_QUEST_STATUSES)}.")
    ctx.require_configured()
    eff_limit, warnings = normalize_limit(limit)
    quests = ctx.profile_service.get_quests()
    characters = _characters(ctx)
    if character_id:
        _require_character(characters, character_id)
    matching = [q for q in quests
                if (not character_id or q.character_id == character_id)
                and (kind is None or q.kind == kind)
                and (status is None or q.status == status)]
    # Tracked first, then whatever is closest to done.
    matching.sort(key=lambda q: (not q.tracked, -q.percent_complete, q.name))
    page, next_cursor = paginate(matching, eff_limit, cursor)
    data = {
        "items": [_quest_row(q, detail) for q in page],
        "by_status": dict(Counter(q.status for q in matching)),
        "characters": _legend(characters),
        "cursor": next_cursor,
        "returned": len(page),
        "total": len(matching),
    }
    warnings += _more(page, len(matching), next_cursor)
    return envelope(request_id, detail, data, _warnings(ctx, *warnings), **_meta(ctx))


def _milestone_group(group: list[Milestone], detail: Detail) -> dict:
    first = group[0]
    row: dict[str, Any] = {
        "name": first.name,
        "cadence": first.cadence,
        "ends_at": first.end_date,
        "characters": [
            {"character_id": m.character_id, "complete": m.complete,
             **({"percent_complete": m.percent_complete}
                if m.percent_complete is not None else {})}
            for m in group
        ],
    }
    activities = list(dict.fromkeys(a.name for a in first.activities))
    if activities and activities != [first.name]:
        row["activities"] = activities  # also tells same-named milestones apart
    if first.rewards:
        row["rewards"] = first.rewards
    if detail == "full":
        row["milestone_hash"] = first.milestone_hash
        row["description"] = first.description
        row["characters"] = [
            {"character_id": m.character_id, "complete": m.complete,
             "percent_complete": m.percent_complete,
             "activities": [a.model_dump(exclude_none=True) for a in m.activities]}
            for m in group
        ]
    return {k: v for k, v in row.items() if v is not None}


def get_weekly_priorities(ctx: ToolContext, request_id: str = "req-local",
                          detail: Detail = "summary", limit: int = 25,
                          character_id: str | None = None,
                          include_completed: bool = False) -> dict:
    ctx.require_configured()
    eff_limit, warnings = normalize_limit(limit)
    all_milestones = ctx.profile_service.get_milestones()
    characters = _characters(ctx)
    if character_id:
        _require_character(characters, character_id)
    milestones = [m for m in all_milestones
                  if not character_id or m.character_id == character_id]

    groups: dict[int, list[Milestone]] = {}
    for milestone in milestones:
        groups.setdefault(milestone.milestone_hash, []).append(milestone)

    recurring, other = [], []
    for group in groups.values():
        if not include_completed and all(m.complete for m in group):
            continue
        (recurring if group[0].cadence in ("weekly", "daily", "special") else other).append(group)
    # Soonest to expire first.
    recurring.sort(key=lambda g: (g[0].end_date or "9999", g[0].name))
    other.sort(key=lambda g: g[0].name)

    shown = recurring[:eff_limit]
    data: dict[str, Any] = {
        "priorities": [_milestone_group(g, detail) for g in shown],
        "reset_at": next((g[0].end_date for g in recurring if g[0].end_date), None),
        "characters": _legend(characters),
        "returned": len(shown),
        "total": len(recurring),
    }
    if detail == "full":
        data["other_milestones"] = [_milestone_group(g, detail) for g in other[:eff_limit]]
    if len(recurring) > len(shown):
        warnings.append(f"Showing {len(shown)} of {len(recurring)} milestones; raise limit "
                        "for more.")
    if not milestones:
        warnings.append("Bungie returned no milestones for this account right now.")
    return envelope(request_id, detail, data, _warnings(ctx, *warnings), **_meta(ctx))


def _triumph_row(triumph: Triumph, detail: Detail) -> dict:
    if detail == "full":
        return triumph.model_dump(exclude_none=True)
    row: dict[str, Any] = {"name": triumph.name, "status": triumph.status,
                           "percent_complete": triumph.percent_complete,
                           "score": triumph.score}
    if triumph.category:
        row["category"] = triumph.category
    if triumph.title:
        row["title"] = triumph.title
    return row


def get_triumphs(ctx: ToolContext, request_id: str = "req-local", detail: Detail = "summary",
                 limit: int = 25, cursor: str | None = None, status: str = "in_progress",
                 query: str = "", category: str | None = None) -> dict:
    if status not in _TRIUMPH_STATUSES:
        raise InvalidInputError(f"status must be one of: {', '.join(_TRIUMPH_STATUSES)}.")
    ctx.require_configured()
    eff_limit, warnings = normalize_limit(limit)
    snapshot = ctx.profile_service.get_triumphs()
    needle = (query or "").strip().lower()
    by_category = Counter(t.category or "Other" for t in snapshot.triumphs)
    wanted = (category or "").strip().lower() or None
    if wanted and wanted not in {name.lower() for name in by_category}:
        raise InvalidInputError(f"category {category!r} is not recognised.",
                                hint=f"Use one of: {', '.join(sorted(by_category))}.")

    def keep(triumph: Triumph) -> bool:
        if needle and needle not in triumph.name.lower() and needle not in (
                triumph.description or "").lower():
            return False
        if wanted and (triumph.category or "Other").lower() != wanted:
            return False
        if status == "all":
            return True
        if status == "incomplete":
            return triumph.status in ("in_progress", "not_started")
        return triumph.status == status

    matching = [t for t in snapshot.triumphs if keep(t)]
    # Closest to completion first — the most actionable ordering.
    matching.sort(key=lambda t: (-t.percent_complete, -t.score, t.name))
    page, next_cursor = paginate(matching, eff_limit, cursor)

    seals = sorted(snapshot.seals, key=lambda s: (
        s.complete, -(s.records_completed / s.records_total if s.records_total else 0), s.name))
    if detail != "full":
        seals = [s for s in seals if not s.complete][:5]
    data = {
        "score": {"active": snapshot.active_score, "legacy": snapshot.legacy_score,
                  "lifetime": snapshot.lifetime_score},
        "counts": dict(Counter(t.status for t in snapshot.triumphs)),
        "categories": dict(by_category.most_common()),
        "seals": [s.model_dump(exclude_none=True) for s in seals],
        "items": [_triumph_row(t, detail) for t in page],
        "cursor": next_cursor,
        "returned": len(page),
        "total": len(matching),
    }
    warnings += _more(page, len(matching), next_cursor)
    if not snapshot.triumphs:
        warnings.append("No triumphs could be read: the Triumphs section was not found in the "
                        "downloaded definitions, which may be out of date. "
                        "manifest_status_get shows their version and age.")
    return envelope(request_id, detail, data, _warnings(ctx, *warnings),
                    **_meta(ctx, snapshot.retrieved_at))


def recommendations_get(ctx: ToolContext, request_id: str = "req-local",
                        detail: Detail = "summary", limit: int = 25) -> dict:
    ctx.require_configured()
    eff_limit, warnings = normalize_limit(limit)
    recs = ctx.recommendation_engine.get_recommendations(eff_limit)
    if detail == "full":
        data = [r.model_dump() for r in recs]
    else:
        data = [{"id": r.id, "category": r.category, "title": r.title, "why": r.why,
                 "confidence": r.confidence} for r in recs]
    if not recs:
        warnings.append("insufficient_data: nothing met the confidence threshold right now.")
    warnings.append("Recommendations are advisory; VaultPilot has not changed anything.")
    return envelope(request_id, detail, data, _warnings(ctx, *warnings), **_meta(ctx))


# --- writes (read + act) -------------------------------------------------


def transfer_item(ctx: ToolContext, item_instance_id: str, destination: str,
                  character_id: str | None = None, request_id: str = "req-local") -> dict:
    if destination not in ("vault", "character"):
        raise InvalidInputError("destination must be 'vault' or 'character'.")
    if destination == "character" and not character_id:
        raise InvalidInputError("character_id is required when destination is 'character'.")
    ctx.require_configured()
    result = ctx.profile_service.transfer_item(item_instance_id, destination, character_id)
    warnings = [REVERSIBLE_NOTE]
    if not result.get("changed", True):
        warnings.insert(0, "The item was already at that destination; nothing was moved.")
    return envelope(request_id, "summary", result, _warnings(ctx, *warnings),
                    source=ctx.source)


def equip_item(ctx: ToolContext, item_instance_id: str, character_id: str,
               request_id: str = "req-local") -> dict:
    if not character_id:
        raise InvalidInputError("character_id is required.")
    ctx.require_configured()
    result = ctx.profile_service.equip_item(item_instance_id, character_id)
    warnings = []
    if not result.get("changed", True):
        warnings.append("The item was already equipped; nothing was changed.")
    return envelope(request_id, "summary", result, _warnings(ctx, *warnings),
                    source=ctx.source)
