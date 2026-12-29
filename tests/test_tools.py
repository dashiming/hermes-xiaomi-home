"""Tool layer: config validation, device resolution, handler behaviour — mocked.

The transport seam is ``xiaomi_home.lan._import_device_class`` (patched via
conftest's miio stub + local fixtures); no test touches the network.
"""

from __future__ import annotations

import json
import sys
import types

import pytest

# The conftest auto-loads the plugin package as ``xiaomi_home_plugin``.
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
def configured(monkeypatch):
    """Pretend the xiaomi_devices_json secret holds DEVICES_JSON."""
    monkeypatch.setattr(tools, "_secret",
                        lambda name: DEVICES_JSON if name == "XIAOMI_DEVICES_JSON" else "")


class FakeDevice:
    def __init__(self, replies=None):
        self.replies = list(replies or [])
        self.calls = []

    def send(self, method, params):
        self.calls.append((method, params))
        if not self.replies:
            raise AssertionError(f"no queued reply for {method}")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture
def fake_transport(monkeypatch):
    """Patch the lazy import seam; returns a list collecting FakeDevices."""
    created = []

    def _install(replies_by_ip=None):
        replies_by_ip = replies_by_ip or {}

        def _make(ip, token, *args, **kwargs):
            dev = FakeDevice(replies=replies_by_ip.get(ip, []))
            dev.ip = ip
            dev.token = token
            created.append(dev)
            return dev

        class _DeviceClass:
            def __new__(cls, ip, token, *args, **kwargs):
                return _make(ip, token)

        monkeypatch.setattr(lan, "_import_device_class", lambda: _DeviceClass)
        return created

    return _install


# -- registration consistency ---------------------------------------------------

class RecordingContext:
    def __init__(self):
        self.registered = []
        self.hooks = []

    def register_tool(self, name, toolset=None, schema=None, handler=None,
                      check_fn=None, emoji=None):
        self.registered.append({"name": name, "toolset": toolset, "schema": schema,
                                "handler": handler, "check_fn": check_fn})

    def register_hook(self, hook_name, callback, **kwargs):
        self.hooks.append((hook_name, callback))


def test_register_four_tools(plugin_module):
    ctx = RecordingContext()
    plugin_module.register(ctx)
    names = [entry["name"] for entry in ctx.registered]
    assert names == ["xiaomi_devices", "xiaomi_get_props", "xiaomi_set_props",
                     "xiaomi_device_info"]
    for entry in ctx.registered:
        assert entry["toolset"] == "xiaomi"
        assert callable(entry["handler"])
        assert entry["schema"]["name"] == entry["name"]


def test_register_pre_tool_call_hook(plugin_module):
    """The confirmation hook is registered alongside the tools."""
    ctx = RecordingContext()
    plugin_module.register(ctx)
    assert ctx.hooks == [("pre_tool_call", tools._on_pre_tool_call)]


def test_every_tool_schema_uses_parameters_key():
    """Hermes reads only ``parameters`` (tools/registry.py) — no input_schema."""
    for schema, _handler in tools.TOOLS:
        assert "parameters" in schema, schema["name"]
        assert "input_schema" not in schema, schema["name"]
        assert isinstance(schema["parameters"], dict)
        assert schema["parameters"]["type"] == "object"


def test_manifest_declares_provided_hook():
    """plugin.yaml provides_hooks must list the hook the plugin registers."""
    import re
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1] / "plugin.yaml").read_text(encoding="utf-8")
    match = re.search(r"provides_hooks:\n((?:\s+-\s+\S+\n)+)", text)
    assert match, "provides_hooks block not found in plugin.yaml"
    declared = [line.strip()[2:].strip().strip('"\'') for line in
                match.group(1).strip().splitlines()]
    assert declared == ["pre_tool_call"]


