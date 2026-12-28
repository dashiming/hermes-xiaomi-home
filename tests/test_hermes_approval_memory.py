"""Real Hermes approval-gate memory, scoped by the plugin's rule_key.

These tests only run where Hermes core is importable (``hermes_cli.plugins`` /
``approval.gate``); in a standalone plugin test env the module is skipped.
They drive the REAL plugin ``pre_tool_call`` hook through Hermes' real
dispatcher and the real ``approval.gate.request_tool_approval`` gate — only the
interactive prompt answer is scripted — and assert that a remembered
Session/Always answer covers ONLY the exact (device, property, value) change:
same change → no second prompt; different value / different device / different
property → prompt again; a denied write never reaches the handler.
"""

from __future__ import annotations

import json

import pytest

pytest.importorskip("hermes_cli.plugins")

from approval import gate as approval  # noqa: E402
from approval import prompt as approval_prompt  # noqa: E402
import approval.context as approval_context  # noqa: E402
from hermes_constants import (  # noqa: E402
    reset_hermes_home_override,
    set_hermes_home_override,
)

from xiaomi_home_plugin import tools  # noqa: E402

TOKEN = "0123456789abcdef0123456789abcdef"
DEVICES_JSON = json.dumps([
    {"name": "Bedroom Plug", "did": "123456", "token": TOKEN,
     "ip": "192.168.1.23", "model": "chuangmi.plug.212a01"},
    {"name": "Living Room Plug", "did": "654321", "token": TOKEN,
     "ip": "192.168.1.24", "model": "chuangmi.plug.212a01"},
])


def _args(device, name, value):
    return {"device": device, "props": [{"name": name, "value": value}]}


@pytest.fixture
def hermes_env(tmp_path, monkeypatch):
    home = tmp_path / "hermes-home"
    home.mkdir()
    (home / "config.yaml").write_text("command_allowlist: []\n", encoding="utf-8")
    token = set_hermes_home_override(home)
    for var in ("HERMES_EXEC_ASK", "HERMES_INTERACTIVE", "HERMES_GATEWAY_SESSION",
                "HERMES_SESSION_PLATFORM", "HERMES_SESSION_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(tools, "_secret",
                        lambda name: DEVICES_JSON if name == "XIAOMI_DEVICES_JSON" else "")
    monkeypatch.setattr(approval, "get_current_session_key",
                        lambda default="default": "test-session")
    monkeypatch.setattr(approval_context, "get_current_session_key",
                        lambda default="default": "test-session")
    monkeypatch.setattr(approval, "is_current_session_yolo_enabled", lambda: False)
    monkeypatch.setattr(approval, "_YOLO_MODE_FROZEN", False, raising=False)
    monkeypatch.setattr(approval, "_is_interactive_cli", lambda: True)
    monkeypatch.setattr(approval, "_is_gateway_approval_context", lambda: False)
    monkeypatch.setattr(approval_context, "_is_gateway_approval_context", lambda: False)
    monkeypatch.setattr(approval, "_resolve_cli_approval_callback", lambda cb=None: None)
    for name in ("_is_single_query_approval_context", "_is_cron_approval_context",
                 "_is_unattended_turn_approval_context", "_is_unattended_platform_approval_context"):
        for mod in (approval, approval_context):
            if hasattr(mod, name):
                monkeypatch.setattr(mod, name, lambda: False)
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
    approval.load_permanent(set())
    approval.clear_session("test-session")
    try:
        yield home
    finally:
        approval.clear_session("test-session")
        approval.load_permanent(set())
        reset_hermes_home_override(token)


@pytest.fixture
def prompts(monkeypatch):
    state = {"answers": [], "calls": []}

    def fake_prompt(*args, **kwargs):
        state["calls"].append((args, kwargs))
        assert state["answers"], "unexpected approval prompt (no scripted answer left)"
        return state["answers"].pop(0)

    monkeypatch.setattr(approval, "prompt_dangerous_approval", fake_prompt)
    monkeypatch.setattr(approval_prompt, "prompt_dangerous_approval", fake_prompt)
    return state


