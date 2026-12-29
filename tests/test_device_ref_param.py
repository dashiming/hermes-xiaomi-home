"""``device_ref`` parameter: schemas declare it, handlers read it, legacy works.

The Hermes gateway consumes the ``device`` argument key globally for its own
agent/user routing (``tools/user_device/dispatch.py`` pops and validates it
before any handler runs), so plugin tools must not require a parameter named
``device`` — hence the rename to ``device_ref``. Handlers still accept the
legacy ``device`` key for direct (non-gateway) callers.
"""

from __future__ import annotations

import json

import pytest

from xiaomi_home_plugin import tools

TOKEN = "***"
DEVICES_JSON = json.dumps([
    {"name": "Bedroom Plug", "did": "123456", "token": TOKEN,
     "ip": "192.168.1.23", "model": "chuangmi.plug.212a01"},
])


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(tools, "_secret",
                        lambda name: DEVICES_JSON if name == "XIAOMI_DEVICES_JSON" else "")


class TestSchemasDeclareDeviceRef:
    def test_all_three_schemas_require_device_ref_not_device(self):
        for schema in (tools.XIAOMI_GET_PROPS_SCHEMA,
                       tools.XIAOMI_SET_PROPS_SCHEMA,
                       tools.XIAOMI_DEVICE_INFO_SCHEMA):
            params = schema["parameters"]
            assert "device_ref" in params["properties"], schema["name"]
            assert "device" not in params["properties"], schema["name"]
            assert "device_ref" in params["required"], schema["name"]
            assert "device" not in params["required"], schema["name"]


class TestHandlersReadDeviceRef:
    def test_get_props_reads_device_ref(self, configured):
        # Unknown-ref error path proves the parameter was read (no LAN needed).
        out = json.loads(tools._handle_get_props(
            {"device_ref": "Nobody", "props": [{"name": "on"}]}))
        assert "no imported device matches 'Nobody'" in out["error"]

    def test_legacy_device_key_still_accepted(self, configured):
        out = json.loads(tools._handle_get_props(
            {"device": "Nobody", "props": [{"name": "on"}]}))
        assert "no imported device matches 'Nobody'" in out["error"]

    def test_resolve_write_request_reads_device_ref(self, configured):
        # Shared by the set_props handler AND the approval hook.
        device, resolved = tools._resolve_write_request(
            {"device_ref": "Bedroom Plug", "props": [{"name": "on", "value": True}]})
        assert device["did"] == "123456"
        assert (resolved[0]["siid"], resolved[0]["piid"]) == (2, 1)

    def test_device_info_reads_device_ref(self, configured):
        out = json.loads(tools._handle_device_info({"device_ref": "Nobody"}))
        assert "no imported device matches 'Nobody'" in out["error"]


class TestAuditReadsDeviceRef:
    def test_audit_event_from_device_ref(self):
        ev = tools._audit_event("xiaomi_get_props", {"device_ref": "Plug"}, {}, 1.0)
        assert ev["device_ref"] == "Plug"

    def test_audit_event_from_legacy_device(self):
        ev = tools._audit_event("xiaomi_get_props", {"device": "Plug"}, {}, 1.0)
        assert ev["device_ref"] == "Plug"