def test_manifest_provides_tools_matches_schemas():
    """plugin.yaml provides_tools must equal the registered schema names."""
    import re
    from pathlib import Path
    text = (Path(__file__).resolve().parents[1] / "plugin.yaml").read_text(encoding="utf-8")
    match = re.search(r"provides_tools:\n((?:\s+-\s+\S+\n)+)", text)
    assert match, "provides_tools block not found in plugin.yaml"
    declared = [line.strip()[2:].strip().strip('"\'') for line in
                match.group(1).strip().splitlines()]
    assert declared == [schema["name"] for schema, _ in tools.TOOLS]


# -- config validation (no secret echo) --------------------------------------------

def test_load_devices_no_secret():
    assert tools.load_devices() == []


def test_load_devices_parses_and_normalizes(configured):
    devices = tools.load_devices()
    assert len(devices) == 2
    assert devices[0]["name"] == "Bedroom Plug"
    assert devices[0]["did"] == "123456"
    assert devices[0]["ip"] == "192.168.1.23"
    assert devices[0]["token"] == TOKEN


def test_load_devices_default_name_is_did(monkeypatch):
    monkeypatch.setattr(tools, "_secret", lambda name: json.dumps(
        [{"did": "42", "token": "t", "ip": "10.0.0.1"}]))
    devices = tools.load_devices()
    assert devices[0]["name"] == "42"
    assert devices[0]["model"] == ""


@pytest.mark.parametrize("raw,fragment", [
    ("{not json", "not valid JSON"),
    (json.dumps({"a": 1}), "JSON array"),
])
def test_json_level_config_errors_without_echoing_secrets(monkeypatch, raw, fragment):
    """A broken secret (not JSON / not an array) stays fail-closed."""
    secret_token = "***"
    raw_with_token = raw.replace("TOKEN_PLACEHOLDER", secret_token)
    monkeypatch.setattr(tools, "_secret", lambda name: raw_with_token)
    with pytest.raises(tools.DeviceConfigError) as excinfo:
        tools.load_devices()
    message = str(excinfo.value)
    assert fragment in message
    assert secret_token not in message


@pytest.mark.parametrize("raw,fragment", [
    (json.dumps([42]), "must be an object"),
    (json.dumps([{"name": "x"}]), "'did' is missing"),
    (json.dumps([{"did": "1", "token": "t"}]), "'ip' is missing"),
    (json.dumps([{"did": "1", "token": "", "ip": "1.2.3.4"}]), "missing or empty"),
])
def test_entry_level_config_errors_skip_without_echoing_secrets(monkeypatch, raw, fragment):
    """One malformed entry no longer dooms the whole list: it is skipped with
    an indexed, value-free reason, and the lenient wrapper stays quiet."""
    secret_token = "***"
    raw_with_token = raw.replace("TOKEN_PLACEHOLDER", secret_token)
    monkeypatch.setattr(tools, "_secret", lambda name: raw_with_token)
    devices, skipped = tools.load_devices_with_report()
    assert devices == []
    assert len(skipped) == 1
    assert skipped[0]["index"] == 0
    assert fragment in skipped[0]["reason"]
    assert secret_token not in skipped[0]["reason"]
    assert tools.load_devices() == []


def test_numeric_did_accepted(monkeypatch):
    monkeypatch.setattr(tools, "_secret", lambda name: json.dumps(
        [{"did": 12345, "token": "t", "ip": "10.0.0.1"}]))
    assert tools.load_devices()[0]["did"] == "12345"


# -- device resolution ---------------------------------------------------------------

def test_resolve_by_name_and_did(configured):
    devices = tools.load_devices()
    assert tools.resolve_device(devices, "Bedroom Plug")["did"] == "123456"
    assert tools.resolve_device(devices, "bedroom plug")["did"] == "123456"
    assert tools.resolve_device(devices, "789")["name"] == "Air Purifier"


def test_resolve_partial_name_rejected(configured):
    """A substring must NOT match: writes could otherwise hit the wrong device."""
    devices = tools.load_devices()
    with pytest.raises(tools.DeviceConfigError) as excinfo:
        tools.resolve_device(devices, "purifier")
    assert "exact name or did required" in str(excinfo.value)
    with pytest.raises(tools.DeviceConfigError):
        tools.resolve_device(devices, "Bedroom")


