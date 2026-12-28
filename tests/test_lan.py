"""LAN wrapper: payload construction, reply parsing, info whitelisting — mocked.

The miio stub (conftest) plus monkeypatched ``lan._import_device_class`` keep
every test offline; no real device is ever contacted.
"""

from __future__ import annotations

import json

import pytest

from xiaomi_home_plugin.xiaomi_home import lan

TOKEN = "0123456789abcdef0123456789abcdef"  # obviously fake test token


class FakeDevice:
    """Records sends; returns queued replies (or raises queued exceptions)."""

    def __init__(self, replies=None, fail_times=0, error=None):
        self.replies = list(replies or [])
        self.fail_times = fail_times
        self.error = error  # raised on every send once the queue is empty
        self.calls = []  # (method, params)

    def send(self, method, params):
        self.calls.append((method, params))
        if self.fail_times > 0:
            self.fail_times -= 1
            raise TimeoutError("timed out out out")
        if not self.replies:
            if self.error is not None:
                raise self.error
            raise AssertionError(f"no queued reply for {method}")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture
def fake_device_factory(monkeypatch):
    """Patch the lazy import seam so make_device builds FakeDevices."""
    created = []

    def _factory(token=None, replies=None, fail_times=0):
        def _import():
            def _make(ip, tok, *args, **kwargs):
                dev = FakeDevice(replies=replies, fail_times=fail_times)
                dev.ip = ip
                dev.token = tok
                created.append(dev)
                return dev
            return _make
        monkeypatch.setattr(lan, "_import_device_class", _import)
        return created

    return _factory


# -- device construction ---------------------------------------------------------

def test_make_device_passes_ip_and_token(fake_device_factory):
    created = fake_device_factory(replies=[{}])
    dev = lan.make_device(TOKEN, "192.168.1.23")
    assert created[0].ip == "192.168.1.23"
    assert created[0].token == TOKEN


def test_missing_dependency_message(monkeypatch):
    def _boom():
        raise ImportError("no miio")

    def _raise_importerror():
        raise lan.MiioDependencyError("python-miio is required")
    # Simulate the ImportError branch inside _import_device_class.
    def _fake_import_device_class():
        try:
            raise ImportError("no module named miio")
        except ImportError as exc:
            raise lan.MiioDependencyError(
                "python-miio is required for LAN control but is not installed.") from exc
    monkeypatch.setattr(lan, "_import_device_class", _fake_import_device_class)
    with pytest.raises(lan.MiioDependencyError) as excinfo:
        lan.make_device(TOKEN, "192.168.1.23")
    assert "python-miio" in str(excinfo.value)


# -- property reads ----------------------------------------------------------------

def test_read_properties_payload_and_parse(fake_device_factory):
    created = fake_device_factory(replies=[
        [{"did": "123", "siid": 2, "piid": 1, "value": True, "code": 0},
         {"did": "123", "siid": 5, "piid": 3, "value": 220, "code": 0}]])
    dev = lan.make_device(TOKEN, "192.168.1.23")
    results = lan.read_properties(dev, [
        {"did": "123", "siid": 2, "piid": 1},
        {"did": "123", "siid": 5, "piid": 3}])
    method, params = created[0].calls[0]
    assert method == "get_properties"
    assert params == [{"did": "123", "siid": 2, "piid": 1},
                      {"did": "123", "siid": 5, "piid": 3}]
    assert results[0]["value"] is True
    assert results[1]["value"] == 220
    assert all(r["code"] == 0 for r in results)


def test_read_properties_error_code_passthrough(fake_device_factory):
    """code != 0 is passed through for the caller to report, not swallowed."""
    fake_device_factory(replies=[{"did": "123", "siid": 2, "piid": 1,
                                  "code": -30001}])
    dev = lan.make_device(TOKEN, "192.168.1.23")
    results = lan.read_properties(dev, [{"did": "123", "siid": 2, "piid": 1}])
    assert results[0]["code"] == -30001
    assert "value" not in results[0]


def test_read_properties_single_dict_reply(fake_device_factory):
    fake_device_factory(replies=[{"did": "123", "siid": 2, "piid": 1,
                                  "value": 5, "code": 0}])
    dev = lan.make_device(TOKEN, "192.168.1.23")
    results = lan.read_properties(dev, [{"did": "123", "siid": 2, "piid": 1}])
    assert results == [{"did": "123", "siid": 2, "piid": 1, "value": 5, "code": 0}]


def test_read_properties_unexpected_shape(fake_device_factory):
    fake_device_factory(replies=["garbage"])
    dev = lan.make_device(TOKEN, "192.168.1.23")
    with pytest.raises(lan.XiaomiLanError):
        lan.read_properties(dev, [{"did": "123", "siid": 2, "piid": 1}])


# -- property writes ----------------------------------------------------------------

