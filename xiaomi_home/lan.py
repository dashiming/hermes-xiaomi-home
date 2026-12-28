"""LAN transport for the xiaomi-home plugin: a thin python-miio wrapper.

The protocol layer is python-miio's LEGACY miIO transport (UDP + AES-CBC with
the imported device token). This is the path field-verified on
chuangmi.plug.212a01 (fw 2.1.8_0044) on 2026-12-22: both MIoT property reads
and writes returned code=0 over ``dev.send("get_properties"/"set_properties",
...)``. Nothing here hand-rolls crypto or framing — python-miio owns that.

SECURITY INVARIANT: the device ECHOES THE TOKEN in its miIO.info reply. This
module never returns, logs, or stores a raw device response. ``device_info``
extracts a fixed whitelist (model, fw_ver, hw_ver, miio_ver, online) and drops
everything else (token, uid, mac, ...). ``get_properties`` / ``set_properties``
replies contain only did/siid/piid/value/code and pass through unchanged.

python-miio is imported LAZILY inside the device factory so importing this
module (and the whole plugin) never requires the dependency — the Hermes
capability probe and unit tests run without it.
"""

from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

DEFAULT_TIMEOUT_SECONDS = 4.0
RETRIES = 1  # one retry after the first failure; never an infinite loop

# Whitelist for miIO.info extraction. The raw reply echoes the token and the
# device uid/mac — anything not listed here is DISCARDED, never logged.
INFO_WHITELIST = ("model", "fw_ver", "hw_ver", "miio_ver")

_MIIO_LOGGER = "miio"


@contextmanager
def _quiet_miio_debug():
    """Suppress DEBUG records from the ``miio`` logger hierarchy during device I/O.

    python-miio's legacy transport logs raw request/reply frames at DEBUG
    (``miio/miioprotocol.py``: ``_LOGGER.debug("%s:%s >>: %s", ip, port, request)``
    and DEBUG-level reply dumps). The frame's token slot is derived from the
    device token and the miIO.info reply echoes the plain token, so those
    records must never reach a Hermes ``--verbose`` (root DEBUG) log. The
    plugin raises the ``miio`` logger to INFO for the duration of each device
    operation and restores the previous level afterwards.
    """
    logger = logging.getLogger(_MIIO_LOGGER)
    previous = logger.level
    if previous < logging.INFO:  # NOTSET (0) or DEBUG (10)
        logger.setLevel(logging.INFO)
    try:
        yield
    finally:
        logger.setLevel(previous)


class MiioDependencyError(RuntimeError):
    """python-miio is not installed — with actionable install guidance."""


class XiaomiLanError(RuntimeError):
    """A LAN operation failed (offline device, RPC error, bad reply shape)."""


def _import_device_class():
    """Lazily import ``miio.Device`` with a clear missing-dependency message."""
    try:
        from miio import Device  # noqa: PLC0415 — lazy by design
        return Device
    except ImportError as exc:
        raise MiioDependencyError(
            "python-miio is required for LAN control but is not installed. "
            "Install it with: pip install 'python-miio>=0.5.12' (or re-run "
            "'hermes plugins install xiaomi-home --install-deps' / repair the "
            "plugin environment)."
        ) from exc


def make_device(token: str, ip: str, timeout: float = DEFAULT_TIMEOUT_SECONDS):
    """Build a python-miio ``Device`` from an imported (token, ip) pair.

    ``timeout`` is forwarded to the Device constructor (python-miio's socket
    timeout for UDP requests). Device construction and every send run inside
    :func:`_quiet_miio_debug`, so python-miio's DEBUG raw-frame logging cannot
    leak the token into Hermes logs.
    """
    device_class = _import_device_class()
    with _quiet_miio_debug():
        try:
            return device_class(ip, token, timeout=timeout)
        except TypeError as exc:
            raise XiaomiLanError(f"could not create device client for {ip}: {exc}") from exc


