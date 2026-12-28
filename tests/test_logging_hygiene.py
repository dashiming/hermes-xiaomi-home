"""Log hygiene: python-miio's DEBUG raw-frame logging must never leak tokens.

python-miio's legacy transport logs raw frames at DEBUG
(``miio/miioprotocol.py``), and the miIO.info reply echoes the plain device
token — with Hermes ``--verbose`` (root DEBUG) those records would land in the
user's log. The plugin runs every device operation inside
``lan._quiet_miio_debug()``; these tests prove the leak shape exists and that
the plugin path suppresses it (and restores the logger level).
"""

from __future__ import annotations

import logging

import pytest

from xiaomi_home_plugin.xiaomi_home import lan

TOKEN = "0123456789abcdef0123456789abcdef"  # obviously fake test token
RAW_INFO = {"model": "chuangmi.plug.212a01", "fw_ver": "2.1.8_0044",
            "hw_ver": "esp32", "miio_ver": "0.0.9", "token": TOKEN}


class _LoggingDevice:
    """Fake Device whose send logs a python-miio-style DEBUG frame with the token."""

    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def send(self, method, params):
        self.calls.append((method, params))
        logging.getLogger("miio.miioprotocol").debug(
            "%s:54321 >>: %s token=%s", "192.168.1.23", "RAWFRAME", TOKEN)
        return self.reply


@pytest.fixture
def install_logging_device(monkeypatch):
    created = []

    def _install(reply=None):
        reply = reply if reply is not None else [
            {"did": "1", "siid": 2, "piid": 1, "value": True, "code": 0}]

        def _import():
            def _make(ip, tok, *args, **kwargs):
                dev = _LoggingDevice(reply)
                dev.ip, dev.token = ip, tok
                created.append(dev)
                return dev
            return _make

        monkeypatch.setattr(lan, "_import_device_class", _import)
        return created

    return _install


def test_python_miio_shape_leaks_token_at_root_debug(caplog):
    """Control: under root DEBUG a miio.miioprotocol DEBUG record carries the token."""
    miio_logger = logging.getLogger("miio")
    previous = miio_logger.level
    miio_logger.setLevel(logging.NOTSET)
    try:
        with caplog.at_level(logging.DEBUG):
            logging.getLogger("miio.miioprotocol").debug("RAWFRAME token=%s", TOKEN)
        assert TOKEN in caplog.text  # the leak this plugin must prevent
    finally:
        miio_logger.setLevel(previous)


def test_plugin_device_io_suppresses_miio_debug_frames(install_logging_device, caplog):
    install_logging_device()
    miio_logger = logging.getLogger("miio")
    previous = miio_logger.level
    miio_logger.setLevel(logging.NOTSET)  # effective level follows root DEBUG
    try:
        with caplog.at_level(logging.DEBUG):
            dev = lan.make_device(TOKEN, "192.168.1.23")
            results = lan.read_properties(dev, [{"did": "1", "siid": 2, "piid": 1}])
        assert results[0]["value"] is True
        assert TOKEN not in caplog.text, "miio DEBUG frame leaked the device token"
        assert miio_logger.level == logging.NOTSET  # restored after the call
    finally:
        miio_logger.setLevel(previous)


def test_plugin_device_info_suppresses_miio_debug_frames(install_logging_device, caplog):
    install_logging_device(reply=dict(RAW_INFO))
    miio_logger = logging.getLogger("miio")
    previous = miio_logger.level
    miio_logger.setLevel(logging.DEBUG)  # explicit DEBUG config is quieted during I/O too
    try:
        with caplog.at_level(logging.DEBUG):
            result = lan.health_probe(TOKEN, "192.168.1.23")
        assert result["online"] is True
        assert TOKEN not in caplog.text
        assert miio_logger.level == logging.DEBUG  # restored to the configured level
    finally:
        miio_logger.setLevel(previous)


def test_quiet_context_restores_level_after_exception():
    miio_logger = logging.getLogger("miio")
    miio_logger.setLevel(logging.NOTSET)
    try:
        with pytest.raises(RuntimeError):
            with lan._quiet_miio_debug():
                assert miio_logger.level == logging.INFO
                raise RuntimeError("boom")
        assert miio_logger.level == logging.NOTSET
    finally:
        miio_logger.setLevel(logging.NOTSET)
