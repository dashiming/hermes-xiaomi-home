"""Non-secret device metadata cache for the xiaomi-home plugin.

This store persists ONLY whitelisted, non-sensitive metadata (name, model, ip,
last-seen timestamp, health probe results, firmware versions) keyed by device
id. Tokens NEVER live here — device tokens stay exclusively in the Hermes
secret config (``xiaomi_devices_json``) and are read via
``agent.secret_scope.get_secret``. The cache is a convenience snapshot for
fast device listing; the secret config remains the source of truth.

Pure standard library; directory permissions are enforced with ``os.chmod``
(0700 dir / 0600 file) and files are written atomically (tmp + rename).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

DIR_MODE = 0o700
FILE_MODE = 0o600

# Whitelisted metadata fields — anything else passed to update_entry is dropped.
METADATA_FIELDS = (
    "name", "model", "ip", "last_seen", "last_health", "fw_ver", "hw_ver", "miio_ver",
)


class DeviceCache:
    """JSON-file persistence for non-secret device metadata (did -> fields)."""

    def __init__(self, data_dir: Path | str):
        self.data_dir = Path(data_dir)

    # -- directory -----------------------------------------------------------

    def ensure_dir(self) -> Path:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.data_dir, DIR_MODE)
        except OSError:
            pass
        return self.data_dir

    # -- persistence ----------------------------------------------------------

    @property
    def _path(self) -> Path:
        return self.data_dir / "devices_cache.json"

    def load(self) -> Dict[str, Dict[str, Any]]:
        """Return the cached did -> metadata mapping ({} when absent/broken)."""
        try:
            with open(self._path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(did): dict(meta) for did, meta in data.items()
                if isinstance(meta, dict)}

    def save(self, entries: Dict[str, Dict[str, Any]]) -> Path:
        self.ensure_dir()
        path = self._path
        tmp = path.with_suffix(path.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(entries, handle, ensure_ascii=False, indent=1)
        os.chmod(tmp, FILE_MODE)
        os.replace(tmp, path)
        try:
            os.chmod(path, FILE_MODE)
        except OSError:
            pass
        return path

    # -- entry updates ----------------------------------------------------------

    def update_entry(self, did: str, **fields: Any) -> Dict[str, Any]:
        """Merge whitelisted fields into the entry for ``did`` and persist.

        Non-whitelisted field names are dropped; values are coerced to JSON-safe
        scalars (str/int/float/bool/None) so a stray object can never leak into
        the cache file.
        """
        did = str(did).strip()
        entries = self.load()
        entry = entries.get(did, {})
        for key in METADATA_FIELDS:
            if key in fields:
                value = fields[key]
                if value is None or isinstance(value, (str, int, float, bool)):
                    entry[key] = value
        entries[did] = entry
        self.save(entries)
        return entry

    def get(self, did: str) -> Optional[Dict[str, Any]]:
        return self.load().get(str(did).strip())
