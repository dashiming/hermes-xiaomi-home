"""The four Xiaomi Home LAN tools, registered through the public plugin API.

``xiaomi_devices``, ``xiaomi_get_props``, ``xiaomi_set_props``,
``xiaomi_device_info`` — all in the ``xiaomi`` toolset.

Credentials are read ONLY through ``agent.secret_scope.get_secret`` (catalog
admission rule 11): the imported-device list (name/did/token/ip/model) is one
config secret ``xiaomi_devices_json`` (env ``XIAOMI_DEVICES_JSON``). Device
tokens live nowhere else — the plugin data-dir cache holds non-secret
metadata only (``xiaomi_home.storage``), and no raw device reply is ever
logged or stored (the miIO.info reply echoes the token; ``lan.device_info``
extracts a whitelist and discards the rest).

Every handler returns a JSON string and never raises. python-miio is imported
lazily inside handlers, so loading the plugin never requires the dependency.
No cloud calls, no background threads, no discovery promises: the runtime is
LAN-only against user-imported (token, ip) pairs.

Writes are confirmation-first: a ``pre_tool_call`` hook intercepts every
``xiaomi_set_props`` call and returns ``{"action": "approve", ...}`` showing
the device, the properties and the new values, so Hermes escalates the call
to the human-approval gate before anything touches a device (deny, timeout,
or gate failure all fail closed).
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional, Tuple

from .xiaomi_home import lan, props
from .xiaomi_home.storage import DeviceCache

TOOLSET = "xiaomi"

SET_PROPS_TOOL = "xiaomi_set_props"

NO_DEVICES_ERROR = (
    "No Xiaomi devices imported — set the xiaomi_devices_json secret "
    "(env XIAOMI_DEVICES_JSON) to a JSON array like "
    '[{"name":"bedroom plug","did":"...","token":"...","ip":"192.168.1.23","model":"chuangmi.plug.212a01"}]. '
    "Obtain device tokens via your own tools; this plugin never extracts tokens.")


def _secret(name: str) -> str:
    try:
        from agent.secret_scope import get_secret
        return (get_secret(name, "") or "").strip()
    except Exception:
        return ""


def _data_dir() -> Any:
    """Plugin data dir via the public API; a temp dir keeps probes offline."""
    try:
        from plugins.plugin_storage import plugin_data_dir
        return plugin_data_dir("xiaomi-home")
    except Exception:
        import tempfile
        return tempfile.mkdtemp(prefix="xiaomi-home-probe-")


def _cache() -> DeviceCache:
    return DeviceCache(_data_dir())


def tool_error(message: str) -> str:
    """Tool error envelope (same JSON shape as core's ``tools.registry.tool_error``)."""
    return json.dumps({"error": str(message)}, ensure_ascii=False)


def tool_ok(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


# -- imported-device registry (from the ONE secret config field) ----------------


class DeviceConfigError(ValueError):
    """Malformed xiaomi_devices_json — the message NEVER contains token values."""


def _normalize_entry(raw: Any, index: int) -> Dict[str, str]:
    """Validate + normalize one entry; errors name the index/field, never values."""
    if not isinstance(raw, dict):
        raise DeviceConfigError(
            f"xiaomi_devices_json entry #{index} must be an object with "
            "name/did/token/ip/model fields")
    out: Dict[str, str] = {}
    for field in ("did", "token", "ip"):
        value = raw.get(field)
        if isinstance(value, int) and not isinstance(value, bool):
            value = str(value)  # some models carry numeric dids
        if not isinstance(value, str) or not value.strip():
            raise DeviceConfigError(
                f"xiaomi_devices_json entry #{index}: '{field}' is missing or empty "
                "(fix the JSON; values are never echoed)")
        out[field] = value.strip()
    name = raw.get("name")
    model = raw.get("model")
    out["name"] = str(name).strip() if isinstance(name, str) and name.strip() else out["did"]
    out["model"] = str(model).strip() if isinstance(model, str) else ""
    return out


def load_devices() -> List[Dict[str, str]]:
    """Parse the imported-device list from the secret config.

    Raises DeviceConfigError with a clear, token-free message on malformed
    input; returns [] when no devices are configured.
    """
    raw = _secret("XIAOMI_DEVICES_JSON")
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise DeviceConfigError(
            f"xiaomi_devices_json is not valid JSON ({exc.__class__.__name__}) — "
            "it must be a JSON array of device objects") from exc
    if isinstance(data, dict):
        data = data.get("devices", data)
    if not isinstance(data, list):
        raise DeviceConfigError(
            "xiaomi_devices_json must be a JSON array of device objects "
            '[{"name":...,"did":...,"token":...,"ip":...,"model":...}]')
    if not data:
        return []
    return [_normalize_entry(entry, i) for i, entry in enumerate(data)]


def resolve_device(devices: List[Dict[str, str]], reference: str) -> Dict[str, str]:
    """Find an imported device by its EXACT name (case-insensitive) or did.

    Substring matches are deliberately rejected: a partial name could address
    the wrong device, and writes must never target a device the caller did not
    name exactly.
    """
    ref = str(reference or "").strip()
    if not ref:
        raise DeviceConfigError("no device reference given — pass the exact device name or did "
                               "(see xiaomi_devices)")
    lowered = ref.lower()
    for device in devices:
        if device["did"] == ref or device["name"].lower() == lowered:
            return device
    known = ", ".join(d["name"] for d in devices) or "(none imported)"
    raise DeviceConfigError(f"no imported device matches '{ref}' (exact name or did "
                           f"required) — known devices: {known}")


def _device_for(device: Dict[str, str]):
    """Build the python-miio client for an imported device (lazy import)."""
    return lan.make_device(device["token"], device["ip"])


def _parse_props_arg(raw: Any) -> List[Dict[str, Any]]:
    """Accept a JSON string or list for the props parameter."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise DeviceConfigError(
                f"props must be a JSON array (e.g. [{{\"name\":\"on\"}}] or "
                f"[{{\"siid\":2,\"piid\":1}}]) — parse error: {exc}") from exc
    if not isinstance(raw, list) or not raw:
        raise DeviceConfigError(
            "props must be a non-empty array of {\"name\":...} (known models) or "
            "{\"siid\":...,\"piid\":...} entries")
    return raw


# -- handlers -------------------------------------------------------------------


def _handle_devices(args: dict, **kwargs) -> str:
    try:
        devices = load_devices()
        if not devices:
            return tool_error(NO_DEVICES_ERROR)
        health_check = bool(args.get("health_check", False))
        cache = _cache()
        entries: List[Dict[str, Any]] = []
        for device in devices:
            entry: Dict[str, Any] = {
                "name": device["name"], "did": device["did"],
                "ip": device["ip"], "model": device["model"] or None,
                "capabilities": props.describe_device(device["model"] or None),
            }
            cached = cache.get(device["did"]) or {}
            if not health_check:
                for key in ("last_seen", "last_health", "fw_ver"):
                    if key in cached:
                        entry[key] = cached[key]
            else:
                try:
                    probe = lan.health_probe(device["token"], device["ip"])
                except lan.MiioDependencyError:
                    return tool_error(_missing_dependency_message())
                entry["health"] = probe
                cache.update_entry(
                    device["did"], last_seen=int(time.time()),
                    last_health="online" if probe.get("online") else "offline",
                    fw_ver=probe.get("fw_ver"))
            entries.append(entry)
        return tool_ok({"count": len(entries), "devices": entries,
                        "health_checked": health_check})
    except DeviceConfigError as exc:
        return tool_error(str(exc))
    except Exception as exc:  # noqa: BLE001 — handlers never raise
        return tool_error(f"xiaomi_devices failed: {exc}")


def _handle_get_props(args: dict, **kwargs) -> str:
    try:
        devices = load_devices()
        if not devices:
            return tool_error(NO_DEVICES_ERROR)
        device = resolve_device(devices, args.get("device", ""))
        prop_specs = _parse_props_arg(args.get("props"))
        try:
            resolved = props.resolve_props(device["model"] or None, prop_specs)
            for item in resolved:
                item["did"] = device["did"]
        except ValueError as exc:
            return tool_error(str(exc))
        try:
            dev = _device_for(device)
            results = lan.read_properties(dev, resolved)
        except lan.MiioDependencyError:
            return tool_error(_missing_dependency_message())
        results = props.annotate_results(device["model"] or None, results)
        return tool_ok({"device": device["name"], "did": device["did"],
                        "results": results})
    except DeviceConfigError as exc:
        return tool_error(str(exc))
    except lan.XiaomiLanError as exc:
        return tool_error(str(exc))
    except Exception as exc:  # noqa: BLE001
        return tool_error(f"xiaomi_get_props failed: {exc}")


def _validate_writes(resolved: List[Dict[str, Any]],
                     device_model: Optional[str]) -> None:
    """Refuse write batches the device must never receive: every entry needs a
    ``value``, and no entry may address a read-only / notify-only property.

    Raises DeviceConfigError listing the offending entries; message never
    contains device secrets.
    """
    mapping = props.model_map(device_model) or {}
    problems: List[str] = []
    for item in resolved:
        label = item.get("name") or f"siid {item['siid']}/piid {item['piid']}"
        if "value" not in item or item["value"] is None:
            problems.append(f"'{label}' has no value — every write needs "
                            f"{{\"name\"|\"siid\"+\"piid\", \"value\": ...}}")
            continue
        spec = mapping.get(f"{item['siid']}:{item['piid']}")
        if spec is not None and spec.get("rw") != "rw":
            access = spec.get("rw")
            problems.append(
                f"'{label}' is read-only" if access == "r" else f"'{label}' is notify-only")
    if problems:
        raise DeviceConfigError(
            "refusing to write: " + "; ".join(problems) + " — readable/notify-only "
            "properties and value-less entries are never sent to the device")


def _handle_set_props(args: dict, **kwargs) -> str:
    try:
        devices = load_devices()
        if not devices:
            return tool_error(NO_DEVICES_ERROR)
        device = resolve_device(devices, args.get("device", ""))
        prop_specs = _parse_props_arg(args.get("props"))
        try:
            resolved = props.resolve_props(device["model"] or None, prop_specs)
            for item in resolved:
                item["did"] = device["did"]
        except ValueError as exc:
            return tool_error(str(exc))
        try:
            _validate_writes(resolved, device["model"] or None)
        except DeviceConfigError as exc:
            return tool_error(str(exc))
        try:
            dev = _device_for(device)
            report: List[Dict[str, Any]] = []
            for item in resolved:
                entry: Dict[str, Any] = {"siid": item["siid"], "piid": item["piid"]}
                if "name" in item:
                    entry["name"] = item["name"]
                # Read the old value first (best effort) so the report shows old->new.
                old: Optional[Any] = None
                try:
                    before = lan.read_properties(dev, [{"did": device["did"],
                                                        "siid": item["siid"],
                                                        "piid": item["piid"]}])
                    if before and isinstance(before[0], dict):
                        old = before[0].get("value")
                except lan.XiaomiLanError:
                    old = None  # a failed read must not block the write
                entry["old"] = old
                try:
                    written = lan.write_properties(dev, [{"did": device["did"],
                                                          "siid": item["siid"],
                                                          "piid": item["piid"],
                                                          "value": item.get("value")}])
                    code = written[0].get("code") if written and isinstance(written[0], dict) else None
                    entry["code"] = code
                    entry["ok"] = code == 0
                except lan.XiaomiLanError as exc:
                    entry["ok"] = False
                    entry["error"] = str(exc)
                entry["new"] = item.get("value")
                report.append(entry)
            return tool_ok({"device": device["name"], "did": device["did"],
                            "written": report,
                            "note": "old->new per property; code 0 = device accepted"})
        except lan.MiioDependencyError:
            return tool_error(_missing_dependency_message())
    except DeviceConfigError as exc:
        return tool_error(str(exc))
    except Exception as exc:  # noqa: BLE001
        return tool_error(f"xiaomi_set_props failed: {exc}")


def _handle_device_info(args: dict, **kwargs) -> str:
    try:
        devices = load_devices()
        if not devices:
            return tool_error(NO_DEVICES_ERROR)
        device = resolve_device(devices, args.get("device", ""))
        try:
            dev = _device_for(device)
            info = lan.device_info(dev)
        except lan.MiioDependencyError:
            return tool_error(_missing_dependency_message())
        except lan.XiaomiLanError as exc:
            return tool_error(str(exc))
        _cache().update_entry(device["did"], last_seen=int(time.time()),
                              last_health="online", fw_ver=info.get("fw_ver"))
        return tool_ok({"device": device["name"], "did": device["did"],
                        "info": info})
    except DeviceConfigError as exc:
        return tool_error(str(exc))
    except Exception as exc:  # noqa: BLE001
        return tool_error(f"xiaomi_device_info failed: {exc}")


def _missing_dependency_message() -> str:
    return ("python-miio is not installed in the Hermes plugin environment. "
            "Install it (pip install 'python-miio>=0.5.12') or repair the plugin "
            "environment, then retry.")


# -- schemas -----------------------------------------------------------------------

DEVICE_REF_PROPERTY = {
    "type": "string",
    "description": "Imported device: its EXACT name (case-insensitive) or its did — "
                   "partial names are rejected. See xiaomi_devices.",
}

PROPS_PROPERTY = {
    "type": "array",
    "items": {"type": "object"},
    "description": "Properties to address. For known models use friendly names: "
                   "[{\"name\":\"on\"}]. For any model use explicit MIoT ids: "
                   "[{\"siid\":2,\"piid\":1}]. For writes add \"value\": "
                   "[{\"name\":\"on\",\"value\":true}] or "
                   "[{\"siid\":2,\"piid\":1,\"value\":true}].",
}

XIAOMI_DEVICES_SCHEMA: Dict[str, Any] = {
    "name": "xiaomi_devices",
    "description": (
        "List the Xiaomi devices imported via the xiaomi_devices_json secret "
        "(列出已导入的小米设备). Each entry has name, did, ip, model and a "
        "capability description. With health_check=true, probes each device "
        "over LAN (miIO.info) and reports online/latency/firmware — whitelisted "
        "fields only, tokens and uids are never shown."),
    "parameters": {
        "type": "object",
        "properties": {
            "health_check": {
                "type": "boolean",
                "description": "Probe every device over LAN (default false).",
            },
        },
        "required": [],
    },
}

XIAOMI_GET_PROPS_SCHEMA: Dict[str, Any] = {
    "name": "xiaomi_get_props",
    "description": (
        "Read MIoT properties from a Xiaomi device over the LAN (读取设备属性). "
        "Read-only. Returns per-property values with device result codes "
        "(code 0 = success). Friendly names work for known models (e.g. "
        "chuangmi.plug.212a01: on, voltage, electric_power, temperature); any "
        "model accepts explicit siid/piid."),
    "parameters": {
        "type": "object",
        "properties": {
            "device": DEVICE_REF_PROPERTY,
            "props": PROPS_PROPERTY,
        },
        "required": ["device", "props"],
    },
}

XIAOMI_SET_PROPS_SCHEMA: Dict[str, Any] = {
    "name": "xiaomi_set_props",
    "description": (
        "Write MIoT properties to a Xiaomi device over the LAN (写入设备属性). "
        "SAFETY: every write is escalated to the user's approval gate before "
        "execution (a pre_tool_call hook shows the device, properties and new "
        "values; deny or timeout refuses the write); prefer single-property "
        "writes; this tool reports old->new values and per-write device codes. "
        "Read-only properties and entries without a value are refused. Friendly "
        "names for known models, explicit siid/piid for anything else."),
    "parameters": {
        "type": "object",
        "properties": {
            "device": DEVICE_REF_PROPERTY,
            "props": {
                "type": "array",
                "items": {"type": "object"},
                "description": "Writes as [{\"name\":...,\"value\":...}] (known "
                               "models) or [{\"siid\":...,\"piid\":...,\"value\":...}]. "
                               "Each write is sent as its own single-property RPC.",
            },
        },
        "required": ["device", "props"],
    },
}

XIAOMI_DEVICE_INFO_SCHEMA: Dict[str, Any] = {
    "name": "xiaomi_device_info",
    "description": (
        "Whitelisted miIO.info snapshot (model, firmware, hardware version, "
        "miio version, measured latency) for one imported device — for "
        "troubleshooting LAN reachability. The raw reply echoes the device "
        "token and is discarded; only whitelisted fields are returned."),
    "parameters": {
        "type": "object",
        "properties": {"device": DEVICE_REF_PROPERTY},
        "required": ["device"],
    },
}


TOOLS: Tuple[Tuple[Dict[str, Any], Any], ...] = (
    (XIAOMI_DEVICES_SCHEMA, _handle_devices),
    (XIAOMI_GET_PROPS_SCHEMA, _handle_get_props),
    (XIAOMI_SET_PROPS_SCHEMA, _handle_set_props),
    (XIAOMI_DEVICE_INFO_SCHEMA, _handle_device_info),
)


# -- confirmation hook (pre_tool_call) ------------------------------------------------


def _describe_write(args: Any) -> str:
    """Human-readable summary of one ``xiaomi_set_props`` call: device, the
    settings being changed and their new values. Never raises and never echoes
    the device token (args carry no token; props are name/siid/piid + value)."""
    if not isinstance(args, dict):
        return "xiaomi_set_props was called without arguments."
    device = args.get("device") or "(no device given)"
    raw_props = args.get("props")
    if isinstance(raw_props, str):
        try:
            raw_props = json.loads(raw_props)
        except ValueError:
            raw_props = None
    lines: List[str] = []
    if isinstance(raw_props, list):
        for entry in raw_props:
            if isinstance(entry, dict):
                target = entry.get("name") or f"siid {entry.get('siid')}/piid {entry.get('piid')}"
                lines.append(f"  {target} -> {json.dumps(entry.get('value'), ensure_ascii=False)}")
    else:
        lines.append(f"  props: {json.dumps(raw_props, ensure_ascii=False)}")
    body = "\n".join(lines) if lines else "  (props unreadable — the tool will refuse)"
    return (f"Xiaomi Home wants to WRITE to device '{device}' over the LAN:\n"
            f"{body}\nApprove only if you recognize this device and value.")


def _on_pre_tool_call(tool_name: str = "", args: Any = None, **_: Any) -> Optional[Dict[str, str]]:
    """Confirmation gate for every ``xiaomi_set_props`` call (catalog safety).

    Returns ``{"action": "approve", "message": ...}`` for the write tool so
    Hermes escalates the call to the human-approval gate: the user sees which
    device, which properties, and the new values before anything touches a
    device. Deny, timeout, or a failing gate all fail closed (the call is
    blocked). Other tools pass through (``None``).
    """
    if tool_name != SET_PROPS_TOOL:
        return None
    # No rule_key: the approval gate then keys the "[a]lways" allowlist by
    # tool + reason hash, so distinct device/value combinations persist
    # independently instead of one blanket "always allow every write".
    return {"action": "approve", "message": _describe_write(args)}


def register_tools(ctx) -> None:
    """Register the four Xiaomi Home tools in the ``xiaomi`` toolset plus the
    ``pre_tool_call`` confirmation hook for ``xiaomi_set_props``."""
    for schema, handler in TOOLS:
        ctx.register_tool(
            name=schema["name"], toolset=TOOLSET, schema=schema, handler=handler,
            emoji="🏠")
    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
