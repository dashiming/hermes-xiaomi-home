# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.1] - 2026-12-28

### Added
- CI workflow (`.github/workflows/tests.yml`): pytest on Ubuntu with Python 3.10–3.13, with the declared `python-miio>=0.5.12,<0.6` dependency installed.
- Release workflow (`.github/workflows/release.yml`): on a `v*` tag, checks that the tag matches `plugin.yaml`'s version, re-runs the test suite, and publishes a GitHub Release with notes generated from the commit history by `scripts/release_notes.py` (Conventional Commit categories).
- `CHANGELOG.md`, `SECURITY.md`, and private vulnerability reporting enabled for the repository.
- `CATALOG_ENTRY.draft.yaml` synced with the merged upstream `plugin-catalog/xiaomi-home.yaml`.

### Changed
- No runtime behaviour changes in this release; it is a maintenance/CI release.

## [0.1.0] - 2026-12-28

Initial public release, admitted to the official Hermes plugin catalog (see the catalog PR merged 2026-12-28) and tagged at the catalog-pinned commit. See the [v0.1.0 release notes](https://github.com/dashiming/hermes-xiaomi-home/releases/tag/v0.1.0) for the full feature list.

### Added
- LAN control of Mi Home devices (MIoT spec, python-miio legacy transport): `xiaomi_devices`, `xiaomi_get_props`, `xiaomi_set_props`, `xiaomi_device_info`.
- Approval-gated writes: `pre_tool_call` hook resolves through `_resolve_write_request()`, shows resolved device/property/value, and scopes remembered approval with a full-SHA-256 change-level `rule_key`.
- Logging hygiene (`lan._quiet_miio_debug()`), timeout forwarding, bounded dependency `python-miio>=0.5.12,<0.6`; 101 tests with Hermes core importable; live-verified on `chuangmi.plug.212a01`.
- Canonical Apache-2.0 `LICENSE`; recovery/approval hardening and live-verified behaviour documented in the README.

[Unreleased]: https://github.com/dashiming/hermes-xiaomi-home/compare/v0.1.1...HEAD
[0.1.1]: https://github.com/dashiming/hermes-xiaomi-home/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/dashiming/hermes-xiaomi-home/releases/tag/v0.1.0
