"""The shared tool response envelope, response-size policy, and error taxonomy.

Every VaultPilot tool returns ``{ "data", "meta", "warnings" }`` (harvested from
the TS design branch). List-heavy tools honor a response-size policy: a default
``detail="summary"`` view, an optional ``detail="full"`` expansion, and a hard
``limit`` cap with truncation noted in ``meta``/``warnings``.

Failures use the same shape with ``data: null`` plus an ``error`` object, and are
flagged to the MCP client as tool errors (see ``server.py``).
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

Detail = Literal["summary", "full"]

DEFAULT_LIMIT = 25
MAX_LIMIT = 100


def new_request_id() -> str:
    """A short correlation id for one tool call (also written to the server log)."""
    return f"req-{uuid.uuid4().hex[:12]}"


def envelope(
    request_id: str,
    detail: Detail,
    data: Any,
    warnings: list[str] | None = None,
    **meta: Any,
) -> dict[str, Any]:
    """Wrap a tool payload in the standard envelope.

    Extra keyword arguments land in ``meta`` (``None`` values are dropped), e.g.
    ``source="live"``, ``retrievedAt=...``, ``manifestVersion=...``.
    """
    meta_out: dict[str, Any] = {"requestId": request_id, "detail": detail}
    meta_out.update({k: v for k, v in meta.items() if v is not None})
    return {"data": data, "meta": meta_out, "warnings": list(warnings or [])}


def normalize_limit(limit: int | None) -> tuple[int, list[str]]:
    """Clamp a requested limit into ``[1, MAX_LIMIT]``.

    Returns the effective limit plus any warnings describing clamping, so callers
    can fold them into the envelope rather than silently truncating.
    """
    warnings: list[str] = []
    if limit is None:
        return DEFAULT_LIMIT, warnings
    if limit < 1:
        warnings.append(f"limit {limit} below minimum; using 1.")
        return 1, warnings
    if limit > MAX_LIMIT:
        warnings.append(f"limit {limit} exceeds max {MAX_LIMIT}; using {MAX_LIMIT}.")
        return MAX_LIMIT, warnings
    return limit, warnings


def parse_cursor(cursor: str | None) -> int:
    """Decode a pagination cursor (an item offset) from a previous response."""
    if cursor is None or cursor == "":
        return 0
    try:
        offset = int(cursor)
    except (TypeError, ValueError):
        raise InvalidInputError(
            f"cursor {cursor!r} is not valid; pass the 'cursor' value from a previous response."
        ) from None
    if offset < 0:
        raise InvalidInputError("cursor must not be negative.")
    return offset


def paginate(items: list[Any], limit: int, cursor: str | None) -> tuple[list[Any], str | None]:
    """Slice ``items`` for one page; returns ``(page, next_cursor)``."""
    offset = parse_cursor(cursor)
    page = items[offset : offset + limit]
    next_offset = offset + len(page)
    return page, (str(next_offset) if next_offset < len(items) else None)


# --- Error taxonomy -------------------------------------------------------
# Bungie failures (and our own input failures) normalize into these so tools
# fail predictably. Raw tokens must never appear in messages.


class VaultPilotError(Exception):
    """Base class for all VaultPilot errors.

    ``hint`` is a short, actionable next step for the assistant/user.
    ``bungie_status`` carries Bungie's ``ErrorStatus`` name when the failure came
    from the API, so callers can react to specific game-rule refusals.
    """

    code = "error"

    def __init__(
        self,
        message: str,
        *,
        hint: str | None = None,
        bungie_status: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.hint = hint
        self.bungie_status = bungie_status
        self.retry_after = retry_after


class InvalidInputError(VaultPilotError):
    code = "invalid_input"


class ConfigError(VaultPilotError):
    """VaultPilot itself is not set up (missing/invalid credentials)."""

    code = "not_configured"


class AuthError(VaultPilotError):
    code = "auth_error"


class RateLimitError(VaultPilotError):
    code = "rate_limit"


class UpstreamError(VaultPilotError):
    code = "upstream_error"


class NotFoundError(VaultPilotError):
    code = "not_found"


class ManifestUnavailableError(VaultPilotError):
    """Definitions are not available yet (first download still running, or failed)."""

    code = "manifest_unavailable"


class ActionRefusedError(VaultPilotError):
    """A write was refused — by our own safety checks or by a Destiny game rule."""

    code = "action_refused"


def error_envelope(request_id: str, exc: VaultPilotError) -> dict[str, Any]:
    """The envelope returned (and flagged as a tool error) when a call fails."""
    error: dict[str, Any] = {"code": exc.code, "message": str(exc)}
    if exc.hint:
        error["hint"] = exc.hint
    if exc.bungie_status:
        error["bungieStatus"] = exc.bungie_status
    if exc.retry_after is not None:
        error["retryAfterSeconds"] = exc.retry_after
    return {
        "data": None,
        "error": error,
        "meta": {"requestId": request_id},
        "warnings": [f"{exc.code}: {exc}"],
    }
