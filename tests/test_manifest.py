"""The manifest pipeline: stream parsing, projection, build, freshness, lookups.

The tables under tests/fixtures/manifest are a real subset of Bungie's
definitions, served through the same download path the live server uses.
"""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from conftest import NOW, FakeBungie
from vaultpilot.bungie import manifest as mf
from vaultpilot.bungie.manifest import Manifest, iter_json_object_items, project
from vaultpilot.envelope import ConfigError, ManifestUnavailableError, UpstreamError

GJALLARHORN = 1363886209
VAULT_BUCKET = 138197802


# --- streaming parser ---

def _chunks(text: str, size: int) -> list[bytes]:
    data = text.encode("utf-8")
    return [data[i:i + size] for i in range(0, len(data), size)]


@pytest.mark.parametrize("size", [1, 2, 3, 7, 64, 100_000])
def test_stream_parser_matches_json_loads_at_any_chunk_size(size: int):
    # Multi-byte characters and escapes split across chunk boundaries are the hard part.
    document = {
        "1": {"name": "Xûr’s “Treasure”", "nested": {"a": [1, 2.5, None, True], "b": "é"}},
        "22": {"text": 'quote " and \\ backslash', "empty": {}},
        "333": [1, 2, 3],
        "4444": "string value",
        "55555": 12345,
    }
    text = json.dumps(document, ensure_ascii=False)
    assert dict(iter_json_object_items(_chunks(text, size))) == document


def test_stream_parser_handles_empty_object_whitespace_and_bom():
    assert list(iter_json_object_items([b"{}"])) == []
    assert dict(iter_json_object_items([b'\xef\xbb\xbf {\n "a" : 1 ,\n "b" : 2 }\n'])) == {
        "a": 1, "b": 2}


@pytest.mark.parametrize("bad", [b"[1, 2]", b'{"a": 1', b'{"a" 1}', b"not json"])
def test_stream_parser_rejects_malformed_input(bad: bytes):
    with pytest.raises(ValueError):
        list(iter_json_object_items([bad]))


def test_project_keeps_only_requested_paths_and_drops_empties():
    definition = {"displayProperties": {"name": "Thing", "icon": "/x.png", "description": ""},
                  "inventory": {"tierType": 0, "tierTypeName": "Basic", "junk": 1},
                  "equippable": False, "itemCategoryHashes": []}
    kept = project(definition, ("displayProperties.name", "displayProperties.description",
                                "inventory.tierType", "equippable", "itemCategoryHashes",
                                "missing.path"))
    # Falsy-but-meaningful values (0, False) survive; empty strings and lists do not.
    assert kept == {"displayProperties": {"name": "Thing"}, "inventory": {"tierType": 0},
                    "equippable": False}
    assert project(definition, None) is definition


# --- build + lookups ---

def test_build_resolves_real_definitions(manifest: Manifest):
    item = manifest.get(mf.ITEM, GJALLARHORN)
    assert item["displayProperties"]["name"] == "Gjallarhorn"
    assert item["itemTypeAndTierDisplayName"] == "Exotic Rocket Launcher"
    assert item["inventory"]["tierTypeName"] == "Exotic"
    assert item["equippingBlock"]["uniqueLabel"] == "exotic_weapon"
    assert "icon" not in item["displayProperties"]  # projected away
    assert manifest.name(mf.BUCKET, VAULT_BUCKET) == "General"
    assert manifest.get(mf.BUCKET, VAULT_BUCKET)["itemCount"] == 1300
    assert manifest.name(mf.CLASS, 2271682572) == "Warlock"


def test_lookups_accept_string_hashes_and_tolerate_unknown_ones(manifest: Manifest):
    assert manifest.get(mf.ITEM, str(GJALLARHORN))["displayProperties"]["name"] == "Gjallarhorn"
    assert manifest.get(mf.ITEM, 42) is None
    assert manifest.get(mf.ITEM, None) is None
    assert manifest.name(mf.ITEM, 42, default="?") == "?"
    found = manifest.get_many(mf.ITEM, [GJALLARHORN, 42, GJALLARHORN])
    assert list(found) == [GJALLARHORN]
    assert len(manifest.all(mf.CLASS)) == 3


def test_status_reports_version_and_counts(manifest: Manifest):
    status = manifest.status()
    assert status.state == "ready"
    assert status.version == "fixture.26.10.13.2000-1-bnet.66137"
    assert not status.stale
    assert status.tables[mf.ITEM] == 34
    assert status.as_dict()["definitions"] == sum(status.tables.values())