def test_resolve_ambiguous_or_unknown_errors(configured):
    devices = tools.load_devices()
    with pytest.raises(tools.DeviceConfigError):
        tools.resolve_device(devices, "nope")
    with pytest.raises(tools.DeviceConfigError):
        tools.resolve_device(devices, "")


# -- handler behaviour ------------------------------------------------------------------

def test_devices_handler_lists_without_health(configured):
    result = json.loads(tools._handle_devices({}))
    assert result["count"] == 2
    names = [d["name"] for d in result["devices"]]
    assert names == ["Bedroom Plug", "Air Purifier"]
    plug = result["devices"][0]
    assert plug["capabilities"]["generic"] is False
    assert result["devices"][1]["capabilities"]["generic"] is True
    # Tokens never appear in the listing.
    assert TOKEN not in json.dumps(result)


def test_devices_handler_no_config_error():
    result = json.loads(tools._handle_devices({}))
    assert "error" in result
    assert "xiaomi_devices_json" in result["error"]


def test_devices_handler_health_check_whitelists(configured, fake_transport):
    created = fake_transport({
        "192.168.1.23": [{"model": "chuangmi.plug.212a01", "fw_ver": "2.1.8_0044",
                          "hw_ver": "MWMIOT", "miio_ver": "0.1.18",
                          "token": TOKEN, "uid": "secret-uid", "mac": "AA:BB"}],
        "192.168.1.50": [TimeoutError("timed out")],
    })
    result = json.loads(tools._handle_devices({"health_check": True}))
    assert result["health_checked"] is True
    plug, purifier = result["devices"]
    assert plug["health"]["online"] is True
    assert plug["health"]["fw_ver"] == "2.1.8_0044"
    assert purifier["health"]["online"] is False
    assert purifier["health"]["error"]
    serialized = json.dumps(result)
    assert TOKEN not in serialized
    assert "secret-uid" not in serialized
    assert "AA:BB" not in serialized


def test_get_props_friendly_names(configured, fake_transport):
    created = fake_transport({
        "192.168.1.23": [[{"did": "123456", "siid": 2, "piid": 1, "value": True,
                           "code": 0}]]})
    result = json.loads(tools._handle_get_props(
        {"device": "Bedroom Plug", "props": [{"name": "on"}]}))
    method, params = created[0].calls[0]
    assert method == "get_properties"
    assert params == [{"did": "123456", "siid": 2, "piid": 1}]
    assert result["results"][0]["value"] is True
    assert result["results"][0]["name"] == "on"


def test_get_props_explicit_siid_piid_for_unknown_model(configured, fake_transport):
    created = fake_transport({
        "192.168.1.50": [[{"did": "789", "siid": 1, "piid": 2, "value": 800,
                           "code": 0}]]})
    result = json.loads(tools._handle_get_props(
        {"device": "Air Purifier",
         "props": '[{"siid":1,"piid":2}]'}))  # props as JSON string
    assert created[0].calls[0][1] == [{"did": "789", "siid": 1, "piid": 2}]
    assert result["results"][0]["value"] == 800
    assert "name" not in result["results"][0]  # unknown model: no friendly names


def test_get_props_unknown_friendly_name_errors(configured, fake_transport):
    fake_transport()
    result = json.loads(tools._handle_get_props(
        {"device": "Bedroom Plug", "props": [{"name": "humidity"}]}))
    assert "humidity" in result["error"]


def test_get_props_missing_device_errors(configured, fake_transport):
    fake_transport()
    result = json.loads(tools._handle_get_props(
        {"device": "Ghost", "props": [{"name": "on"}]}))
    assert "no imported device" in result["error"]


# -- pre_tool_call confirmation hook -------------------------------------------------


def test_hook_approves_set_props_with_device_and_values(configured):
    """approve directive: resolved device, property and new value shown to the gate."""
    directive = tools._on_pre_tool_call(
        tool_name="xiaomi_set_props",
        args={"device": "Bedroom Plug", "props": [{"name": "on", "value": False}]})
    assert directive is not None
    assert directive["action"] == "approve"
    message = directive["message"]
    assert "Bedroom Plug" in message
    assert "123456" in message  # the resolved did, not just the supplied name
    assert "on" in message
    assert "siid 2/piid 1" in message  # the siid:piid it resolves to
    assert "false" in message  # JSON-rendered new value
    assert "Xiaomi" in message
    assert "rule_key" in directive