@pytest.fixture
def dispatch():
    import hermes_cli.plugins as hp

    manager = hp.get_plugin_manager()
    manager._hooks.setdefault("pre_tool_call", []).append(tools._on_pre_tool_call)
    try:
        yield lambda args: hp._dispatch_pre_tool_call_hooks("xiaomi_set_props", args)
    finally:
        manager._hooks["pre_tool_call"].remove(tools._on_pre_tool_call)


def test_always_approval_is_scoped_to_the_exact_change(hermes_env, prompts, dispatch):
    change = _args("Bedroom Plug", "on", True)
    prompts["answers"] = ["always", "deny", "once"]

    block, _ = dispatch(change)
    assert block is None
    assert len(prompts["calls"]) == 1

    # Same device + property + value again: remembered always grant, no prompt.
    block, _ = dispatch(change)
    assert block is None
    assert len(prompts["calls"]) == 1

    # Same device/property, DIFFERENT value: must ask again (scripted deny).
    block, _ = dispatch(_args("Bedroom Plug", "on", False))
    assert block is not None and "denied" in block.lower()
    assert len(prompts["calls"]) == 2

    # Different device, same property + value: must ask again (scripted once).
    block, _ = dispatch(_args("Living Room Plug", "on", True))
    assert block is None
    assert len(prompts["calls"]) == 3

    # Different property on the same device: must ask again (scripted deny).
    prompts["answers"] = ["deny"]
    block, _ = dispatch(_args("Bedroom Plug", "indicator_light_on", True))
    assert block is not None
    assert len(prompts["calls"]) == 4


def test_session_approval_is_scoped_to_the_exact_change(hermes_env, prompts, dispatch):
    change = _args("Bedroom Plug", "on", True)
    prompts["answers"] = ["session", "deny", "deny"]

    assert dispatch(change)[0] is None
    assert len(prompts["calls"]) == 1

    # Same change inside the session: remembered, no prompt.
    assert dispatch(change)[0] is None
    assert len(prompts["calls"]) == 1

    # Different value: prompts again.
    assert dispatch(_args("Bedroom Plug", "on", False))[0] is not None
    assert len(prompts["calls"]) == 2

    # Different device: prompts again.
    assert dispatch(_args("Living Room Plug", "on", True))[0] is not None
    assert len(prompts["calls"]) == 3


def test_always_grant_uses_the_plugin_rule_key(hermes_env, prompts, dispatch):
    args = _args("Bedroom Plug", "on", True)
    rule_key = tools._on_pre_tool_call(tool_name="xiaomi_set_props", args=args)["rule_key"]
    assert rule_key.startswith("xiaomi_set_props:123456:")
    prompts["answers"] = ["always"]

    assert dispatch(args)[0] is None
    assert approval.is_approved("test-session", f"plugin_rule:{rule_key}")
    # The Always grant was persisted to the profile's command_allowlist ...
    config_text = (hermes_env / "config.yaml").read_text(encoding="utf-8")
    assert f"plugin_rule:{rule_key}" in config_text
    # ... and the bare tool name / a truncated digest is NOT what got remembered.
    assert not approval.is_approved("test-session", "plugin_rule:xiaomi_set_props")
    assert not approval.is_approved(
        "test-session", f"plugin_rule:xiaomi_set_props:123456:{rule_key.rsplit(':', 1)[1][:12]}")


def test_denied_write_never_reaches_the_handler(hermes_env, prompts, dispatch, monkeypatch):
    touched = []
    monkeypatch.setattr(tools, "_device_for",
                        lambda device: touched.append(device) or (_ for _ in ()).throw(
                            AssertionError("device must not be contacted")))
    prompts["answers"] = ["deny"]

    args = _args("Bedroom Plug", "on", True)
    block, _ = dispatch(args)
    assert block is not None
    # Mimic Hermes: only an unblocked call would reach the tool handler.
    if block is None:  # pragma: no cover - asserts the blocked branch
        tools._handle_set_props(args)
    assert touched == []
