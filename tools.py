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

Writes are confirmation-first: a ``pre_tool_call`` hook resolves every
``xiaomi_set_props`` call with the same logic as the handler and returns
``{"action": "approve", "message": ..., "rule_key": ...}`` showing the exact
device, properties and values that will be sent; the ``rule_key`` scopes a
remembered approval to that exact change (did + siid:piid + value). Calls the
handler would refuse are blocked by the hook with the same error envelope (no
human approval wasted on a write that cannot run). Deny, timeout, or gate
failure all fail closed.
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from .xiaomi_home import lan, props
from .xiaomi_home.audit import AuditLog, fingerprint as _fingerprint
from .xiaomi_home.idempotency import (
    IdempotencyConflict,
    IdempotencyError,
    IdempotencyStore,
    fingerprint as _request_fingerprint,
    normalize_key as _normalize_idempotency_key,
)
from .xiaomi_home.permissions import (
    PermissionDenied,
    filter_allowed,
    parse_permissions,
    require_allowed_device,
    require_permission,
)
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


# -- plugin settings (non-secret config_schema keys) ----------------------------


_settings_provider: Optional[Callable[..., Any]] = None


def set_settings_provider(provider: Optional[Callable[..., Any]]) -> None:
    """Inject the settings reader (wired from ``register`` for testability)."""
    global _settings_provider
    _settings_provider = provider


def _plugin_setting(key: str, default: Any = "") -> Any:
    if _settings_provider is None:
        return default
    try:
        got = _settings_provider(key, default)
        return default if got is None else got
    except Exception:
        return default


def _plugin_bool(key: str, default: bool) -> bool:
    raw = _plugin_setting(key, "")
    if raw is None or str(raw).strip() == "":
        return default
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _timeout_seconds() -> float:
    """Configured LAN timeout (clamped 1–30 s, default 4 s)."""
    raw = _plugin_setting("xiaomi_timeout_seconds", "")
    try:
        value = float(str(raw).strip()) if str(raw).strip() else lan.DEFAULT_TIMEOUT_SECONDS
    except ValueError:
        value = lan.DEFAULT_TIMEOUT_SECONDS
    return max(1.0, min(30.0, value))


def _permissions_setting() -> str:
    return str(_plugin_setting("xiaomi_permissions", "") or "")


def _allowed_devices_setting() -> str:
    return str(_plugin_setting("xiaomi_allowed_devices", "") or "")


def _audit_enabled() -> bool:
    return _plugin_bool("xiaomi_audit_log", True)


def _audit() -> AuditLog:
    return AuditLog(_data_dir())


def _idem() -> IdempotencyStore:
    return IdempotencyStore(_data_dir())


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


def load_devices_with_report() -> tuple[List[Dict[str, str]], List[Dict[str, Any]]]:
    """Parse the imported-device list; invalid entries are skipped, not fatal.

    Config-level breakage (not valid JSON, not an array) still raises
    DeviceConfigError — the secret itself is broken and per-entry skipping
    cannot help. Entry-level defects (a missing/empty did/token/ip, a
    non-object entry) are skipped one by one and reported as
    ``{"index": i, "reason": ...}`` so one typo no longer invalidates the
    whole list. Reasons name the index and field only; values are never
    echoed.

    Returns ``(valid_devices, skipped_entries)``.
    """
    raw = _secret("XIAOMI_DEVICES_JSON")
    if not raw:
        return [], []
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
    devices: List[Dict[str, str]] = []
    skipped: List[Dict[str, Any]] = []
    for i, entry in enumerate(data):
        try:
            devices.append(_normalize_entry(entry, i))
        except DeviceConfigError as exc:
            skipped.append({"index": i, "reason": str(exc)})
    return devices, skipped


def load_devices() -> List[Dict[str, str]]:
    """Parse the imported-device list from the secret config (valid entries).

    Invalid entries are skipped rather than fatal; callers that must surface
    why a device is missing (``xiaomi_devices``) use
    :func:`load_devices_with_report` instead. Raises DeviceConfigError on
    JSON-level breakage; returns [] when no devices are configured.
    """
    devices, _ = load_devices_with_report()
    return devices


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
    return lan.make_device(device["token"], device["ip"], timeout=_timeout_seconds())


