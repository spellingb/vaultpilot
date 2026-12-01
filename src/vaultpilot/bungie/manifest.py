"""The Destiny manifest: download, cache on disk, version-check, hash lookups.

Bungie's API returns items, objectives, triumphs, etc. as numeric hashes. Their
names and properties live in the *manifest* — versioned definition tables that
change with every game patch. This module keeps a compact local copy:

- Only the tables VaultPilot needs are fetched (about 5 MB over the wire), each
  stream-parsed so even the 60 MB item table never sits in memory at once.
- Each definition is cut down to the fields we use and stored in a single SQLite
  file keyed by ``(table, hash)``, so lookups are fast and the server's memory
  footprint stays small.
- A small ``index.json`` records which Bungie version the cache was built from
  and when it was last checked. A build goes to a new database file and the
  index is switched over atomically, so an interrupted download never corrupts
  a working cache and readers are never blocked.
- Freshness is stale-while-revalidate: an existing cache keeps serving while a
  newer version downloads in the background.

The manifest endpoints are public (no API key or sign-in needed).
"""

from __future__ import annotations

import codecs
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from ..envelope import ConfigError, ManifestUnavailableError, UpstreamError
from .client import DEFAULT_USER_AGENT, PLATFORM_URL

logger = logging.getLogger("vaultpilot.manifest")

CONTENT_BASE_URL = "https://www.bungie.net"
MANIFEST_ENDPOINT = f"{PLATFORM_URL}/Destiny2/Manifest/"

# Bump when TABLES (or the stored shape) changes, to force a rebuild of old caches.
SCHEMA_VERSION = 1

# Logical names for the tables we use.
ITEM = "DestinyInventoryItemLiteDefinition"
BUCKET = "DestinyInventoryBucketDefinition"
CLASS = "DestinyClassDefinition"
RACE = "DestinyRaceDefinition"
DAMAGE_TYPE = "DestinyDamageTypeDefinition"
STAT = "DestinyStatDefinition"
OBJECTIVE = "DestinyObjectiveDefinition"
RECORD = "DestinyRecordDefinition"
PRESENTATION_NODE = "DestinyPresentationNodeDefinition"
MILESTONE = "DestinyMilestoneDefinition"
ACTIVITY = "DestinyActivityDefinition"
SEASON = "DestinySeasonDefinition"

# table -> dotted paths to keep (None keeps the whole definition; fine for tiny tables).
TABLES: dict[str, tuple[str, ...] | None] = {
    ITEM: (
        "displayProperties.name",
        "displayProperties.description",
        "itemTypeDisplayName",
        "itemTypeAndTierDisplayName",
        "inventory.tierType",
        "inventory.tierTypeName",
        "inventory.bucketTypeHash",
        "inventory.maxStackSize",
        "inventory.isInstanceItem",
        "itemType",
        "itemSubType",
        "classType",
        "defaultDamageType",
        "equippable",
        "nonTransferrable",
        "equippingBlock.uniqueLabel",
        "equippingBlock.ammoType",
        "setData.questLineName",
        "itemCategoryHashes",
    ),
    BUCKET: None,
    CLASS: None,
    RACE: None,
    DAMAGE_TYPE: None,
    STAT: ("displayProperties.name", "statCategory"),
    OBJECTIVE: (
        "progressDescription",
        "completionValue",
        "allowOvercompletion",
        "isCountingDownward",
        "inProgressValueStyle",
    ),
    RECORD: (
        "displayProperties.name",
        "displayProperties.description",
        "scope",
        "objectiveHashes",
        "titleInfo.hasTitle",
        "titleInfo.titlesByGender",
        "completionInfo.ScoreValue",
        "intervalInfo.intervalObjectives",
        "parentNodeHashes",
        "forTitleGilding",
        "recordTypeName",
    ),
    PRESENTATION_NODE: (
        "displayProperties.name",
        "displayProperties.description",
        "children.presentationNodes",
        "children.records",
        "parentNodeHashes",
        "completionRecordHash",
        "nodeType",
    ),
    MILESTONE: None,
    ACTIVITY: (
        "displayProperties.name",
        "displayProperties.description",
        "originalDisplayProperties.name",
        "activityLightLevel",
        "activityTypeHash",
        "isPvP",
        "isPlaylist",
    ),
    SEASON: None,
}