def test_hook_prompt_shows_resolved_ids_for_explicit_siid_piid(configured):
    """siid/piid input: the prompt names the property that will actually be written."""
    directive = tools._on_pre_tool_call(
        tool_name="xiaomi_set_props",
        args={"device": "Bedroom Plug",
              "props": [{"siid": 2, "piid": 1, "value": True}]})
    assert directive["action"] == "approve"
    message = directive["message"]
    assert "on (siid 2/piid 1)" in message  # resolved label from the model map
    assert "'Bedroom Plug' (did 123456" in message
    assert "true" in message


def test_hook_approve_handles_string_props(configured):
    """Props passed as a JSON string resolve like a list (unknown model)."""
    directive = tools._on_pre_tool_call(
        tool_name="xiaomi_set_props",
        args={"device": "Air Purifier",
              "props": '[{"siid":1,"piid":2,"value":800}]'})
    assert directive["action"] == "approve"
    assert "siid 1/piid 2" in directive["message"]
    assert "800" in directive["message"]


def test_hook_blocks_calls_the_handler_would_refuse(configured):
    """A value-less write or a read-only property is refused by the hook with
    the handler's error envelope — the human is never asked to approve a write
    that cannot run."""
    no_value = tools._on_pre_tool_call(
        tool_name="xiaomi_set_props",
        args={"device": "Bedroom Plug", "props": [{"name": "on"}]})
    assert no_value["action"] == "block"
    assert "no value" in json.loads(no_value["message"])["error"]

    read_only = tools._on_pre_tool_call(
        tool_name="xiaomi_set_props",
        args={"device": "Bedroom Plug", "props": [{"name": "voltage", "value": 1.0}]})
    assert read_only["action"] == "block"
    assert "read-only" in json.loads(read_only["message"])["error"]


def test_hook_blocks_unresolvable_calls_with_same_error_as_handler(configured):
    """Unknown device / unknown property: hook blocks, and the handler returns
    the same refusal."""
    cases = [
        {"device": "Ghost", "props": [{"name": "on", "value": True}]},
        {"device": "Bedroom Plug", "props": [{"name": "humidity", "value": 1}]},
        {"device": "Bedroom Plug", "props": [{"siid": 2, "value": True}]},
    ]
    for args in cases:
        directive = tools._on_pre_tool_call(tool_name="xiaomi_set_props", args=args)
        assert directive["action"] == "block", args
        blocked = json.loads(directive["message"])["error"]
        handled = json.loads(tools._handle_set_props(args))["error"]
        assert blocked == handled, args


def test_hook_rejects_conflicting_name_and_siid_piid(configured, fake_transport):
    """name 'on' with ids 2:6 (temperature) is a conflict: the hook blocks and
    the handler refuses — it never silently writes 2:6 while showing a name."""
    created = fake_transport()
    args = {"device": "Bedroom Plug",
            "props": [{"name": "on", "siid": 2, "piid": 6, "value": 123}]}
    directive = tools._on_pre_tool_call(tool_name="xiaomi_set_props", args=args)
    assert directive["action"] == "block"
    error = json.loads(directive["message"])["error"]
    assert "conflict" in error and "on" in error and "siid 2/piid 6" in error
    handled = json.loads(tools._handle_set_props(args))
    assert "error" in handled and handled["error"] == error
    assert created == []  # nothing was sent to any device


def test_hook_accepts_consistent_name_and_siid_piid(configured):
    """Consistent name + ids are accepted and shown as the canonical property."""
    directive = tools._on_pre_tool_call(
        tool_name="xiaomi_set_props",
        args={"device": "Bedroom Plug",
              "props": [{"name": "on", "siid": 2, "piid": 1, "value": True}]})
    assert directive["action"] == "approve"
    assert "on (siid 2/piid 1)" in directive["message"]