def _authorized_device(devices: List[Dict[str, str]], reference: Any) -> Dict[str, str]:
    """resolve_device + per-device allowlist enforcement (fine-grained auth)."""
    device = resolve_device(devices, reference)
    require_allowed_device(device, _allowed_devices_setting())
    return device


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
        require_permission("xiaomi_devices", _permissions_setting())
        devices, skipped = load_devices_with_report()
        if not devices:
            if skipped:
                detail = "; ".join(f"entry #{s['index']}: {s['reason']}"
                                   for s in skipped[:5])
                if len(skipped) > 5:
                    detail += f" (+{len(skipped) - 5} more)"
                return tool_error(
                    f"No usable Xiaomi devices — all {len(skipped)} imported "
                    f"entries failed validation: {detail}. Fix xiaomi_devices_json "
                    "(device values are never echoed).")
            return tool_error(NO_DEVICES_ERROR)
        allowlist = _allowed_devices_setting()
        permitted = filter_allowed(devices, allowlist)
        if allowlist and not permitted:
            return tool_error(
                "no imported device is permitted by xiaomi_allowed_devices — "
                "update the allowlist or the imported device list")
        devices = permitted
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
                    probe = lan.health_probe(device["token"], device["ip"],
                                             timeout=_timeout_seconds())
                except lan.MiioDependencyError:
                    return tool_error(_missing_dependency_message())
                entry["health"] = probe
                cache.update_entry(
                    device["did"], last_seen=int(time.time()),
                    last_health="online" if probe.get("online") else "offline",
                    fw_ver=probe.get("fw_ver"))
            entries.append(entry)
        payload: Dict[str, Any] = {"count": len(entries), "devices": entries,
                                   "health_checked": health_check}
        if allowlist:
            payload["allowlist_filtered"] = True
        if skipped:
            payload["skipped"] = skipped
        return tool_ok(payload)
    except (DeviceConfigError, PermissionDenied) as exc:
        return tool_error(str(exc))
    except Exception as exc:  # noqa: BLE001 — handlers never raise
        return tool_error(f"xiaomi_devices failed: {exc}")


def _handle_get_props(args: dict, **kwargs) -> str:
    try:
        require_permission("xiaomi_get_props", _permissions_setting())
        devices = load_devices()
        if not devices:
            return tool_error(NO_DEVICES_ERROR)
        device = _authorized_device(devices, args.get("device_ref") or args.get("device") or "")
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
    except (DeviceConfigError, PermissionDenied) as exc:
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


def _canonical_value(value: Any) -> str:
    """Deterministic JSON serialization of one write value.

    Strict: no ``default=`` coercion and NaN/Infinity are rejected, so a value
    that cannot be canonically hashed is refused before it can reach a device
    (the approval prompt, the write and the rule_key all use this one form).
    """
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def _resolve_write_request(args: Any) -> Tuple[Dict[str, str], List[Dict[str, Any]]]:
    """Resolve a ``xiaomi_set_props`` call: (device, resolved properties).

    Shared by the handler and the approval hook so BOTH see the exact same
    device (exact name or did), properties (siid:piid -> value) and values.
    Refuses anything the handler would refuse: malformed config/args,
    unknown or ambiguous device, unknown property, conflicting name vs
    siid/piid, missing value, read-only/notify-only property.
    """
    require_permission(SET_PROPS_TOOL, _permissions_setting())
    if not isinstance(args, dict):
        raise DeviceConfigError(
            "xiaomi_set_props arguments must be an object with 'device_ref' and 'props'")
    devices = load_devices()
    if not devices:
        raise DeviceConfigError(NO_DEVICES_ERROR)
    device = _authorized_device(devices, args.get("device_ref") or args.get("device") or "")
    prop_specs = _parse_props_arg(args.get("props"))
    try:
        resolved = props.resolve_props(device["model"] or None, prop_specs)
    except ValueError as exc:  # unknown/conflicting property: same refusal as the handler
        raise DeviceConfigError(str(exc)) from exc
    seen: Dict[str, Dict[str, Any]] = {}
    for item in resolved:
        item["did"] = device["did"]
        key = f"{item['siid']}:{item['piid']}"
        if key in seen:
            raise DeviceConfigError(
                f"duplicate property siid {item['siid']}/piid {item['piid']} in one "
                "xiaomi_set_props call — list each property once with a single value "
                "(conflicting duplicates are refused, not resolved silently)")
        seen[key] = item
    for item in resolved:
        try:
            _canonical_value(item.get("value"))
        except (TypeError, ValueError) as exc:
            raise DeviceConfigError(
                f"value for siid {item['siid']}/piid {item['piid']} cannot be "
                f"serialized deterministically ({exc}) — pass a JSON value "
                "(string, number, boolean, list or object, no NaN/Infinity)") from exc
    _validate_writes(resolved, device["model"] or None)
    return device, resolved


