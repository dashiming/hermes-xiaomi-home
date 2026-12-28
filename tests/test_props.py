"""Property maps: friendly-name resolution, passthrough, unknown models."""

from __future__ import annotations

import pytest

from xiaomi_home_plugin.xiaomi_home import props

PLUG = "chuangmi.plug.212a01"


def test_describe_known_model():
    desc = props.describe_device(PLUG)
    assert desc["generic"] is False
    assert desc["props"]["2:1"]["name"] == "on"
    assert desc["props"]["5:6"]["name"] == "electric_power"


def test_describe_unknown_model_is_generic():
    desc = props.describe_device("zhimi.airpurifier.m1")
    assert desc["generic"] is True
    assert desc["props"] == {}


def test_describe_no_model_is_generic():
    assert props.describe_device(None)["generic"] is True
    assert props.describe_device("")["generic"] is True


def test_model_map_case_insensitive():
    assert props.model_map(PLUG.upper()) is not None
    assert props.model_map("  " + PLUG + " ") is not None


def test_resolve_friendly_name_known_model():
    resolved = props.resolve_props(PLUG, [{"name": "on"}, {"name": "voltage"}])
    assert resolved[0]["siid"] == 2 and resolved[0]["piid"] == 1
    assert resolved[1]["siid"] == 5 and resolved[1]["piid"] == 3


def test_resolve_explicit_passthrough_any_model():
    resolved = props.resolve_props("unknown.model", [{"siid": 1, "piid": 2}])
    assert resolved == [{"siid": 1, "piid": 2}]


def test_resolve_name_unknown_for_model_raises():
    with pytest.raises(ValueError) as excinfo:
        props.resolve_props(PLUG, [{"name": "humidity"}])
    assert "humidity" in str(excinfo.value)
    assert "siid" in str(excinfo.value)  # guidance toward passthrough


def test_resolve_name_on_unknown_model_raises_with_guidance():
    with pytest.raises(ValueError) as excinfo:
        props.resolve_props("zhimi.airpurifier.m1", [{"name": "on"}])
    assert "siid" in str(excinfo.value)


def test_resolve_malformed_entries_raise():
    with pytest.raises(ValueError):
        props.resolve_props(PLUG, ["on"])  # not an object
    with pytest.raises(ValueError):
        props.resolve_props(PLUG, [{"label": "on"}])  # neither name nor siid/piid
    with pytest.raises(ValueError):
        props.resolve_props(PLUG, [{"siid": "x", "piid": 1}])  # non-integer


def test_resolve_keeps_value_for_writes():
    resolved = props.resolve_props(PLUG, [{"name": "on", "value": True}])
    assert resolved == [{"siid": 2, "piid": 1, "name": "on", "value": True}]


def test_annotate_results_adds_names():
    results = [{"siid": 2, "piid": 1, "value": True, "code": 0}]
    annotated = props.annotate_results(PLUG, results)
    assert annotated[0]["name"] == "on"
    # Original list untouched.
    assert "name" not in results[0]


def test_annotate_results_unknown_model_unchanged():
    results = [{"siid": 2, "piid": 1, "value": True, "code": 0}]
    assert props.annotate_results("other.model", results) == results


# -- conflicting name vs siid/piid inputs ----------------------------------------------

def test_resolve_name_with_consistent_ids_is_accepted():
    """A name paired with the ids it maps to is fine and keeps the canonical name."""
    resolved = props.resolve_props(
        PLUG, [{"name": "on", "siid": 2, "piid": 1, "value": True}])
    assert resolved == [{"siid": 2, "piid": 1, "name": "on", "value": True}]


def test_resolve_conflicting_name_and_ids_raises():
    """name 'on' with ids 2:6 (temperature) is refused — never resolved by ids."""
    with pytest.raises(ValueError) as excinfo:
        props.resolve_props(PLUG, [{"name": "on", "siid": 2, "piid": 6, "value": 1}])
    message = str(excinfo.value)
    assert "conflict" in message
    assert "on" in message and "siid 2/piid 6" in message


def test_resolve_name_with_ids_outside_the_map_raises():
    with pytest.raises(ValueError) as excinfo:
        props.resolve_props(PLUG, [{"name": "on", "siid": 9, "piid": 9}])
    assert "no known property" in str(excinfo.value)


def test_resolve_name_with_ids_on_unknown_model_raises():
    """No property map → the name cannot be verified against the ids."""
    with pytest.raises(ValueError) as excinfo:
        props.resolve_props("unknown.model", [{"name": "on", "siid": 1, "piid": 2}])
    assert "no property map" in str(excinfo.value)


def test_resolve_partial_siid_piid_raises():
    with pytest.raises(ValueError):
        props.resolve_props(PLUG, [{"siid": 2}])
    with pytest.raises(ValueError):
        props.resolve_props(PLUG, [{"name": "on", "siid": 2}])