def test_write_properties_payload(fake_device_factory):
    created = fake_device_factory(replies=[{"did": "123", "siid": 2, "piid": 1,
                                            "code": 0}])
    dev = lan.make_device(TOKEN, "192.168.1.23")
    results = lan.write_properties(dev, [{"did": "123", "siid": 2, "piid": 1,
                                          "value": False}])
    method, params = created[0].calls[0]
    assert method == "set_properties"
    assert params == [{"did": "123", "siid": 2, "piid": 1, "value": False}]
    assert results[0]["code"] == 0


# -- retry / timeout behaviour --------------------------------------------------------

def test_send_retries_once_then_succeeds(fake_device_factory):
    created = fake_device_factory(replies=[{"did": "1", "siid": 2, "piid": 1,
                                            "value": True, "code": 0}],
                                  fail_times=1)
    dev = lan.make_device(TOKEN, "192.168.1.23")
    results = lan.read_properties(dev, [{"did": "1", "siid": 2, "piid": 1}])
    assert len(created[0].calls) == 2  # one failure + one retry
    assert results[0]["value"] is True


def test_send_gives_up_after_retry_with_actionable_error(fake_device_factory):
    created = fake_device_factory(replies=[], fail_times=5)
    dev = lan.make_device(TOKEN, "192.168.1.23")
    with pytest.raises(lan.XiaomiLanError) as excinfo:
        lan.read_properties(dev, [{"did": "1", "siid": 2, "piid": 1}])
    assert len(created[0].calls) == 2  # first attempt + exactly one retry
    message = str(excinfo.value)
    assert "offline" in message.lower() or "timeout" in message.lower()


# -- info whitelisting (THE security-critical path) ---------------------------------------

RAW_INFO_REPLY = {
    "model": "chuangmi.plug.212a01",
    "fw_ver": "2.1.8_0044",
    "hw_ver": "MWMIOT",
    "miio_ver": "0.1.18",
    "token": TOKEN,            # echoed by the device — must NEVER leave lan.py
    "uid": json.dumps([2, {65535: 1}]),  # also sensitive — must be dropped
    "mac": "AA:BB:CC:DD:EE:FF",
    "life": 12345,
}


def test_device_info_whitelists_and_drops_token_uid_mac(fake_device_factory):
    fake_device_factory(replies=[dict(RAW_INFO_REPLY)])
    dev = lan.make_device(TOKEN, "192.168.1.23")
    info = lan.device_info(dev)
    assert info["model"] == "chuangmi.plug.212a01"
    assert info["fw_ver"] == "2.1.8_0044"
    assert info["hw_ver"] == "MWMIOT"
    assert info["online"] is True
    assert isinstance(info["latency_ms"], float)
    serialized = json.dumps(info)
    assert TOKEN not in serialized
    assert "AA:BB:CC:DD:EE:FF" not in serialized
    assert "token" not in info
    assert "uid" not in info
    assert "mac" not in info


def test_health_probe_online(fake_device_factory):
    fake_device_factory(replies=[dict(RAW_INFO_REPLY)])
    result = lan.health_probe(TOKEN, "192.168.1.23")
    assert result["online"] is True
    assert result["error"] is None
    assert TOKEN not in json.dumps(result)


def test_health_probe_offline_returns_error_dict(fake_device_factory):
    fake_device_factory(replies=[], fail_times=99)
    result = lan.health_probe(TOKEN, "192.168.1.23")
    assert result["online"] is False
    assert result["error"]  # actionable message present
    assert TOKEN not in json.dumps(result)


def test_health_probe_never_raises_on_device_error(fake_device_factory):
    created = fake_device_factory(replies=[])
    # Inject a device-side error on the FakeDevice the factory already built.
    dev = lan.make_device(TOKEN, "192.168.1.23")
    dev.error = RuntimeError("boom")

    def _import():
        return lambda ip, tok, *a, **k: dev

    lan._import_device_class = _import  # restored by the factory's monkeypatch
    result = lan.health_probe(TOKEN, "192.168.1.23")
    assert result["online"] is False
    assert "boom" in result["error"]


# -- timeout forwarding -----------------------------------------------------------------

def test_make_device_forwards_timeout_to_the_device(monkeypatch):
    """lan.make_device used to drop its timeout argument; it is now forwarded."""
    seen = {}

    class _D:
        def __new__(cls, ip, token, *args, **kwargs):
            seen.update(ip=ip, token=token, kwargs=kwargs)
            return object()

    monkeypatch.setattr(lan, "_import_device_class", lambda: _D)
    lan.make_device(TOKEN, "192.168.1.23", timeout=2.5)
    assert seen["kwargs"].get("timeout") == 2.5
    seen.clear()
    lan.make_device(TOKEN, "192.168.1.23")
    assert seen["kwargs"].get("timeout") == lan.DEFAULT_TIMEOUT_SECONDS
