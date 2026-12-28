"""Capability-scoped permissions and per-device authorization.

A small, explicit capability model for the plugin (no host capabilities are
requested — only Hermes tool registration works within the public plugin API):

* every tool maps to one scope: ``read`` or ``write``;
* ``xiaomi_permissions`` (config) is a comma-separated allowlist of granted
  scopes; unset/empty means the backwards-compatible default ``read,write``;
  setting it to ``read`` gives a read-only setup;
* ``xiaomi_allowed_devices`` (config) optionally restricts every device
  operation to a comma-separated allowlist of exact names or dids.

Enforcement happens in the tool handlers AND in the ``pre_tool_call`` hook
(for writes), so a missing scope / non-allowlisted device is refused before
any device I/O or approval prompt.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List

SCOPES: tuple[str, ...] = ("read", "write")

TOOL_SCOPES: Dict[str, str] = {
    "xiaomi_devices": "read",
    "xiaomi_get_props": "read",
    "xiaomi_set_props": "write",
    "xiaomi_device_info": "read",
}


class PermissionDenied(PermissionError):
    """The configured permission model refuses this operation."""


def parse_permissions(raw: Any) -> set[str]:
    """Parse the configured permission string; empty means all scopes."""
    text = str(raw or "").strip()
    if not text:
        return set(SCOPES)
    granted = {part.strip().lower() for part in text.split(",") if part.strip()}
    unknown = sorted(granted - set(SCOPES))
    if unknown:
        raise PermissionDenied(
            f"unknown permission scope(s) in xiaomi_permissions: {', '.join(unknown)} "
            f"(valid: {', '.join(SCOPES)})")
    return granted


def require_permission(tool_name: str, permissions_raw: Any) -> None:
    """Raise PermissionDenied unless *tool_name*'s scope is granted."""
    scope = TOOL_SCOPES.get(tool_name)
    if scope is None:
        return
    granted = parse_permissions(permissions_raw)
    if scope not in granted:
        raise PermissionDenied(
            f"'{tool_name}' requires the '{scope}' permission scope, which is not "
            "granted in xiaomi_permissions (granted: "
            f"{', '.join(sorted(granted)) or 'none'})")


def parse_allowlist(raw: Any) -> List[str]:
    """Comma-separated allowlist of exact device names or dids ([] = all)."""
    return [part.strip() for part in str(raw or "").split(",") if part.strip()]


def device_allowed(device: Dict[str, str], allowed: Iterable[str]) -> bool:
    entries = list(allowed)
    if not entries:
        return True
    lowered = {entry.lower() for entry in entries}
    return (str(device.get("did", "")) in entries
            or str(device.get("name", "")).lower() in lowered)


def require_allowed_device(device: Dict[str, str], allowlist_raw: Any) -> None:
    allowed = parse_allowlist(allowlist_raw)
    if allowed and not device_allowed(device, allowed):
        raise PermissionDenied(
            f"device '{device.get('name')}' (did {device.get('did')}) is not in "
            "xiaomi_allowed_devices")


def filter_allowed(devices: List[Dict[str, str]], allowlist_raw: Any) -> List[Dict[str, str]]:
    allowed = parse_allowlist(allowlist_raw)
    if not allowed:
        return list(devices)
    return [device for device in devices if device_allowed(device, allowed)]