def _handle_set_props(args: dict, **kwargs) -> str:
    try:
        device, resolved = _resolve_write_request(args)
        idem_key = ""
        request_fp = ""
        if isinstance(args, dict) and args.get("idempotency_key") is not None:
            idem_key = _normalize_idempotency_key(args.get("idempotency_key"))
        if idem_key:
            request_fp = _request_fingerprint(
                [[item["siid"], item["piid"], _canonical_value(item.get("value"))]
                 for item in resolved])
            cached = _idem().lookup(idem_key, request_fp)
            if cached is not None:
                return tool_ok({**cached, "idempotent_replay": True})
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
            uncertain = any(entry.get("ok") is False
                            and "did not answer" in str(entry.get("error", ""))
                            for entry in report)
            payload: Dict[str, Any] = {
                "device": device["name"], "did": device["did"],
                "written": report,
                "note": "old->new per property; code 0 = device accepted",
            }
            if uncertain:
                payload["outcome_unknown"] = True
                payload["note"] += (" — a write timed out after one attempt and was NOT "
                                    "retried (the device may or may not have applied it); "
                                    "read the property back with xiaomi_get_props before "
                                    "retrying")
            if idem_key:
                _idem().remember(idem_key, request_fp, payload)
            return tool_ok(payload)
        except lan.MiioDependencyError:
            return tool_error(_missing_dependency_message())
    except (DeviceConfigError, PermissionDenied, IdempotencyError) as exc:
        return tool_error(str(exc))
    except Exception as exc:  # noqa: BLE001
        return tool_error(f"xiaomi_set_props failed: {exc}")


def _handle_device_info(args: dict, **kwargs) -> str:
    try:
        require_permission("xiaomi_device_info", _permissions_setting())
        devices = load_devices()
        if not devices:
            return tool_error(NO_DEVICES_ERROR)
        device = _authorized_device(devices, args.get("device_ref") or args.get("device") or "")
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
    except (DeviceConfigError, PermissionDenied) as exc:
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
            "device_ref": DEVICE_REF_PROPERTY,
            "props": PROPS_PROPERTY,
        },
        "required": ["device_ref", "props"],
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
            "device_ref": DEVICE_REF_PROPERTY,
            "props": {
                "type": "array",
                "items": {"type": "object"},
                "description": "Writes as [{\"name\":...,\"value\":...}] (known "
                               "models) or [{\"siid\":...,\"piid\":...,\"value\":...}]. "
                               "Each write is sent as its own single-property RPC.",
            },
            "idempotency_key": {
                "type": "string",
                "description": "Optional caller-supplied key (max 128 chars). "
                               "Retrying the same call with the same key and the "
                               "same device/properties/values returns the original "
                               "result without writing again (10-minute window); "
                               "reusing a key for a different write is refused.",
            },
        },
        "required": ["device_ref", "props"],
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
        "properties": {"device_ref": DEVICE_REF_PROPERTY},
        "required": ["device_ref"],
    },
}


TOOLS: Tuple[Tuple[Dict[str, Any], Any], ...] = (
    (XIAOMI_DEVICES_SCHEMA, _handle_devices),
    (XIAOMI_GET_PROPS_SCHEMA, _handle_get_props),
    (XIAOMI_SET_PROPS_SCHEMA, _handle_set_props),
    (XIAOMI_DEVICE_INFO_SCHEMA, _handle_device_info),
)


# -- confirmation hook (pre_tool_call) ------------------------------------------------


