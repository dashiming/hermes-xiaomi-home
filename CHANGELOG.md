# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed
- `xiaomi_devices_json` validation is now per-entry: an entry missing `did`/`token`/`ip` (or a non-object entry) is skipped and reported by `xiaomi_devices` as `skipped: [{index, reason}]` — field names only, values never echoed — instead of rejecting the whole list. JSON-level breakage (malformed JSON, non-array) stays fail-closed. New `load_devices_with_report()`; `load_devices()` becomes a lenient wrapper, so the get/set/info handlers are unchanged (skipped devices simply never resolve).
- README: token/IP onboarding notes — many current firmwares ignore unauthenticated discovery, but authenticated LAN commands work once `token`+`ip` are known (router DHCP client list is the reliable IP source).
- `known_issues`: refined the token-import entry with the field-verified distinction (discovery ignored ≠ control blocked).
- **Renamed the device parameter to `device_ref`** (`xiaomi_get_props`, `xiaomi_set_props`, `xiaomi_device_info` — schemas, handlers, the shared `_resolve_write_request` used by both the handler and the approval hook, and the audit event). The Hermes gateway pops and validates the `device` argument key globally for its own agent/user device routing (`tools/user_device/dispatch.py`) before any handler runs, so a plugin parameter named `device` can never arrive through the gateway. Schemas now require `device_ref`; handlers still accept the legacy `device` key for direct (non-gateway) callers.

## [0.2.0] - 2026-12-28

### Added
- Capability-scoped permission model (`xiaomi_permissions`: `read`,`write`; default both) enforced in handlers and the approval hook; unknown scopes fail closed.
- Fine-grained per-device authorization via `xiaomi_allowed_devices` (exact name or did allowlist; filters listing and blocks other devices everywhere).
- Tool-call idempotency for `xiaomi_set_props` (`idempotency_key`, 10-minute replay window, conflict refused, approval skipped for cached replays).
- Execution audit log (`xiaomi_audit_log`, default on): `audit.jsonl` JSONL with tool/action/target/outcome/duration and hashed values only; 1 MB rotation.
- Configurable LAN timeout `xiaomi_timeout_seconds` (1–30 s, default 4) forwarded to `miio.Device` and health probes.
- `RELEASING.md` + `scripts/catalog_pin_check.py`: release checklist and automated check for whether the official catalog commit pin must move.

### Changed
- **Writes are no longer retried**: a timed-out `set_properties` gets one attempt and returns `outcome_unknown: true` with read-back instructions (reads/info still retry once).
- `plugin.yaml` declares the new settings; `provides_hooks` unchanged.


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

[Unreleased]: https://github.com/dashiming/hermes-xiaomi-home/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/dashiming/hermes-xiaomi-home/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/dashiming/hermes-xiaomi-home/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/dashiming/hermes-xiaomi-home/releases/tag/v0.1.0