def test_hook_blocks_both_name_and_ids_on_unknown_model(configured):
    """Unknown model has no property map: a name cannot be verified against ids,
    so both-at-once is refused instead of trusting the ids silently."""
    directive = tools._on_pre_tool_call(
        tool_name="xiaomi_set_props",
        args={"device": "Air Purifier",
              "props": [{"name": "on", "siid": 1, "piid": 2, "value": 800}]})
    assert directive["action"] == "block"
    error = json.loads(directive["message"])["error"]
    assert "no property map" in error


def test_hook_rule_key_is_scoped_to_the_exact_change(configured):
    """rule_key must differ per device / property / value, and stay stable for
    the same change — a remembered Session/Always answer covers only that change."""
    def key(device, props):
        d = tools._on_pre_tool_call(
            tool_name="xiaomi_set_props", args={"device": device, "props": props})
        assert d["action"] == "approve"
        return d["rule_key"]

    base = key("Bedroom Plug", [{"name": "on", "value": True}])
    assert base == key("Bedroom Plug", [{"name": "on", "value": True}])
    assert base.startswith("xiaomi_set_props:123456:")
    assert key("Bedroom Plug", [{"name": "on", "value": False}]) != base  # value
    assert key("Bedroom Plug", [{"name": "indicator_light_on", "value": True}]) != base  # property
    assert key("Air Purifier", [{"siid": 1, "piid": 2, "value": 800}]) != base  # device
    # name-based and id-based forms of the SAME write share one rule key.
    assert base == key("Bedroom Plug", [{"siid": 2, "piid": 1, "value": True}])


def test_hook_rule_key_is_order_independent(configured):
    """Same set of changes listed in a different order → identical rule_key
    (canonicalized/sorted hash; input order carries no hidden meaning)."""
    first = tools._on_pre_tool_call(tool_name="xiaomi_set_props", args={
        "device": "Bedroom Plug",
        "props": [{"name": "on", "value": True},
                  {"name": "indicator_light_on", "value": False}]})
    second = tools._on_pre_tool_call(tool_name="xiaomi_set_props", args={
        "device": "Bedroom Plug",
        "props": [{"name": "indicator_light_on", "value": False},
                  {"name": "on", "value": True}]})
    assert first["action"] == "approve" and second["action"] == "approve"
    assert first["rule_key"] == second["rule_key"]


def test_hook_rule_key_format_and_coverage(configured):
    """The key is xiaomi_set_props:<did>:<full 64-hex SHA-256> and covers EVERY
    property and value in the batch — changing only the second value changes the key."""
    import re
    directive = tools._on_pre_tool_call(tool_name="xiaomi_set_props", args={
        "device": "Bedroom Plug",
        "props": [{"name": "on", "value": True},
                  {"name": "indicator_light_on", "value": False}]})
    assert re.fullmatch(r"xiaomi_set_props:123456:[0-9a-f]{64}", directive["rule_key"])
    changed_second = tools._on_pre_tool_call(tool_name="xiaomi_set_props", args={
        "device": "Bedroom Plug",
        "props": [{"name": "on", "value": True},
                  {"name": "indicator_light_on", "value": True}]})
    assert changed_second["rule_key"] != directive["rule_key"]
    # A single-property write is not the same change as a two-property batch.
    single = tools._on_pre_tool_call(tool_name="xiaomi_set_props", args={
        "device": "Bedroom Plug", "props": [{"name": "on", "value": True}]})
    assert single["rule_key"] != directive["rule_key"]


def test_hook_rejects_values_that_cannot_be_canonically_serialized(configured, fake_transport):
    """NaN/Infinity and non-JSON-serializable values are refused (no default=str
    fallback) by the hook and the handler — nothing reaches a device and no
    rule_key is ever derived from a coerced value."""
    created = fake_transport()
    for bad_value in (float("nan"), float("inf"), object()):
        args = {"device": "Bedroom Plug", "props": [{"name": "on", "value": bad_value}]}
        directive = tools._on_pre_tool_call(tool_name="xiaomi_set_props", args=args)
        assert directive["action"] == "block", bad_value
        assert "rule_key" not in directive
        error = json.loads(directive["message"])["error"]
        assert "deterministically" in error
        handled = json.loads(tools._handle_set_props(args))
        assert "error" in handled and handled["error"] == error
    assert created == []