def test_cache_is_reused_by_a_new_process_without_network(manifest: Manifest, tmp_path):
    def offline(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected request to {request.url}")

    reopened = Manifest(tmp_path / "manifest",
                        http=httpx.Client(transport=httpx.MockTransport(offline)),
                        now=lambda: NOW + timedelta(minutes=5))
    reopened.ensure_ready()
    assert reopened.name(mf.ITEM, GJALLARHORN) == "Gjallarhorn"


# --- freshness ---

def test_refresh_is_a_no_op_until_the_check_interval_passes(bungie: FakeBungie, tmp_path):
    clock = {"now": NOW}
    m = Manifest(tmp_path / "m", http=bungie.client(), now=lambda: clock["now"])
    m.refresh()
    before = len(bungie.requests)
    m.refresh()
    assert len(bungie.requests) == before  # not due yet: no network at all

    clock["now"] = NOW + timedelta(hours=7)
    assert m.status().stale
    m.refresh()
    # Due: the index is re-checked, the version is unchanged, so no tables are fetched.
    assert len(bungie.calls("/Platform/Destiny2/Manifest/")) == 2
    assert len(bungie.calls("/common/destiny2_content/")) == len(mf.TABLES)
    assert not m.status().stale


def test_new_bungie_version_triggers_a_rebuild(bungie: FakeBungie, tmp_path):
    clock = {"now": NOW}
    m = Manifest(tmp_path / "m", http=bungie.client(), now=lambda: clock["now"])
    m.refresh()
    assert m.name(mf.ITEM, GJALLARHORN) == "Gjallarhorn"  # opens a reader on the old database

    bungie.manifest_index["Response"]["version"] = "fixture.next"
    clock["now"] = NOW + timedelta(hours=7)
    m.refresh()
    assert m.version == "fixture.next"
    assert m.name(mf.ITEM, GJALLARHORN) == "Gjallarhorn"  # served from the new database


def test_superseded_databases_are_removed_once_no_longer_recent(bungie: FakeBungie, tmp_path):
    clock = {"now": NOW}
    m = Manifest(tmp_path / "m", http=bungie.client(), now=lambda: clock["now"])

    def databases() -> list:
        return sorted((tmp_path / "m").glob("definitions-*.sqlite3"))

    def rebuild(version: str) -> None:
        bungie.manifest_index["Response"]["version"] = version
        clock["now"] += timedelta(hours=7)
        m.refresh()

    m.refresh()
    rebuild("fixture.2")
    # The previous database is minutes old: it may belong to a build another process
    # has not finished publishing, so it is spared for now.
    assert len(databases()) == 2
    hour_ago = time.time() - 3600
    for path in databases():
        os.utime(path, (hour_ago, hour_ago))
    rebuild("fixture.3")
    assert len(databases()) == 1
    assert m.version == "fixture.3" and m.name(mf.ITEM, GJALLARHORN) == "Gjallarhorn"


def test_rebuild_by_another_process_is_picked_up_while_running(bungie: FakeBungie, tmp_path):
    """The authorize CLI or the doctor may rebuild the cache under a running server."""
    server = Manifest(tmp_path / "m", http=bungie.client(), now=lambda: NOW)
    server.refresh()
    assert server.name(mf.ITEM, GJALLARHORN) == "Gjallarhorn"
    old_database = next((tmp_path / "m").glob("definitions-*.sqlite3"))

    bungie.manifest_index["Response"]["version"] = "fixture.other-process"
    other = Manifest(tmp_path / "m", http=bungie.client(),
                     now=lambda: NOW + timedelta(hours=7))
    other.refresh()
    old_database.unlink()  # what a later cleanup would do

    assert server.version == "fixture.other-process"
    assert server.name(mf.ITEM, GJALLARHORN) == "Gjallarhorn"
    assert server.get(mf.BUCKET, VAULT_BUCKET)["itemCount"] == 1300
    # A refresh by the server must not point the shared index back at its old database.
    server.refresh()
    assert json.loads((tmp_path / "m" / "index.json").read_text())["version"] == \
        "fixture.other-process"


def test_database_deleted_under_a_running_server_recovers(bungie: FakeBungie, tmp_path):
    m = Manifest(tmp_path / "m", http=bungie.client(), now=lambda: NOW)
    m.refresh()
    for path in (tmp_path / "m").glob("definitions-*.sqlite3"):
        path.unlink()
    with pytest.raises(ManifestUnavailableError) as err:
        m.get(mf.ITEM, GJALLARHORN)  # this thread had no connection open yet
    assert err.value.retry_after
    m.ensure_ready(wait=30)  # the next tool call rebuilds
    assert m.name(mf.ITEM, GJALLARHORN) == "Gjallarhorn"


def test_vanished_database_is_reported_then_rebuilt(bungie: FakeBungie, tmp_path):
    m = Manifest(tmp_path / "m", http=bungie.client(), now=lambda: NOW)
    m.refresh()
    for path in (tmp_path / "m").glob("definitions-*.sqlite3"):
        path.unlink()
    (tmp_path / "m" / "index.json").touch()  # unchanged content, database gone
    assert m.status().state == "missing"
    m.ensure_ready(wait=30)  # downloads again
    assert m.name(mf.ITEM, GJALLARHORN) == "Gjallarhorn"


def test_failed_update_keeps_serving_the_existing_cache(bungie: FakeBungie, tmp_path):
    clock = {"now": NOW}
    m = Manifest(tmp_path / "m", http=bungie.client(), now=lambda: clock["now"])
    m.refresh()

    bungie.manifest_index["Response"]["version"] = "fixture.broken"
    bungie.manifest_table_status = 503
    clock["now"] = NOW + timedelta(hours=7)
    status = m.refresh()  # must not raise
    assert status.state == "ready"
    assert status.version == "fixture.26.10.13.2000-1-bnet.66137"
    assert "503" in (status.last_error or "")
    assert status.stale
    assert m.name(mf.ITEM, GJALLARHORN) == "Gjallarhorn"
    assert not list((tmp_path / "m").glob("*.tmp"))  # the partial build was cleaned up


def test_first_download_failure_is_raised_and_reported(bungie: FakeBungie, tmp_path):
    bungie.manifest_table_status = 503
    m = Manifest(tmp_path / "m", http=bungie.client(), now=lambda: NOW)
    with pytest.raises(UpstreamError):
        m.refresh()
    assert m.status().state == "error"
    with pytest.raises(ManifestUnavailableError):
        m.get(mf.ITEM, GJALLARHORN)


def test_ensure_ready_downloads_on_first_use(bungie: FakeBungie, tmp_path):
    m = Manifest(tmp_path / "m", http=bungie.client(), now=lambda: NOW)
    assert m.status().state == "missing"
    m.ensure_ready(wait=30)
    assert m.status().state == "ready"


def test_ensure_ready_reports_an_unreachable_bungie(tmp_path):
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    m = Manifest(tmp_path / "m", http=httpx.Client(transport=httpx.MockTransport(down)),
                 now=lambda: NOW)
    with pytest.raises(ManifestUnavailableError) as err:
        m.ensure_ready(wait=10)
    assert "www.bungie.net" in (err.value.hint or "")


def test_unknown_language_is_a_config_error(bungie: FakeBungie, tmp_path):
    m = Manifest(tmp_path / "m", http=bungie.client(), language="xx", now=lambda: NOW)
    with pytest.raises(ConfigError) as err:
        m.refresh()
    assert "Available languages: en" in (err.value.hint or "")


def test_cache_built_for_another_language_or_schema_is_not_reused(manifest: Manifest, tmp_path,
                                                                 bungie: FakeBungie):
    other = Manifest(tmp_path / "manifest", http=bungie.client(), language="fr",
                     now=lambda: datetime(2026, 12, 1, 13, 1, tzinfo=UTC))
    assert other.status().state == "missing"


def test_failed_update_check_backs_off_instead_of_retrying_on_every_call(tmp_path,
                                                                         bungie: FakeBungie):
    clock = {"now": NOW}
    attempts = {"n": 0}
    offline = {"on": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if offline["on"]:
            attempts["n"] += 1
            raise httpx.ConnectError("offline", request=request)
        return bungie.handle(request)

    m = Manifest(tmp_path / "m", http=httpx.Client(transport=httpx.MockTransport(handler)),
                 now=lambda: clock["now"])
    m.refresh()
    offline["on"] = True
    clock["now"] = NOW + timedelta(hours=7)  # an update check is now due

    def settle() -> None:
        m.ensure_ready()
        if m._refresh_thread is not None:
            m._refresh_thread.join(timeout=10)

    settle()
    assert attempts["n"] == 1 and m.status().last_error
    for _ in range(5):  # a burst of tool calls while offline
        settle()
    assert attempts["n"] == 1
    assert m.name(mf.ITEM, GJALLARHORN) == "Gjallarhorn"  # still answering from the cache
    clock["now"] += timedelta(minutes=6)  # the back-off has passed
    settle()
    assert attempts["n"] == 2


def test_relative_cache_directory_is_supported(bungie: FakeBungie, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    m = Manifest("relative/cache", http=bungie.client(), now=lambda: NOW)
    m.refresh()
    assert m.name(mf.ITEM, GJALLARHORN) == "Gjallarhorn"
    assert (tmp_path / "relative" / "cache" / "index.json").is_file()