_EMPTY = (None, "", [], {})
_INSERT_BATCH = 2000
_KEEP_RECENT_SECONDS = 600
_RETRY_AFTER_FAILURE = timedelta(minutes=5)


def utc_now() -> datetime:
    return datetime.now(UTC)


# --- streaming JSON ---------------------------------------------------------


def iter_json_object_items(chunks: Iterable[bytes]) -> Iterator[tuple[str, Any]]:
    """Yield ``(key, value)`` pairs of a top-level JSON object, incrementally.

    Manifest tables are one huge object: ``{"<hash>": {definition}, ...}``. This
    decodes one entry at a time from a byte stream, so memory use is bounded by
    the largest single definition rather than the whole table.
    """
    decoder = json.JSONDecoder()
    utf8 = codecs.getincrementaldecoder("utf-8")()
    source = iter(chunks)
    buf = ""
    pos = 0
    eof = False

    def more() -> bool:
        nonlocal buf, pos, eof
        if eof:
            return False
        for chunk in source:
            text = utf8.decode(chunk)
            if text:
                buf = buf[pos:] + text
                pos = 0
                return True
        eof = True
        text = utf8.decode(b"", final=True)
        if text:
            buf = buf[pos:] + text
            pos = 0
            return True
        return False

    def peek() -> str:
        """Skip whitespace; return the next character ('' at end of input)."""
        nonlocal pos
        while True:
            while pos < len(buf) and buf[pos] in " \t\r\n﻿":
                pos += 1
            if pos < len(buf):
                return buf[pos]
            if not more():
                return ""

    def value() -> Any:
        nonlocal pos
        while True:
            try:
                obj, end = decoder.raw_decode(buf, pos)
            except json.JSONDecodeError:
                if not more():
                    raise
                continue
            # A bare number/literal ending exactly at the buffer edge may be cut short.
            if end == len(buf) and not isinstance(obj, (dict, list, str)) and more():
                continue
            pos = end
            return obj

    if peek() != "{":
        raise ValueError("expected a JSON object")
    pos += 1
    if peek() == "}":
        return
    while True:
        if peek() != '"':
            raise ValueError("expected a string key in JSON object")
        key = value()
        if peek() != ":":
            raise ValueError("expected ':' after key in JSON object")
        pos += 1
        if peek() == "":
            raise ValueError("unexpected end of JSON object")
        yield key, value()
        ch = peek()
        if ch == ",":
            pos += 1
            continue
        if ch == "}":
            return
        raise ValueError("malformed JSON object")


def project(definition: dict[str, Any], paths: tuple[str, ...] | None) -> dict[str, Any]:
    """Keep only ``paths`` (dotted) from a definition, dropping empty values."""
    if paths is None:
        return definition
    out: dict[str, Any] = {}
    for path in paths:
        keys = path.split(".")
        src: Any = definition
        for key in keys:
            if not isinstance(src, dict) or key not in src:
                src = None
                break
            src = src[key]
        if src in _EMPTY:
            continue
        dst = out
        for key in keys[:-1]:
            dst = dst.setdefault(key, {})
        dst[keys[-1]] = src
    return out


# --- status -----------------------------------------------------------------


@dataclass
class ManifestStatus:
    state: str  # "ready" | "missing" | "downloading" | "error"
    version: str | None = None
    language: str = "en"
    built_at: str | None = None
    checked_at: str | None = None
    stale: bool = False
    tables: dict[str, int] = field(default_factory=dict)
    progress: str | None = None
    last_error: str | None = None
    cache_dir: str | None = None

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "state": self.state,
            "version": self.version,
            "language": self.language,
            "built_at": self.built_at,
            "checked_at": self.checked_at,
            "stale": self.stale,
            "definitions": sum(self.tables.values()),
            "tables": self.tables,
            "cache_dir": self.cache_dir,
        }
        if self.progress:
            data["progress"] = self.progress
        if self.last_error:
            data["last_error"] = self.last_error
        return data


