"""DeviceCache: 0700 dir / 0600 file, atomic writes, whitelisted fields only."""

from __future__ import annotations

import os
import stat

import pytest

# The conftest auto-loads the plugin package as ``xiaomi_home_plugin``.
from xiaomi_home_plugin.xiaomi_home.storage import DeviceCache


def test_dir_created_with_0700(tmp_path):
    cache = DeviceCache(tmp_path / "plugin-data")
    path = cache.ensure_dir()
    assert path.is_dir()
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o700


def test_cache_file_mode_0600(tmp_path):
    cache = DeviceCache(tmp_path)
    cache.update_entry("123", name="plug", fw_ver="2.1.8")
    path = cache.data_dir / "devices_cache.json"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_roundtrip(tmp_path):
    cache = DeviceCache(tmp_path)
    cache.update_entry("123", name="plug", ip="192.168.1.23", last_health="online")
    cache.update_entry("456", name="lamp", fw_ver="1.2.3")
    loaded = cache.load()
    assert loaded["123"]["name"] == "plug"
    assert loaded["456"]["fw_ver"] == "1.2.3"
    assert cache.get("123")["ip"] == "192.168.1.23"
    assert cache.get("999") is None


def test_update_entry_merges_fields(tmp_path):
    cache = DeviceCache(tmp_path)
    cache.update_entry("123", name="plug", fw_ver="1.0")
    cache.update_entry("123", last_seen=1700000000)
    entry = cache.get("123")
    assert entry["name"] == "plug"
    assert entry["fw_ver"] == "1.0"
    assert entry["last_seen"] == 1700000000


def test_non_whitelisted_fields_dropped(tmp_path):
    """A token can never enter the metadata cache, even if a caller tries."""
    cache = DeviceCache(tmp_path)
    cache.update_entry("123", token="secret-token-value", uid=777, mac="AA:BB",
                       name="plug")
    entry = cache.get("123")
    assert "token" not in entry
    assert "uid" not in entry
    assert "mac" not in entry
    assert entry["name"] == "plug"
    raw = (cache.data_dir / "devices_cache.json").read_text(encoding="utf-8")
    assert "secret-token-value" not in raw


def test_non_scalar_values_dropped(tmp_path):
    cache = DeviceCache(tmp_path)
    cache.update_entry("123", name={"nested": "object"})
    assert cache.get("123") == {}


def test_save_is_atomic(tmp_path):
    cache = DeviceCache(tmp_path)
    cache.save({"1": {"name": "a"}})
    tmp = cache.data_dir / "devices_cache.json.tmp"
    tmp.write_text("{broken")
    cache.save({"1": {"name": "b"}})
    assert cache.load() == {"1": {"name": "b"}}
    assert not tmp.exists()


def test_load_missing_or_broken_returns_empty(tmp_path):
    cache = DeviceCache(tmp_path)
    assert cache.load() == {}
    cache.ensure_dir()
    (cache.data_dir / "devices_cache.json").write_text("not json", encoding="utf-8")
    assert cache.load() == {}