def _describe_write(device: Dict[str, str], resolved: List[Dict[str, Any]]) -> str:
    """Human-readable summary of the RESOLVED write: the exact device (name +
    did + model), property ids (and friendly name when known) and new values
    that the handler will send. Never echoes the device token.

    The prompt is built from :func:`_resolve_write_request`, the same
    resolution the handler uses — the caller's raw arguments are never shown
    in place of what will actually be written (e.g. a friendly name is always
    paired with the siid:piid it resolved to).
    """
    mapping = props.model_map(device.get("model") or None) or {}
    lines: List[str] = []
    for item in resolved:
        key = f"{item['siid']}:{item['piid']}"
        spec = mapping.get(key) or {}
        label = item.get("name") or spec.get("name")
        if label:
            target = f"{label} (siid {item['siid']}/piid {item['piid']})"
        else:
            target = f"siid {item['siid']}/piid {item['piid']}"
        lines.append(f"  {target} -> {json.dumps(item.get('value'), ensure_ascii=False)}")
    body = "\n".join(lines)
    model = device.get("model") or "(model unknown)"
    return (
        f"Xiaomi Home wants to WRITE to device '{device['name']}' "
        f"(did {device['did']}, model {model}) over the LAN:\n"
        f"{body}\n"
        "These are the exact device, properties and values that will be sent; "
        "approve only if you recognize this device and the new value(s)."
    )