# --- the cache --------------------------------------------------------------


class Manifest:
    """On-disk definition cache with hash lookups. Safe to share across threads."""

    def __init__(
        self,
        cache_dir: str | os.PathLike[str],
        *,
        http: httpx.Client | None = None,
        language: str = "en",
        check_interval: timedelta = timedelta(hours=6),
        user_agent: str = "",
        now: Callable[[], datetime] = utc_now,
    ) -> None:
        self._dir = Path(cache_dir).expanduser().absolute()
        self._http = http or httpx.Client(
            timeout=httpx.Timeout(60.0, connect=10.0), follow_redirects=True
        )
        self._language = language
        self._check_interval = check_interval
        self._user_agent = user_agent or DEFAULT_USER_AGENT
        self._now = now

        self._state_lock = threading.Lock()  # guards the fields below
        self._index: dict[str, Any] | None = None
        self._index_loaded = False
        self._index_stamp: tuple[int, int] | None = None
        self._progress: str | None = None
        self._last_error: str | None = None
        self._retry_not_before: datetime | None = None  # back-off after a failed update check
        self._refresh_lock = threading.Lock()  # one refresh/build at a time
        self._refresh_thread: threading.Thread | None = None
        self._local = threading.local()
        self._cache: dict[tuple[str, int], dict[str, Any] | None] = {}
        self._cache_lock = threading.Lock()

    # --- index file --------------------------------------------------------

    @property
    def _index_path(self) -> Path:
        return self._dir / "index.json"

    def _stamp(self) -> tuple[int, int] | None:
        """Cheap fingerprint of the index file (changes whenever it is rewritten)."""
        try:
            stat = self._index_path.stat()
        except OSError:
            return None
        return stat.st_mtime_ns, stat.st_size

    def _load_index(self, *, reload: bool = False) -> dict[str, Any] | None:
        """The current index if it describes a usable database for this config.

        The parsed index is kept in memory and re-read whenever the file changes:
        another process (the authorize CLI, the doctor) may rebuild the cache while
        the server is running.
        """
        stamp = self._stamp()
        with self._state_lock:
            if self._index_loaded and not reload and stamp == self._index_stamp:
                return self._index
        index: dict[str, Any] | None = None
        try:
            raw = json.loads(self._index_path.read_text(encoding="utf-8"))
            usable = (
                isinstance(raw, dict)
                and raw.get("schema") == SCHEMA_VERSION
                and raw.get("language") == self._language
                and (self._dir / str(raw.get("database"))).is_file()
            )
            index = raw if usable else None
        except (OSError, ValueError):
            index = None
        with self._state_lock:
            switched = (self._index or {}).get("database") != (index or {}).get("database")
            self._index = index
            self._index_loaded = True
            self._index_stamp = stamp
        if switched:
            with self._cache_lock:
                self._cache.clear()
        return index

    def _write_index(self, index: dict[str, Any]) -> None:
        tmp = self._index_path.with_name(f"index.json.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(index, indent=2), encoding="utf-8")
        os.replace(tmp, self._index_path)
        stamp = self._stamp()
        with self._state_lock:
            self._index = index
            self._index_loaded = True
            self._index_stamp = stamp
        with self._cache_lock:
            self._cache.clear()

    # --- public: lifecycle ---------------------------------------------------

    @property
    def version(self) -> str | None:
        index = self._load_index()
        return index.get("version") if index else None

    def status(self) -> ManifestStatus:
        index = self._load_index()
        with self._state_lock:
            progress, last_error = self._progress, self._last_error
        building = self._refresh_lock.locked() and progress is not None
        if index is None:
            state = "downloading" if building else ("error" if last_error else "missing")
            return ManifestStatus(state=state, language=self._language, progress=progress,
                                  last_error=last_error, cache_dir=str(self._dir))
        return ManifestStatus(
            state="ready",
            version=index.get("version"),
            language=index.get("language", self._language),
            built_at=index.get("built_at"),
            checked_at=index.get("checked_at"),
            stale=self._check_due(index) or bool(last_error),
            tables=dict(index.get("tables") or {}),
            progress=progress if building else None,
            last_error=last_error,
            cache_dir=str(self._dir),
        )

    def _check_due(self, index: dict[str, Any]) -> bool:
        try:
            checked = datetime.fromisoformat(str(index.get("checked_at")))
        except ValueError:
            return True
        return self._now() - checked >= self._check_interval

    def refresh(self, *, force: bool = False) -> ManifestStatus:
        """Make the cache current. Blocks; downloads only when Bungie has a new version.

        With an existing cache, a failed version check is recorded and the cache
        keeps serving. Without one, the failure is raised.
        """
        with self._refresh_lock:
            index = self._load_index()
            if index is not None and not force and not self._check_due(index):
                return self.status()
            with self._state_lock:
                self._progress = "checking Bungie for the current version"
            try:
                remote = self._fetch_remote_index()
                paths = self._table_paths(remote)
                current = (
                    index is not None
                    and index.get("version") == remote.get("version")
                    and index.get("paths") == paths
                )
                if current and not force:
                    assert index is not None
                    self._write_index({**index, "checked_at": self._now().isoformat()})
                else:
                    self._build(str(remote.get("version")), paths)
                with self._state_lock:
                    self._last_error = None
                    self._retry_not_before = None
            except Exception as exc:
                message = str(exc) or type(exc).__name__
                with self._state_lock:
                    self._last_error = message
                    self._progress = None
                    self._retry_not_before = self._now() + _RETRY_AFTER_FAILURE
                if index is None:
                    if isinstance(exc, (UpstreamError, ConfigError)):
                        raise
                    raise UpstreamError(
                        f"Could not download Destiny definitions: {message}"
                    ) from exc
                logger.warning("Manifest refresh failed; serving cached version %s (%s)",
                               index.get("version"), message)
            finally:
                with self._state_lock:
                    self._progress = None
            return self.status()

    def start_background_refresh(self) -> None:
        """Kick off ``refresh()`` on a daemon thread unless one is already running."""
        with self._state_lock:
            if self._refresh_thread is not None and self._refresh_thread.is_alive():
                return
            thread = threading.Thread(target=self._refresh_quietly, name="vaultpilot-manifest",
                                      daemon=True)
            self._refresh_thread = thread
        thread.start()

    def _refresh_quietly(self) -> None:
        try:
            self.refresh()
        except Exception as exc:  # recorded in status(); nothing to propagate on a thread
            logger.warning("Manifest download failed: %s", exc)

    def ensure_ready(self, wait: float = 45.0) -> None:
        """Guarantee definitions can be looked up, or raise ``ManifestUnavailableError``.

        A usable cache returns immediately (a background re-check is started when
        one is due). With no cache, the first download is started and awaited for
        up to ``wait`` seconds.
        """
        index = self._load_index()
        if index is not None:
            with self._state_lock:
                backing_off = (self._retry_not_before is not None
                               and self._now() < self._retry_not_before)
            if self._check_due(index) and not backing_off:
                # Stale-while-revalidate: answer from the cache, update behind the scenes.
                self.start_background_refresh()
            return
        self.start_background_refresh()
        with self._state_lock:
            thread = self._refresh_thread
        if thread is not None:
            thread.join(timeout=wait)  # returns as soon as the download succeeds or fails
        if self._load_index() is not None:
            return
        status = self.status()
        if status.state == "downloading":
            raise ManifestUnavailableError(
                "Destiny definitions are still downloading (first run"
                + (f"; {status.progress}" if status.progress else "")
                + ").",
                hint="This takes well under a minute. Retry shortly; manifest_status_get "
                "shows progress.",
                retry_after=10.0,
            )
        raise ManifestUnavailableError(
            "Destiny definitions could not be downloaded"
            + (f": {status.last_error}" if status.last_error else "."),
            hint="Check the connection to www.bungie.net, then retry.",
        )

    # --- public: lookups -----------------------------------------------------

    def get(self, table: str, hash_: int | str | None) -> dict[str, Any] | None:
        """The definition for ``hash_`` in ``table`` (``None`` if unknown)."""
        if hash_ is None:
            return None
        return self.get_many(table, [hash_]).get(int(hash_))

    def get_many(self, table: str, hashes: Iterable[int | str]) -> dict[int, dict[str, Any]]:
        """Definitions for many hashes at once; unknown hashes are simply absent."""
        wanted = {int(h) for h in hashes}
        found: dict[int, dict[str, Any]] = {}
        missing: list[int] = []
        with self._cache_lock:
            for h in wanted:
                key = (table, h)
                if key in self._cache:
                    cached = self._cache[key]
                    if cached is not None:
                        found[h] = cached
                else:
                    missing.append(h)
        if not missing:
            return found
        conn = self._connection()
        fetched: dict[int, dict[str, Any]] = {}
        for start in range(0, len(missing), 500):
            chunk = missing[start : start + 500]
            marks = ",".join("?" * len(chunk))
            rows = conn.execute(
                f"SELECT hash, json FROM defs WHERE tbl = ? AND hash IN ({marks})",
                [table, *chunk],
            )
            for h, text in rows:
                fetched[int(h)] = json.loads(text)
        with self._cache_lock:
            if len(self._cache) > 50_000:
                self._cache.clear()
            for h in missing:
                self._cache[(table, h)] = fetched.get(h)
        found.update(fetched)
        return found

    def all(self, table: str) -> dict[int, dict[str, Any]]:
        """Every definition in ``table`` — intended for the small tables."""
        conn = self._connection()
        rows = conn.execute("SELECT hash, json FROM defs WHERE tbl = ?", [table])
        return {int(h): json.loads(text) for h, text in rows}

    def name(self, table: str, hash_: int | str | None, default: str | None = None) -> str | None:
        """Shortcut for a definition's ``displayProperties.name``."""
        definition = self.get(table, hash_)
        if not definition:
            return default
        return (definition.get("displayProperties") or {}).get("name") or default

    # --- internals: reading --------------------------------------------------

    def _connection(self) -> sqlite3.Connection:
        index = self._load_index()
        if index is None:
            raise ManifestUnavailableError(
                "Destiny definitions are not downloaded yet.",
                hint="Retry shortly; manifest_status_get shows progress.",
                retry_after=10.0,
            )
        path = self._dir / index["database"]
        if getattr(self._local, "path", None) != path:
            old = getattr(self._local, "conn", None)
            if old is not None:
                old.close()
                self._local.conn = self._local.path = None
            try:
                conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
                conn.execute("SELECT 1 FROM defs LIMIT 1").fetchone()
            except sqlite3.Error as exc:
                # The database vanished or is unreadable: forget it so the next call rebuilds.
                with self._state_lock:
                    self._index, self._index_loaded = None, True
                raise ManifestUnavailableError(
                    "The local Destiny definitions cache is unreadable and will be rebuilt.",
                    hint="Retry in a few seconds.",
                    retry_after=10.0,
                ) from exc
            self._local.conn = conn
            self._local.path = path
        return self._local.conn

    # --- internals: fetching and building ------------------------------------

    def _get(self, url: str) -> httpx.Response:
        return self._http.get(url, headers={"User-Agent": self._user_agent})

    def _fetch_remote_index(self) -> dict[str, Any]:
        try:
            resp = self._get(MANIFEST_ENDPOINT)
            payload = resp.json()
        except httpx.HTTPError as exc:
            raise UpstreamError(f"Could not reach Bungie.net ({type(exc).__name__}).") from exc
        except ValueError as exc:
            raise UpstreamError(
                f"Bungie.net returned HTTP {resp.status_code} for the manifest index."
            ) from exc
        if not isinstance(payload, dict) or payload.get("ErrorCode") != 1:
            status = payload.get("ErrorStatus") if isinstance(payload, dict) else None
            raise UpstreamError(f"Bungie.net refused the manifest request ({status}).")
        response = payload.get("Response")
        if not isinstance(response, dict):
            raise UpstreamError("Bungie.net returned an empty manifest index.")
        return response

    def _table_paths(self, remote: dict[str, Any]) -> dict[str, str]:
        by_language = remote.get("jsonWorldComponentContentPaths") or {}
        tables = by_language.get(self._language)
        if not tables:
            raise ConfigError(
                f"Bungie has no definitions for language {self._language!r}.",
                hint="Available languages: " + ", ".join(sorted(by_language)),
            )
        missing = [t for t in TABLES if t not in tables]
        if missing:
            raise UpstreamError(f"Manifest is missing expected tables: {', '.join(missing)}")
        return {t: tables[t] for t in TABLES}

    def _build(self, version: str, paths: dict[str, str]) -> None:
        """Download every table into a fresh database, then switch the index to it."""
        self._dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha1(
            json.dumps([version, self._language, SCHEMA_VERSION, paths], sort_keys=True).encode()
        ).hexdigest()[:12]
        # Every build gets its own file name: a database that some process still has
        # open is never overwritten (which Windows would refuse anyway).
        db_name = f"definitions-{digest}-{int(self._now().timestamp())}-{os.getpid()}.sqlite3"
        tmp_path = self._dir / f"{db_name}.tmp"
        tmp_path.unlink(missing_ok=True)

        counts: dict[str, int] = {}
        conn = sqlite3.connect(tmp_path)
        try:
            conn.execute(
                "CREATE TABLE defs (tbl TEXT NOT NULL, hash INTEGER NOT NULL, json TEXT NOT NULL,"
                " PRIMARY KEY (tbl, hash)) WITHOUT ROWID"
            )
            for number, (table, path) in enumerate(paths.items(), start=1):
                with self._state_lock:
                    self._progress = f"table {number}/{len(paths)}: {table}"
                counts[table] = self._load_table(conn, table, CONTENT_BASE_URL + path)
                logger.info("Manifest %s: %d definitions", table, counts[table])
            conn.commit()
        except BaseException:
            conn.close()
            tmp_path.unlink(missing_ok=True)
            raise
        conn.close()

        os.replace(tmp_path, self._dir / db_name)
        now = self._now().isoformat()
        self._write_index({
            "schema": SCHEMA_VERSION,
            "version": version,
            "language": self._language,
            "database": db_name,
            "paths": paths,
            "tables": counts,
            "built_at": now,
            "checked_at": now,
        })
        self._remove_old_databases(keep=db_name)
        logger.info("Manifest %s ready (%d definitions)", version, sum(counts.values()))

    def _load_table(self, conn: sqlite3.Connection, table: str, url: str) -> int:
        keep = TABLES[table]
        count = 0
        batch: list[tuple[str, int, str]] = []
        try:
            with self._http.stream("GET", url, headers={"User-Agent": self._user_agent}) as resp:
                if resp.status_code != 200:
                    raise UpstreamError(
                        f"Bungie.net returned HTTP {resp.status_code} for manifest table {table}."
                    )
                for key, definition in iter_json_object_items(resp.iter_bytes(1 << 20)):
                    if not isinstance(definition, dict):
                        continue
                    text = json.dumps(project(definition, keep), separators=(",", ":"))
                    batch.append((table, int(key), text))
                    if len(batch) >= _INSERT_BATCH:
                        conn.executemany("INSERT OR REPLACE INTO defs VALUES (?, ?, ?)", batch)
                        count += len(batch)
                        batch.clear()
        except httpx.HTTPError as exc:
            raise UpstreamError(
                f"Download of manifest table {table} failed ({type(exc).__name__})."
            ) from exc
        except ValueError as exc:
            raise UpstreamError(f"Manifest table {table} was not valid JSON ({exc}).") from exc
        if batch:
            conn.executemany("INSERT OR REPLACE INTO defs VALUES (?, ?, ?)", batch)
            count += len(batch)
        if count == 0:
            raise UpstreamError(f"Manifest table {table} was empty.")
        return count

    def _remove_old_databases(self, keep: str) -> None:
        """Delete superseded databases, sparing recent ones.

        A database only minutes old may have just been built by another process
        whose index write is about to land; it is cleaned up by a later build.
        """
        cutoff = time.time() - _KEEP_RECENT_SECONDS
        for path in self._dir.glob("definitions-*.sqlite3*"):
            if path.name == keep:
                continue
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:  # still open elsewhere (Windows), or already gone
                pass
