"""Per-entry validation: one bad entry must not invalidate the whole list.

Config-level breakage (malformed JSON, non-array) stays fail-closed
(DeviceConfigError); entry-level defects are skipped with index+field
reasons that never contain device values.
"""

from __future__ import annotations

import json

import pytest

# The conftest auto-loads the plugin package as ``xiaomi_home_plugin`` and
# stubs ``_secret``/``_data_dir`` for every test (autouse fixture), so tests
# below re-point ``_secret`` at their own payload.
from xiaomi_home_plugin import tools

SECRET_TOKEN = "***"  # distinctive fake value: must never appear in a report


def _configure(monkeypatch, payload):
    monkeypatch.setattr(tools, "_secret",
                        lambda name: payload if name == "XIAOMI_DEVICES_JSON" else "")


GOOD = {"name": "Plug", "did": "111", "token": SECRET_TOKEN,
        "ip": "192.168.1.10", "model": "chuangmi.plug.212a01"}


class TestLoadDevicesWithReport:
    def test_valid_entries_load_unchanged(self, monkeypatch):
        _configure(monkeypatch, json.dumps([GOOD]))
        devices, skipped = tools.load_devices_with_report()
        assert [d["did"] for d in devices] == ["111"]
        assert skipped == []

    def test_mixed_list_skips_bad_entries_with_indexed_reasons(self, monkeypatch):
        mixed = json.dumps([
            GOOD,
            {"name": "NoIP", "did": "222", "token": SECRET_TOKEN},   # ip missing
            "not-an-object",                                          # non-dict entry
            {"name": "NoToken", "did": "333", "ip": "192.168.1.11"},  # token missing
        ])
        _configure(monkeypatch, mixed)
        devices, skipped = tools.load_devices_with_report()
        assert [d["did"] for d in devices] == ["111"]
        assert [s["index"] for s in skipped] == [1, 2, 3]
        reasons = " | ".join(s["reason"] for s in skipped)
        assert "'ip'" in reasons            # the failing field is named...
        assert "'token'" in reasons         # ...per entry...
        assert SECRET_TOKEN not in reasons  # ...but values are never echoed

    def test_all_entries_invalid_returns_empty_plus_report(self, monkeypatch):
        _configure(monkeypatch, json.dumps([{"did": "1"}, "oops"]))
        devices, skipped = tools.load_devices_with_report()
        assert devices == []
        assert [s["index"] for s in skipped] == [0, 1]

    def test_malformed_json_still_raises(self, monkeypatch):
        _configure(monkeypatch, "{not json")
        with pytest.raises(tools.DeviceConfigError):
            tools.load_devices_with_report()

    def test_non_array_json_still_raises(self, monkeypatch):
        _configure(monkeypatch, json.dumps({"name": "a single object"}))
        with pytest.raises(tools.DeviceConfigError):
            tools.load_devices_with_report()

    def test_load_devices_wrapper_stays_lenient(self, monkeypatch):
        _configure(monkeypatch, json.dumps([GOOD, {"name": "NoIP", "did": "222"}]))
        assert [d["did"] for d in tools.load_devices()] == ["111"]


class TestDevicesHandlerSkipReporting:
    def test_payload_includes_skipped_when_partial(self, monkeypatch):
        _configure(monkeypatch, json.dumps([
            GOOD,
            {"name": "NoIP", "did": "222", "token": SECRET_TOKEN},
        ]))
        out = json.loads(tools._handle_devices({}))
        assert out["count"] == 1
        assert [d["did"] for d in out["devices"]] == ["111"]
        assert [s["index"] for s in out["skipped"]] == [1]
        assert "'ip'" in out["skipped"][0]["reason"]

    def test_no_skipped_key_when_all_valid(self, monkeypatch):
        _configure(monkeypatch, json.dumps([GOOD]))
        out = json.loads(tools._handle_devices({}))
        assert "skipped" not in out

    def test_all_invalid_reports_reasons_not_a_bare_no_devices(self, monkeypatch):
        _configure(monkeypatch, json.dumps([
            {"name": "NoIP", "did": "222", "token": SECRET_TOKEN},
        ]))
        out = json.loads(tools._handle_devices({}))
        err = out["error"]
        assert "all 1 imported entries failed validation" in err
        assert "entry #0" in err and "'ip'" in err
        assert SECRET_TOKEN not in err

    def test_unconfigured_still_gives_no_devices_error(self, monkeypatch):
        _configure(monkeypatch, "")
        out = json.loads(tools._handle_devices({}))
        assert "error" in out  # NO_DEVICES_ERROR path unchanged