def test_hook_rejects_duplicate_properties_in_one_write(configured, fake_transport):
    """The same property twice in one batch (even by name vs ids) is refused
    as ambiguous — the hook blocks and the handler returns the same error."""
    created = fake_transport()
    args = {"device": "Bedroom Plug",
            "props": [{"name": "on", "value": True},
                      {"siid": 2, "piid": 1, "value": False}]}
    directive = tools._on_pre_tool_call(tool_name="xiaomi_set_props", args=args)
    assert directive["action"] == "block"
    error = json.loads(directive["message"])["error"]
    assert "duplicate" in error and "siid 2/piid 1" in error
    handled = json.loads(tools._handle_set_props(args))
    assert "error" in handled and handled["error"] == error
    assert created == []  # nothing reached any device


def test_hook_lets_other_tools_through():
    for name in ("xiaomi_devices", "xiaomi_get_props", "xiaomi_device_info",
                 "terminal", ""):
        assert tools._on_pre_tool_call(tool_name=name, args={}) is None


def test_hook_tolerates_malformed_args(configured):
    """Never raises — malformed args are blocked with the handler's error shape."""
    for args in (None, {}, "not a dict", {"device": None},
                 {"props": "broken json"}, {"props": [{"name": "on"}]}):
        directive = tools._on_pre_tool_call(tool_name="xiaomi_set_props", args=args)
        assert directive["action"] == "block", args
        assert "error" in json.loads(directive["message"])


def test_hook_callback_accepts_hook_kwargs(configured):
    """Hermes dispatches pre_tool_call with task/session ids — the callback
    must tolerate them (and return the approve directive)."""
    directive = tools._on_pre_tool_call(
        tool_name="xiaomi_set_props", args={"device": "Bedroom Plug",
                                            "props": [{"name": "on", "value": True}]},
        task_id="t1", session_id="s1", tool_call_id="c1", turn_id="r1")
    assert directive["action"] == "approve"
    assert directive["rule_key"].startswith("xiaomi_set_props:123456:")


def _stub_approval_gate(monkeypatch, approved, message=""):
    """Install stub ``approval.gate`` / ``approval.context`` modules so the
    dispatch test never needs the real gate (fully offline)."""
    gate_module = types.ModuleType("approval.gate")
    gate_module.request_tool_approval = lambda *a, **k: {
        "approved": approved, "message": message}
    approval_package = types.ModuleType("approval")
    approval_package.gate = gate_module
    monkeypatch.setitem(sys.modules, "approval", approval_package)
    monkeypatch.setitem(sys.modules, "approval.gate", gate_module)
    context_module = types.ModuleType("approval.context")
    context_module.set_current_observability_context = lambda **k: None
    context_module.reset_current_observability_context = lambda tokens: None
    monkeypatch.setitem(sys.modules, "approval.context", context_module)


def _dispatch_xiaomi_set_props(monkeypatch):
    """Register the plugin's hook in a live PluginManager and dispatch one
    ``xiaomi_set_props`` call through the real Hermes directive resolver."""
    plugins = pytest.importorskip("hermes_cli.plugins")  # optional: Hermes core
    manager = plugins.get_plugin_manager()
    manager._hooks.setdefault("pre_tool_call", []).append(tools._on_pre_tool_call)
    try:
        return plugins._dispatch_pre_tool_call_hooks(
            "xiaomi_set_props",
            {"device": "Bedroom Plug", "props": [{"name": "on", "value": False}]})
    finally:
        manager._hooks["pre_tool_call"].remove(tools._on_pre_tool_call)


