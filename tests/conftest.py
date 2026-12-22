"""Test bootstrap: import the plugin directory as the package ``xiaomi_home_plugin``.

Mirrors the xiaoai-speaker conftest: the Hermes plugin loader imports a
directory plugin as a package, so tests mirror that under a stable alias. The
repo root is removed from ``sys.path`` so this plugin's ``tools.py`` cannot
shadow core's ``tools`` package, and the root is collected as a plain
directory (its ``__init__.py`` has relative imports pytest cannot resolve
standalone).

python-miio is NOT installed in the test environment: conftest installs a
``miio`` stub in ``sys.modules`` BEFORE the plugin's lan module could import
it, and individual tests swap ``lan._import_device_class`` for a fake Device.
"""

from __future__ import annotations

import importlib
import importlib.util
import sys
import types
from pathlib import Path

import pytest

PACKAGE = "xiaomi_home_plugin"
_ROOT = Path(__file__).resolve().parents[1]

# ``python -m pytest`` from the repo root puts the root on sys.path, where this
# plugin's ``tools.py`` would shadow core's ``tools`` package when core is imported.
sys.path[:] = [p for p in sys.path if Path(p or ".").resolve() != _ROOT]


def _install_miio_stub() -> None:
    """Stub ``miio`` so ``from miio import Device`` never hits the real package."""
    if "miio" in sys.modules and getattr(sys.modules["miio"], "_xiaomi_home_test_stub", False):
        return
    module = types.ModuleType("miio")
    module._xiaomi_home_test_stub = True

    class Device:  # placeholder; tests patch ``lan._import_device_class`` instead
        def __init__(self, host, token, *args, **kwargs):
            # Records the construction so tests can assert ip/token wiring;
            # no real I/O is possible (no network code exists in this stub).
            self.host = host
            self.token = token

    module.Device = Device
    sys.modules["miio"] = module


_install_miio_stub()


def _load_plugin_package():
    if PACKAGE in sys.modules:
        return sys.modules[PACKAGE]
    spec = importlib.util.spec_from_file_location(
        PACKAGE, _ROOT / "__init__.py", submodule_search_locations=[str(_ROOT)])
    module = importlib.util.module_from_spec(spec)
    sys.modules[PACKAGE] = module
    spec.loader.exec_module(module)
    return module


plugin = _load_plugin_package()

# Expose the plugin's ``xiaomi_home`` subpackage as a top-level module so tests
# can import ``xiaomi_home.lan`` / ``xiaomi_home.props`` / ``xiaomi_home.storage``
# directly and monkeypatch the single transport seam (``lan.make_device``).
for _sub in ("lan", "props", "storage"):
    importlib.import_module(f"xiaomi_home_plugin.xiaomi_home.{_sub}")
sys.modules.setdefault("xiaomi_home",
                       importlib.import_module("xiaomi_home_plugin.xiaomi_home"))
for _sub in ("lan", "props", "storage"):
    sys.modules.setdefault(
        f"xiaomi_home.{_sub}",
        importlib.import_module(f"xiaomi_home_plugin.xiaomi_home.{_sub}"))


class _RepoRootIsNotATestPackage:
    """The repo root *is* the plugin package (it has an ``__init__.py`` with relative
    imports), so pytest would collect it as a test ``Package`` and import that
    ``__init__.py`` standalone during setup, where the relative imports cannot
    resolve. Collect the root as a plain directory instead."""

    @pytest.hookimpl(tryfirst=True)
    def pytest_collect_directory(self, path, parent):
        if Path(path).resolve() == _ROOT:
            return pytest.Dir.from_parent(parent, path=path)
        return None


def pytest_configure(config):
    if not config.pluginmanager.has_plugin("xiaomi-home-repo-root"):
        config.pluginmanager.register(_RepoRootIsNotATestPackage(), "xiaomi-home-repo-root")


@pytest.fixture
def plugin_module():
    return plugin


@pytest.fixture(autouse=True)
def fresh_imported_devices(monkeypatch):
    """Every test starts with no imported devices unless it configures some."""
    mod = importlib.import_module(f"{PACKAGE}.tools")
    monkeypatch.setattr(mod, "_secret", lambda name: "")
    # Keep the metadata cache out of the real plugin data dir during tests.
    import tempfile
    monkeypatch.setattr(mod, "_data_dir",
                        lambda: tempfile.mkdtemp(prefix="xiaomi-home-test-"))
    yield