def _send_with_retry(dev, method: str, params: Any, retries: int = RETRIES) -> Any:
    """``dev.send`` with a bounded retry count; raises XiaomiLanError.

    Reads/info use one retry (idempotent). Mutating writes pass ``retries=0``:
    a UDP timeout after sending a write is ambiguous (the device may have
    applied it), so the plugin never re-sends a write blindly — the handler
    reports ``outcome_unknown`` and tells the caller to read the property back.
    Runs inside :func:`_quiet_miio_debug` (python-miio logs raw frames at DEBUG).
    """
    last_error: Optional[Exception] = None
    attempts = max(0, int(retries)) + 1
    with _quiet_miio_debug():
        for _attempt in range(attempts):
            try:
                return dev.send(method, params)
            except Exception as exc:  # noqa: BLE001 — python-miio raises many transport types
                last_error = exc
    text = str(last_error)
    lowered = text.lower()
    if "timed out" in lowered or "timeout" in lowered:
        suffix = "after retry" if attempts > 1 else "after one attempt, not retried — outcome unknown"
        raise XiaomiLanError(
            f"device did not answer '{method}' (UDP timeout {suffix}) — the "
            f"device may be offline, on another network, or filtering LAN "
            f"packets; check its IP and power ({text})"
        ) from last_error
    raise XiaomiLanError(f"'{method}' failed: {text}") from last_error


def _as_result_list(reply: Any) -> List[Dict[str, Any]]:
    """Coerce a get/set_properties reply into a list of result dicts."""
    if isinstance(reply, dict):
        # python-miio may return a single result dict for a single-item request.
        return [reply]
    if isinstance(reply, list):
        return [item for item in reply if isinstance(item, dict)]
    raise XiaomiLanError(f"unexpected RPC reply shape: {type(reply).__name__}")


def read_properties(dev, requests: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """MIoT property read: [{"did","siid","piid"}] -> [{"did","siid","piid","value","code"}]."""
    payload = [{"did": str(r["did"]), "siid": int(r["siid"]), "piid": int(r["piid"])}
               for r in requests]
    reply = _send_with_retry(dev, "get_properties", payload)
    return _as_result_list(reply)


def write_properties(dev, requests: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """MIoT property write: [{"did","siid","piid","value"}] -> [{"did","siid","piid","code"}]."""
    payload = [{"did": str(r["did"]), "siid": int(r["siid"]), "piid": int(r["piid"]),
                "value": r["value"]} for r in requests]
    reply = _send_with_retry(dev, "set_properties", payload, retries=0)
    return _as_result_list(reply)


def device_info(dev) -> Dict[str, Any]:
    """Whitelisted miIO.info snapshot plus measured latency.

    The raw reply is NEVER returned or logged — it echoes the device token.
    Only the INFO_WHITELIST fields plus ``online`` and ``latency_ms`` leave
    this function.
    """
    start = time.monotonic()
    raw = _send_with_retry(dev, "miIO.info", [])
    latency_ms = round((time.monotonic() - start) * 1000.0, 1)
    if not isinstance(raw, dict):
        raise XiaomiLanError("miIO.info returned an unexpected shape")
    info: Dict[str, Any] = {
        key: raw[key] for key in INFO_WHITELIST if key in raw
    }
    info["online"] = True
    info["latency_ms"] = latency_ms
    return info


def health_probe(token: str, ip: str,
                 timeout: float = DEFAULT_TIMEOUT_SECONDS) -> Dict[str, Any]:
    """One-shot health check for ``xiaomi_devices(health_check=True)``.

    Returns {"online": bool, "latency_ms": float|None, "error": str|None, ...}
    with whitelisted info fields on success. Never raises; never touches raw
    reply contents beyond the whitelist.
    """
    start = time.monotonic()
    try:
        dev = make_device(token, ip, timeout)
        info = device_info(dev)
        info["error"] = None
        return info
    except MiioDependencyError:
        raise
    except Exception as exc:  # noqa: BLE001 — health checks must not raise
        return {
            "online": False,
            "latency_ms": round((time.monotonic() - start) * 1000.0, 1),
            "error": str(exc),
        }