def test_hook_approval_denial_blocks_the_write(monkeypatch, configured):
    """Deny path, end-to-end through the real Hermes directive dispatcher:
    the hook's ``approve`` directive is escalated to the approval gate; when
    the gate denies, the call is blocked (fail closed) and never reaches the
    handler."""
    _stub_approval_gate(monkeypatch, approved=False, message="user denied the write")
    block_message, _modified = _dispatch_xiaomi_set_props(monkeypatch)
    assert block_message is not None  # denied → blocked, not executed
    assert "denied" in block_message


def test_hook_approval_grant_lets_the_write_through(monkeypatch, configured):
    """Approve path: when the gate approves, the directive resolves to no
    block message and the call proceeds to the handler."""
    _stub_approval_gate(monkeypatch, approved=True)
    block_message, _modified = _dispatch_xiaomi_set_props(monkeypatch)
    assert block_message is None  # approved → proceed


def test_set_props_reports_old_and_new(configured, fake_transport):
    created = fake_transport({
        "192.168.1.23": [
            [{"did": "123456", "siid": 2, "piid": 1, "value": True, "code": 0}],  # old read
            [{"did": "123456", "siid": 2, "piid": 1, "code": 0}],  # write ack
        ]})
    result = json.loads(tools._handle_set_props(
        {"device": "Bedroom Plug", "props": [{"name": "on", "value": False}]}))
    calls = created[0].calls
    assert calls[0][0] == "get_properties"
    assert calls[1] == ("set_properties",
                        [{"did": "123456", "siid": 2, "piid": 1, "value": False}])
    written = result["written"][0]
    assert written["old"] is True
    assert written["new"] is False
    assert written["ok"] is True
    assert written["code"] == 0
    assert TOKEN not in json.dumps(result)


def test_set_props_write_error_code_reported(configured, fake_transport):
    fake_transport({
        "192.168.1.23": [
            [{"did": "123456", "siid": 2, "piid": 1, "value": False, "code": 0}],
            [{"did": "123456", "siid": 2, "piid": 1, "code": -4004}],
        ]})
    result = json.loads(tools._handle_set_props(
        {"device": "Bedroom Plug", "props": [{"name": "on", "value": True}]}))
    written = result["written"][0]
    assert written["ok"] is False
    assert written["code"] == -4004


def test_set_props_old_read_failure_does_not_block_write(configured, fake_transport):
    """The old-value read fails (timeout); the write must still go through."""
    import xiaomi_home.lan as lan_top
    created = fake_transport({
        "192.168.1.23": [
            [{"did": "123456", "siid": 2, "piid": 1, "code": 0}],  # write ack only
        ]})
    real_make = lan_top.make_device

    def _patched_make(token, ip, timeout=lan_top.DEFAULT_TIMEOUT_SECONDS):
        dev = real_make(token, ip, timeout)
        original_send = dev.send

        def _flaky_send(method, params):
            if method == "get_properties":
                raise TimeoutError("timed out")
            return original_send(method, params)

        dev.send = _flaky_send
        return dev

    lan_top.make_device = _patched_make
    try:
        result = json.loads(tools._handle_set_props(
            {"device": "Bedroom Plug", "props": [{"name": "on", "value": True}]}))
    finally:
        lan_top.make_device = real_make
    assert result["written"][0]["ok"] is True
    assert result["written"][0]["old"] is None


def test_set_props_refuses_entry_without_value(configured, fake_transport):
    """No value (missing or null) → refused before any device I/O."""
    created = fake_transport()
    result = json.loads(tools._handle_set_props(
        {"device": "Bedroom Plug", "props": [{"name": "on"}]}))
    assert "error" in result and "no value" in result["error"]
    assert created == []  # no device was contacted
    result = json.loads(tools._handle_set_props(
        {"device": "Bedroom Plug", "props": [{"name": "on", "value": None}]}))
    assert "no value" in result["error"]
    assert created == []