def _change_rule_key(device: Dict[str, str], resolved: List[Dict[str, Any]]) -> str:
    """Approval rule key scoped to THIS exact change (did + siid:piid + value).

    Hermes keys a remembered "Session"/"Always" answer by the hook's
    ``rule_key`` (hermes_cli/plugins.py falls back to the bare tool name when
    a hook omits it, which would let one approval cover every device and
    every setting). The key is derived from the RESOLVED write — after device
    and property resolution, never from raw arguments — and the property list
    is canonicalized (each value serialized deterministically, entries sorted)
    so the same set of changes always yields the same key regardless of the
    order the model listed them in, while any different device, property or
    value yields a different key. The digest is the FULL SHA-256 (64 hex
    characters) — no truncation on an authorization boundary.
    """
    entries = sorted(
        [int(item["siid"]), int(item["piid"]), _canonical_value(item.get("value"))]
        for item in resolved
    )
    digest = hashlib.sha256(
        json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return f"{SET_PROPS_TOOL}:{device['did']}:{digest}"


def _audit_record(event: Dict[str, Any]) -> None:
    """Best-effort audit append; never raises and respects the config switch."""
    try:
        if _audit_enabled():
            _audit().record(event)
    except Exception:
        pass


def _on_pre_tool_call(tool_name: str = "", args: Any = None, **_: Any) -> Optional[Dict[str, str]]:
    """Confirmation gate for every ``xiaomi_set_props`` call (catalog safety).

    Resolves the call with :func:`_resolve_write_request` — the SAME
    resolution the handler uses — so the user sees the exact device (name and
    did), properties (friendly name and siid:piid) and values that will be
    written, and the returned ``rule_key`` scopes a remembered approval to
    that exact change.

    - Resolvable write → ``{"action": "approve", "message": ..., "rule_key": ...}``
      (Hermes escalates to the human-approval gate; deny/timeout/gate failure
      all fail closed).
    - Unresolvable call (bad args, unknown/conflicting device or property,
      missing value, read-only property) or a call refused by the configured
      permission model (``xiaomi_permissions`` / ``xiaomi_allowed_devices``)
      → ``{"action": "block", "message": ...}`` with the same error envelope
      the handler would return, so the human is never asked to approve a
      write that cannot run.
    - A replay of an ``idempotency_key`` call whose result is already cached
      → ``None`` (the handler will replay without touching the device).
    - Other tools pass through (``None``).
    """
    if tool_name != SET_PROPS_TOOL:
        return None
    try:
        device, resolved = _resolve_write_request(args)
        if isinstance(args, dict) and args.get("idempotency_key") is not None:
            key = _normalize_idempotency_key(args.get("idempotency_key"))
            if key:
                fp = _request_fingerprint(
                    [[item["siid"], item["piid"], _canonical_value(item.get("value"))]
                     for item in resolved])
                if _idem().lookup(key, fp) is not None:
                    _audit_record({"event": "approval", "tool": SET_PROPS_TOOL,
                                   "action": "replay", "target": device["did"],
                                   "outcome": "skipped_cached"})
                    return None
    except Exception as exc:  # fail closed: never raise out of a hook
        _audit_record({"event": "approval", "tool": SET_PROPS_TOOL,
                       "action": "block", "outcome": "blocked",
                       "reason": str(exc)[:200]})
        return {"action": "block", "message": tool_error(str(exc))}
    rule_key = _change_rule_key(device, resolved)
    _audit_record({"event": "approval", "tool": SET_PROPS_TOOL, "action": "request",
                   "target": device["did"], "outcome": "pending",
                   "rule_key": rule_key})
    return {
        "action": "approve",
        "message": _describe_write(device, resolved),
        "rule_key": rule_key,
    }


_ACTION_BY_TOOL = {
    "xiaomi_devices": "read",
    "xiaomi_get_props": "read",
    "xiaomi_set_props": "write",
    "xiaomi_device_info": "read",
}


def _audit_event(tool_name: str, args: Any, payload: Dict[str, Any],
                 duration_ms: float) -> Dict[str, Any]:
    event: Dict[str, Any] = {"event": "tool_call", "tool": tool_name,
                             "action": _ACTION_BY_TOOL.get(tool_name, "unknown")}
    if isinstance(args, dict):
        _ref = args.get("device_ref")
        if _ref is None:
            _ref = args.get("device")  # legacy parameter name (pre-rename callers)
        if _ref is not None:
            event["device_ref"] = str(_ref)[:80]
        if tool_name == SET_PROPS_TOOL:
            event["request_sha256"] = _fingerprint(args.get("props"))
            if args.get("idempotency_key") is not None:
                event["idempotency_key_sha256"] = _fingerprint(args.get("idempotency_key"))
    if isinstance(payload, dict):
        if payload.get("did"):
            event["target"] = str(payload.get("did"))
        if "error" in payload:
            event["outcome"] = "error"
            event["error"] = str(payload.get("error"))[:200]
        else:
            event["outcome"] = "ok"
        writes = payload.get("written")
        if tool_name == SET_PROPS_TOOL and isinstance(writes, list):
            event["writes"] = [
                {"siid": item.get("siid"), "piid": item.get("piid"),
                 "ok": item.get("ok"), "code": item.get("code"),
                 "new_sha256": _fingerprint(item.get("new"))}
                for item in writes if isinstance(item, dict)]
        if payload.get("outcome_unknown"):
            event["outcome_unknown"] = True
        if payload.get("idempotent_replay"):
            event["idempotent_replay"] = True
    event["duration_ms"] = round(float(duration_ms), 1)
    return event


def _with_audit(tool_name: str, handler):
    """Wrap a tool handler with an execution-audit record (best-effort)."""
    def wrapped(args=None, **kwargs):
        start = time.monotonic()
        try:
            result = handler(args or {}, **kwargs)
        except Exception as exc:
            _audit_record({"event": "tool_call", "tool": tool_name,
                           "action": _ACTION_BY_TOOL.get(tool_name, "unknown"),
                           "outcome": "exception",
                           "error": f"{exc.__class__.__name__}: {exc}"[:200],
                           "duration_ms": round((time.monotonic() - start) * 1000.0, 1)})
            raise
        if _audit_enabled():
            try:
                payload = json.loads(result) if isinstance(result, str) else {}
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            _audit().record(_audit_event(tool_name, args, payload,
                                         (time.monotonic() - start) * 1000.0))
        return result

    wrapped.__name__ = getattr(handler, "__name__", "handler")
    return wrapped


def register_tools(ctx) -> None:
    """Register the four Xiaomi Home tools in the ``xiaomi`` toolset plus the
    ``pre_tool_call`` confirmation hook for ``xiaomi_set_props``."""
    try:
        set_settings_provider(lambda key, default="": ctx.get_config(key, default=default))
    except Exception:
        pass
    for schema, handler in TOOLS:
        ctx.register_tool(
            name=schema["name"], toolset=TOOLSET, schema=schema,
            handler=_with_audit(schema["name"], handler), emoji="🏠")
    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
