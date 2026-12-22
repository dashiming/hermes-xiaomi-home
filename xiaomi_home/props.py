"""Per-model MIoT property maps and capability helpers.

Device capabilities are NOT uniform across Xiaomi models — this module never
assumes a common interface. Known models carry a field-verified map keyed
``"siid:piid" -> name``; unknown models fall back to generic siid/piid
passthrough (the tools still work, callers just supply numeric ids).

The chuangmi.plug.212a01 map below was field-verified on 2026-12-22
(reads of 2:1 / 5:3 / 2:6 returned code=0; a single 2:1 write cycle verified).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

# Field-verified on chuangmi.plug.212a01 fw 2.1.8_0044 (2026-12-22 audit).
CHUANGMI_PLUG_212A01: Dict[str, Dict[str, Any]] = {
    "2:1": {"name": "on", "type": "bool", "rw": "rw"},
    "2:6": {"name": "temperature", "type": "int", "rw": "r"},
    "3:1": {"name": "indicator_light_on", "type": "bool", "rw": "rw"},
    "4:1": {"name": "on_duration", "type": "int", "rw": "rw"},
    "4:2": {"name": "off_duration", "type": "int", "rw": "rw"},
    "4:3": {"name": "countdown", "type": "int", "rw": "rw"},
    "4:4": {"name": "task_switch", "type": "str", "rw": "rw"},
    "4:6": {"name": "switch_toggle", "type": "str", "rw": "rw"},
    "5:1": {"name": "power_consumption", "type": "float", "rw": "r"},
    "5:2": {"name": "electric_current", "type": "float", "rw": "r"},
    "5:3": {"name": "voltage", "type": "float", "rw": "r"},
    "5:6": {"name": "electric_power", "type": "float", "rw": "r"},
    "5:7": {"name": "surge_power", "type": "float", "rw": "r"},
    "6:1": {"name": "switch_event", "type": "str", "rw": "n"},
    "7:1": {"name": "power_enable", "type": "bool", "rw": "rw"},
    "7:2": {"name": "over_power", "type": "bool", "rw": "rw"},
    "8:1": {"name": "over_power_limit", "type": "int", "rw": "n"},
}

# Model -> property map. Extend from field evidence only; never guess.
MODEL_PROPS: Dict[str, Dict[str, Dict[str, Any]]] = {
    "chuangmi.plug.212a01": CHUANGMI_PLUG_212A01,
}


def model_map(model: Optional[str]) -> Optional[Dict[str, Dict[str, Any]]]:
    """The known property map for ``model`` (case-insensitive), else None."""
    if not model:
        return None
    return MODEL_PROPS.get(str(model).strip().lower())


def describe_device(model: Optional[str]) -> Dict[str, Any]:
    """Capability description for a model.

    Known model -> {"model": ..., "props": {"siid:piid": {...}}, "generic": False}.
    Unknown model -> {"model": ..., "generic": True} — callers use explicit
    siid/piid passthrough.
    """
    mapping = model_map(model)
    if mapping is None:
        return {"model": model or None, "generic": True, "props": {}}
    return {"model": model, "generic": False, "props": dict(mapping)}


def resolve_props(device_model: Optional[str],
                 prop_specs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Normalize friendly names OR explicit {"siid","piid"} into siid/piid dicts.

    Each entry of ``prop_specs`` is either:
      * {"siid": int, "piid": int}                (passthrough, any model), or
      * {"name": str, ...}                        (friendly name of a KNOWN model)
    Raises ValueError with an actionable message when a name is unknown for the
    model or the entry is malformed.
    """
    mapping = model_map(device_model)
    name_to_ids = {spec["name"]: key for key, spec in (mapping or {}).items()}
    resolved: List[Dict[str, Any]] = []
    for entry in prop_specs:
        if not isinstance(entry, dict):
            raise ValueError(f"property entry must be an object, got {type(entry).__name__}")
        if "siid" in entry and "piid" in entry:
            try:
                siid = int(entry["siid"])
                piid = int(entry["piid"])
            except (TypeError, ValueError) as exc:
                raise ValueError("siid/piid must be integers") from exc
            item: Dict[str, Any] = {"siid": siid, "piid": piid}
            if "value" in entry:
                item["value"] = entry["value"]
            if "name" in entry:
                item["name"] = str(entry["name"])
            resolved.append(item)
        elif "name" in entry:
            name = str(entry["name"]).strip()
            key = name_to_ids.get(name)
            if key is None:
                known = ", ".join(sorted(name_to_ids)) or "(none — model unknown)"
                raise ValueError(
                    f"unknown property name '{name}' for model "
                    f"{device_model or '(unknown model)'} — known names: "
                    f"{known}; or pass explicit siid/piid")
            siid_str, piid_str = key.split(":")
            item = {"siid": int(siid_str), "piid": int(piid_str),
                    "name": mapping[key]["name"] if mapping else name}
            if "value" in entry:
                item["value"] = entry["value"]
            resolved.append(item)
        else:
            raise ValueError(
                "each property needs either {'name': ...} (known models) or "
                "{'siid': ..., 'piid': ...} (any model)")
    return resolved


def annotate_results(model: Optional[str],
                     results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Add the friendly ``name`` to results for known models (cosmetic)."""
    mapping = model_map(model)
    if not mapping:
        return results
    annotated = []
    for item in results:
        item = dict(item)
        key = f"{item.get('siid')}:{item.get('piid')}"
        if key in mapping and "name" not in item:
            item["name"] = mapping[key]["name"]
        annotated.append(item)
    return annotated
