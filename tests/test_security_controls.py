"""Security controls: capability permissions, device allowlist, idempotency,
no blind write retry, timeout config, and the execution audit log."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from xiaomi_home_plugin import tools
from xiaomi_home_plugin.xiaomi_home import lan

TOKEN = "0123456789abcdef0123456789abcdef"  # obviously fake test token
DEVICES_JSON = json.dumps([
    {"name": "Bedroom Plug", "did": "123456", "token": TOKEN,
     "ip": "192.168.1.23", "model": "chuangmi.plug.212a01"},
    {"name": "Air Purifier", "did": "789", "token": TOKEN,
     "ip": "192.168.1.50", "model": "zhimi.airpurifier.m1"},
])


@pytest.fixture
def configured(monkeypatch, tmp_path):
    monkeypatch.setattr(
        tools, "_secret",
        lambda name: DEVICES_JSON if name == "XIAOMI_DEVICES_JSON" else "")
    monkeypatch.setattr(tools, "_data_dir", lambda: tmp_path)
    settings: dict = {}
    monkeypatch.setattr(
        tools, "_settings_provider",
        lambda key, default="": settings.get(key, default))
    return settings


class FakeDevice:
    def __init__(self, replies=None):
        self.replies = list(replies or [])
        self.calls = []

    def send(self, method, params):
        self.calls.append((method, params))
        reply = self.replies.pop(0) if self.replies else None
        if isinstance(reply, Exception):
            raise reply
        if reply is None:
            raise AssertionError(f"no queued reply for {method}")
        return reply


@pytest.fixture
def fake_transport(monkeypatch):
    created = []

    def _install(replies_by_ip=None):
        replies_by_ip = replies_by_ip or {}

        class _DeviceClass:
            def __new__(cls, ip, token, *args, **kwargs):
                dev = FakeDevice(replies=replies_by_ip.get(ip, []))
                dev.ip, dev.token = ip, token
                dev.kwargs = kwargs
                created.append(dev)
                return dev

        monkeypatch.setattr(lan, "_import_device_class", lambda: _DeviceClass)
        return created

    return _install


class RecordingContext:
    def __init__(self, settings=None):
        self.registered = []
        self.hooks = []
        self.settings = settings or {}

    def register_tool(self, name, toolset=None, schema=None, handler=None,
                      check_fn=None, emoji=None):
        self.registered.append({"name": name, "handler": handler, "schema": schema})

    def register_hook(self, hook_name, callback, **kwargs):
        self.hooks.append((hook_name, callback))

    def get_config(self, key, default=""):
        return self.settings.get(key, default)


# -- capability permissions ------------------------------------------------------


def test_read_only_scope_blocks_write_and_hook_blocks_it(configured):
    configured["xiaomi_permissions"] = "read"
    result = json.loads(tools._handle_set_props(
        {"device": "Bedroom Plug", "props": [{"name": "on", "value": True}]}))
    assert "permission scope" in result["error"]
    assert "'write'" in result["error"]

    hook = tools._on_pre_tool_call(
        "xiaomi_set_props",
        {"device": "Bedroom Plug", "props": [{"name": "on", "value": True}]})
    assert hook["action"] == "block"
    assert "permission scope" in hook["message"]


def test_unknown_permission_scope_fails_closed(configured):
    configured["xiaomi_permissions"] = "read,superuser"
    result = json.loads(tools._handle_devices({}))
    assert "unknown permission scope" in result["error"]


def test_read_scope_disables_even_listing(configured):
    configured["xiaomi_permissions"] = "write"
    result = json.loads(tools._handle_devices({}))
    assert "requires the 'read' permission scope" in result["error"]


# -- per-device allowlist ----------------------------------------------------------


def test_allowlist_filters_listing_and_blocks_other_devices(configured):
    configured["xiaomi_allowed_devices"] = "123456"
    listed = json.loads(tools._handle_devices({}))
    assert listed["count"] == 1
    assert listed["devices"][0]["did"] == "123456"
    assert listed["allowlist_filtered"] is True

    blocked = json.loads(tools._handle_get_props(
        {"device": "Air Purifier", "props": [{"siid": 2, "piid": 1}]}))
    assert "not in xiaomi_allowed_devices" in blocked["error"]

    hook = tools._on_pre_tool_call(
        "xiaomi_set_props",
        {"device": "Air Purifier", "props": [{"siid": 2, "piid": 1, "value": True}]})
    assert hook["action"] == "block"
    assert "not in xiaomi_allowed_devices" in hook["message"]


def test_allowlist_accepts_case_insensitive_exact_name(configured):
    configured["xiaomi_allowed_devices"] = "bedroom plug, Air Purifier"
    listed = json.loads(tools._handle_devices({}))
    assert listed["count"] == 2


def test_allowlist_matching_nothing_returns_clear_error(configured):
    configured["xiaomi_allowed_devices"] = "does-not-exist"
    result = json.loads(tools._handle_devices({}))
    assert "no imported device is permitted by xiaomi_allowed_devices" in result["error"]


# -- idempotency -------------------------------------------------------------------


class _Reply:
    """Helper building the two replies one xiaomi_set_props property needs."""

    @staticmethod
    def read(value=False):
        return [{"did": "123456", "siid": 2, "piid": 1, "value": value, "code": 0}]

    @staticmethod
    def write(code=0):
        return [{"did": "123456", "siid": 2, "piid": 1, "code": code}]


def test_idempotent_write_replays_without_touching_the_device(configured, fake_transport):
    created = fake_transport({"192.168.1.23": [
        _Reply.read(False), _Reply.write(),
        # no further replies queued: a second real write would fail the fake
    ]})
    args = {"device": "Bedroom Plug", "props": [{"siid": 2, "piid": 1, "value": True}],
            "idempotency_key": "plug-on-1"}

    first = json.loads(tools._handle_set_props(args))
    assert first["written"][0]["ok"] is True
    calls_after_first = len(created[0].calls)

    second = json.loads(tools._handle_set_props(dict(args)))
    assert second.get("idempotent_replay") is True
    assert second["written"] == first["written"]
    assert len(created[0].calls) == calls_after_first  # no extra device I/O

    # the approval hook also skips re-approval for a cached replay
    assert tools._on_pre_tool_call("xiaomi_set_props", dict(args)) is None


def test_same_key_with_different_request_is_refused(configured, fake_transport):
    fake_transport({"192.168.1.23": [_Reply.read(False), _Reply.write()]})
    first = json.loads(tools._handle_set_props(
        {"device": "Bedroom Plug", "props": [{"siid": 2, "piid": 1, "value": True}],
         "idempotency_key": "same-key"}))
    assert first["written"][0]["ok"] is True

    conflict = json.loads(tools._handle_set_props(
        {"device": "Bedroom Plug", "props": [{"siid": 2, "piid": 1, "value": False}],
         "idempotency_key": "same-key"}))
    assert "already used for a different request" in conflict["error"]
    hook = tools._on_pre_tool_call(
        "xiaomi_set_props",
        {"device": "Bedroom Plug", "props": [{"siid": 2, "piid": 1, "value": False}],
         "idempotency_key": "same-key"})
    assert hook["action"] == "block"


def test_invalid_idempotency_key_is_refused(configured):
    result = json.loads(tools._handle_set_props(
        {"device": "Bedroom Plug", "props": [{"siid": 2, "piid": 1, "value": True}],
         "idempotency_key": "x" * 200}))
    assert "idempotency_key too long" in result["error"]


# -- timeout / failure recovery ----------------------------------------------------


def test_write_timeout_is_not_retried_and_marks_outcome_unknown(configured, fake_transport):
    created = fake_transport({"192.168.1.23": [
        _Reply.read(False), TimeoutError("timed out")]})
    result = json.loads(tools._handle_set_props(
        {"device": "Bedroom Plug", "props": [{"siid": 2, "piid": 1, "value": True}]}))
    assert result["written"][0]["ok"] is False
    assert result["outcome_unknown"] is True
    assert "NOT retried" in result["note"]
    write_calls = [c for c in created[0].calls if c[0] == "set_properties"]
    assert len(write_calls) == 1  # a timed-out write must never be re-sent blindly


def test_read_timeout_is_retried_once(configured, fake_transport):
    created = fake_transport({"192.168.1.23": [
        TimeoutError("timed out"), [{"did": "123456", "siid": 2, "piid": 1,
                                     "value": False, "code": 0}]]})
    result = json.loads(tools._handle_get_props(
        {"device": "Bedroom Plug", "props": [{"siid": 2, "piid": 1}]}))
    assert "error" not in result
    assert len([c for c in created[0].calls if c[0] == "get_properties"]) == 2


def test_configured_timeout_is_forwarded_to_the_device(configured, fake_transport):
    configured["xiaomi_timeout_seconds"] = "7.5"
    created = fake_transport({"192.168.1.23": [
        [{"did": "123456", "siid": 2, "piid": 1, "value": False, "code": 0}]]})
    json.loads(tools._handle_get_props(
        {"device": "Bedroom Plug", "props": [{"siid": 2, "piid": 1}]}))
    assert created[0].kwargs.get("timeout") == 7.5


def test_timeout_setting_is_clamped(configured):
    configured["xiaomi_timeout_seconds"] = "99"
    assert tools._timeout_seconds() == 30.0
    configured["xiaomi_timeout_seconds"] = "0.1"
    assert tools._timeout_seconds() == 1.0
    configured["xiaomi_timeout_seconds"] = "not-a-number"
    assert tools._timeout_seconds() == lan.DEFAULT_TIMEOUT_SECONDS


# -- execution audit ----------------------------------------------------------------


def test_audit_log_records_tool_calls_without_secrets(configured, fake_transport):
    fake_transport({"192.168.1.23": [_Reply.read(False), _Reply.write()]})
    ctx = RecordingContext(settings=configured)
    from xiaomi_home_plugin import register
    register(ctx)
    handlers = {entry["name"]: entry["handler"] for entry in ctx.registered}

    handlers["xiaomi_devices"]({})
    write_args = {"device": "Bedroom Plug", "props": [{"siid": 2, "piid": 1, "value": True}]}
    tools._on_pre_tool_call("xiaomi_set_props", write_args)
    handlers["xiaomi_set_props"](write_args)

    log_path = Path(tools._data_dir()) / "audit.jsonl"
    assert log_path.exists()
    text = log_path.read_text(encoding="utf-8")
    assert TOKEN not in text
    assert '"value":true' not in text  # write values are stored as hashes only
    events = [json.loads(line) for line in text.splitlines()]
    devices_ev = next(e for e in events if e["tool"] == "xiaomi_devices")
    assert devices_ev["event"] == "tool_call"
    assert devices_ev["action"] == "read"
    assert devices_ev["outcome"] == "ok"
    assert "duration_ms" in devices_ev

    write_ev = next(e for e in events
                    if e["event"] == "tool_call" and e["tool"] == "xiaomi_set_props")
    assert write_ev["action"] == "write"
    assert write_ev["target"] == "123456"
    assert write_ev["writes"][0]["siid"] == 2
    assert len(write_ev["writes"][0]["new_sha256"]) == 16
    assert "request_sha256" in write_ev

    approval_events = [e for e in events if e["event"] == "approval"]
    assert approval_events[0]["action"] == "request"
    assert approval_events[0]["rule_key"].startswith("xiaomi_set_props:123456:")


def test_audit_log_can_be_disabled(configured):
    configured["xiaomi_audit_log"] = "false"
    ctx = RecordingContext(settings=configured)
    from xiaomi_home_plugin import register
    register(ctx)
    handlers = {entry["name"]: entry["handler"] for entry in ctx.registered}
    handlers["xiaomi_devices"]({})
    assert not (Path(tools._data_dir()) / "audit.jsonl").exists()