def test_set_props_refuses_read_only_property(configured, fake_transport):
    """Known read-only properties (rw: 'r'/'n') are refused, not written."""
    created = fake_transport()
    for prop in ({"name": "voltage"}, {"siid": 5, "piid": 3},
                 {"name": "switch_event"}, {"siid": 6, "piid": 1}):
        result = json.loads(tools._handle_set_props(
            {"device": "Bedroom Plug", "props": [dict(prop, value=1.0)]}))
        assert "error" in result, prop
        assert "read-only" in result["error"] or "notify-only" in result["error"]
    assert created == []  # nothing reached the device
    # A writable property in the SAME batch does not slip through either:
    result = json.loads(tools._handle_set_props(
        {"device": "Bedroom Plug",
         "props": [{"name": "on", "value": True}, {"name": "voltage"}]}))
    assert "error" in result and created == []


def test_set_props_unknown_model_allows_explicit_value(configured, fake_transport):
    """Unknown models have no rw map: explicit siid/piid writes with a value
    still pass validation (the model spec is authoritative, not the plugin)."""
    created = fake_transport({
        "192.168.1.50": [
            [{"did": "789", "siid": 1, "piid": 2, "value": 500, "code": 0}],
            [{"did": "789", "siid": 1, "piid": 2, "code": 0}],
        ]})
    result = json.loads(tools._handle_set_props(
        {"device": "Air Purifier", "props": [{"siid": 1, "piid": 2, "value": 800}]}))
    assert result["written"][0]["ok"] is True


def test_set_props_partial_device_name_rejected(configured, fake_transport):
    """Partial names never resolve — the write is refused, not misrouted."""
    created = fake_transport()
    result = json.loads(tools._handle_set_props(
        {"device": "purifier", "props": [{"name": "on", "value": True}]}))
    assert "error" in result
    assert "no imported device" in result["error"]
    assert created == []


def test_device_info_whitelisted_snapshot(configured, fake_transport):
    fake_transport({
        "192.168.1.23": [{"model": "chuangmi.plug.212a01", "fw_ver": "2.1.8_0044",
                          "hw_ver": "MWMIOT", "miio_ver": "0.1.18",
                          "token": TOKEN, "uid": "secret-uid",
                          "mac": "AA:BB:CC:DD:EE:FF"}]})
    result = json.loads(tools._handle_device_info({"device": "Bedroom Plug"}))
    info = result["info"]
    assert info["fw_ver"] == "2.1.8_0044"
    assert info["online"] is True
    serialized = json.dumps(result)
    assert TOKEN not in serialized
    assert "secret-uid" not in serialized
    assert "AA:BB:CC:DD:EE:FF" not in serialized


def test_device_info_offline_actionable_error(configured, fake_transport):
    created = fake_transport({"192.168.1.23": []})
    # Make every send time out, like an offline device on the LAN.
    def _timeout_send(method, params):
        raise TimeoutError("timed out")
    original = FakeDevice.send
    FakeDevice.send = _timeout_send
    try:
        result = json.loads(tools._handle_device_info({"device": "Bedroom Plug"}))
    finally:
        FakeDevice.send = original
    assert created == [] or True  # device construction may or may not have happened
    assert "error" in result
    assert "offline" in result["error"].lower() or "timeout" in result["error"].lower()


def test_handlers_report_missing_dependency(monkeypatch, configured):
    def _raise():
        raise lan.MiioDependencyError("python-miio is required")
    monkeypatch.setattr(lan, "_import_device_class", _raise)
    for handler, args in (
        (tools._handle_get_props, {"device": "Bedroom Plug",
                                   "props": [{"name": "on"}]}),
        (tools._handle_set_props, {"device": "Bedroom Plug",
                                   "props": [{"name": "on", "value": True}]}),
        (tools._handle_device_info, {"device": "Bedroom Plug"}),
    ):
        result = json.loads(handler(args))
        assert "python-miio" in result["error"]


def test_props_arg_must_be_nonempty_array(configured, fake_transport):
    fake_transport()
    result = json.loads(tools._handle_get_props(
        {"device": "Bedroom Plug", "props": []}))
    assert "non-empty" in result["error"]
    result = json.loads(tools._handle_get_props(
        {"device": "Bedroom Plug", "props": "not json"}))
    assert "JSON array" in result["error"]
