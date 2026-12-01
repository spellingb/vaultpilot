"""Durable token persistence.

The store is a local JSON file readable only by its owner (``0o600``) where the
OS supports it. It is written to a temporary file created with those
permissions and then renamed into place, so the tokens are never briefly
world-readable and a crash mid-write cannot leave a half-written file.

Absolute expiry instants are stored (not relative ``expires_in``) so freshness
can be judged after a restart. A ``StoredToken`` is built from a
``TokenResponse`` plus the "now" at which it was issued, so the clock is
injectable for deterministic tests.
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import BaseModel, ValidationError

from .oauth import TokenResponse

logger = logging.getLogger("vaultpilot.auth")


class StoredToken(BaseModel):
    access_token: str
    refresh_token: str | None = None
    access_expires_at: datetime
    refresh_expires_at: datetime | None = None
    membership_id: str | None = None

    @classmethod
    def from_response(cls, resp: TokenResponse, now: datetime) -> StoredToken:
        refresh_expires_at = (
            now + timedelta(seconds=resp.refresh_expires_in)
            if resp.refresh_expires_in is not None
            else None
        )
        return cls(
            access_token=resp.access_token,
            refresh_token=resp.refresh_token,
            access_expires_at=now + timedelta(seconds=resp.expires_in),
            refresh_expires_at=refresh_expires_at,
            membership_id=resp.membership_id,
        )

    def access_expired(self, now: datetime, *, leeway_seconds: int = 60) -> bool:
        """True if the access token is expired (or within ``leeway`` of it)."""
        return now >= self.access_expires_at - timedelta(seconds=leeway_seconds)

    def refresh_expired(self, now: datetime) -> bool:
        """True if the refresh token can no longer be used (re-auth required)."""
        if self.refresh_expires_at is None:
            return False
        return now >= self.refresh_expires_at


class FileTokenStore:
    def __init__(self, path: str | os.PathLike) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> StoredToken | None:
        """The stored token, or ``None`` if there is none (or it is unreadable)."""
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            logger.warning("Token file %s could not be read (%s)", self._path, exc)
            return None
        try:
            return StoredToken.model_validate_json(text)
        except ValidationError:
            logger.warning("Token file %s is not valid; sign in again.", self._path)
            return None

    def save(self, token: StoredToken) -> None:
        parent = self._path.parent
        if not parent.exists():
            parent.mkdir(parents=True, exist_ok=True)
            _restrict(parent, 0o700)
        tmp = self._path.with_name(self._path.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(token.model_dump_json(indent=2))
        _restrict(tmp, 0o600)  # the mode above is ignored if the temp file already existed
        os.replace(tmp, self._path)

    def clear(self) -> None:
        self._path.unlink(missing_ok=True)


def _restrict(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except (OSError, NotImplementedError):  # pragma: no cover - platform dependent
        pass


def utc_now() -> datetime:
    return datetime.now(UTC)
