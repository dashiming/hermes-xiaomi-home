# xiaomi-home

Native Xiaomi Smart Home integration for [Hermes Agent](https://github.com/NousResearch/hermes-agent): direct **LAN control of Mi Home devices** (MIoT spec over the python-miio legacy transport) with **user-imported device tokens** — no Home Assistant, no cloud required at runtime.

This is a community plugin. It is an **unofficial** client and is not affiliated with Xiaomi. It **complements** the [xiaoai-speaker](https://github.com/dashiming/hermes-xiaoai-speaker) plugin: that plugin owns voice/speaker interaction (MiNA API); this plugin owns device state and control over the LAN.

## What it does

Four tools in the `xiaomi` toolset:

| Tool | What it does |
|---|---|
| `xiaomi_devices` | List the devices you imported; optional `health_check` probes each device over LAN (miIO.info) and reports online/latency/firmware — whitelisted fields only. |
| `xiaomi_get_props` | Read MIoT properties (read-only). Friendly names for known models (e.g. `on`, `voltage`), explicit `siid`/`piid` for anything else. |
| `xiaomi_set_props` | Write MIoT properties. Every write is escalated to your approval gate before execution (see Safety); reports old→new values and per-write device codes. |
| `xiaomi_device_info` | Whitelisted miIO.info snapshot (model, firmware versions, measured latency) for troubleshooting LAN reachability. |

## Requirements

- Hermes Agent **≥ 0.21.5**
- Python **≥ 3.10** on the Hermes host
- **python-miio ≥ 0.5.12** — declared as a plugin dependency (`python_dependencies` / `pyproject.toml`); `hermes plugins install xiaomi-home` installs it. Manual fallback: `pip install 'python-miio>=0.5.12'`.
- Xiaomi devices reachable on the **same LAN** as the Hermes host, with their **tokens imported** by you (see below).

## Setup — importing devices

The plugin controls devices using **device tokens you import**. It never extracts tokens from other apps, browser profiles, or credential stores (Hermes catalog rule 11), and it never talks to any cloud API at runtime.

Obtain device tokens + LAN IPs **via your own tools** (for example, your own Home Assistant xiaomi_home integration session, or any other tool you trust with your account) — then configure ONE secret:

- `xiaomi_devices_json` (env `XIAOMI_DEVICES_JSON`) — a JSON array:

```json
[
  {
    "name": "Bedroom Plug",
    "did": "123456789",
    "token": "your-32-hex-char-device-token",
    "ip": "192.168.1.23",
    "model": "chuangmi.plug.212a01"
  }
]
```

Field notes:

- `name` — any label you like; tools accept it (case-insensitive, **exact** match — partial names are rejected so a write can never hit a device you did not name).
- `did` — numeric device id (as a string or number).
- `token` — the 32-hex-char MIoT token. Held by Hermes as a config secret; read only via `agent.secret_scope.get_secret`. **Tokens are never written to the plugin data dir, never logged, and never echoed in errors.** (The device echoes the token in its miIO.info reply; this plugin discards everything outside a strict whitelist.)
- `ip` — the device's LAN address. IPs change with DHCP leases; re-import with an updated IP when a device moves.
- `model` — optional; enables friendly property names for known models.

### Finding tokens and IPs

- **Token** — many current Xiaomi firmwares ignore unauthenticated LAN
  discovery (hello broadcasts and mDNS probes get no responses), so tokens
  cannot be harvested off the network. Extract them with your own tooling
  (e.g. your own Home Assistant xiaomi_home integration session, or a
  community token extractor you trust with your account).
- **IP** — your router's DHCP client list is the reliable source. The device
  does not need to answer discovery: once `token` + `ip` are known, the
  plugin's authenticated LAN commands work directly.

Entries missing `did`/`token`/`ip` (or entries that are not objects) are
**skipped individually** instead of invalidating the whole list —
`xiaomi_devices` reports each skip as `skipped: [{index, reason}]`, naming
the field only, never its value. Fix the entry, re-save the secret, done.
A malformed secret as a whole (not valid JSON / not an array) still fails
closed with a token-free error.

A non-secret metadata cache (name/model/ip/last-seen/health) lives in the plugin data dir with `0700`/`0600` permissions. The secret config remains the source of truth.

## Tool reference

> Note: the device parameter is named `device_ref`, not `device` — the Hermes
> gateway reserves the `device` argument key for its own agent/user routing,
> so a plugin parameter named `device` would never reach the handler through
> the gateway. Handlers still accept a legacy `device` key for direct callers.

### `xiaomi_devices`
Params: `health_check` (boolean, default `false`).

Returns `{count, devices: [{name, did, ip, model, capabilities}]}`. With `health_check: true`, each device gets a `{online, latency_ms, fw_ver, error}` probe result. Device capabilities are described per model — this plugin never assumes a uniform interface.

### `xiaomi_get_props`
Params: `device_ref` (name or did), `props` (array).

Each prop entry is either `{"name": "on"}` (friendly name, known models only) or `{"siid": 2, "piid": 1}` (explicit MIoT ids, any model). Returns `{device, did, results: [{did, siid, piid, value, code, name?}]}` — `code: 0` means the device accepted the read. Read-only.

Known-model map for `chuangmi.plug.212a01` (field-verified): `on` (2:1, rw), `temperature` (2:6), `indicator_light_on` (3:1), `on_duration` (4:1), `off_duration` (4:2), `countdown` (4:3), `task_switch` (4:4), `switch_toggle` (4:6), `power_consumption` (5:1), `electric_current` (5:2), `voltage` (5:3), `electric_power` (5:6), `surge_power` (5:7), `switch_event` (6:1, notify), `power_enable` (7:1), `over_power` (7:2), `over_power_limit` (8:1, notify).

### `xiaomi_set_props`
Params: `device_ref` (exact name or did), `props` (array of `{"name"|"siid"+"piid", "value"}`).

**Safety:** every `xiaomi_set_props` call passes a `pre_tool_call` hook that resolves the call exactly like the tool does and returns `{"action": "approve", "message": ..., "rule_key": ...}` — Hermes escalates the call to the **human-approval gate** before execution, showing the resolved device (name and did), properties (friendly name plus the siid/piid it resolves to) and the values that will actually be sent. The `rule_key` is a fingerprint of that exact change — the resolved property list is canonicalized (sorted; each value serialized deterministically as strict JSON, NaN / non-JSON-serializable values are refused) and hashed with a full SHA-256 digest (64 hex characters), so `did + [siid, piid, value]…` in any input order maps to the same key while a different device, property or value maps to a different key. A remembered **Session**/**Always** answer therefore covers only that same change — any other write asks again. A call the tool would refuse (unknown/ambiguous device or property, a name that conflicts with the siid/piid given alongside it, the same property listed twice in one batch, a missing `value`, a read-only/notify-only property) is blocked by the hook with the same error envelope, so nobody is asked to approve a write that cannot run. Denying, timing out, or an approval-gate failure refuses the write (fail closed). The tool resolves devices by exact name or did only — a partial name never matches, and a friendly name paired with conflicting numeric ids is refused (never silently resolved by ids). Any future write feature must go through the same mandatory resolution entry (`_resolve_write_request()`) and return the same change-scoped `rule_key` — there is no second write path. Prefer single-property writes — this tool sends each write as its own single-property RPC. The report shows `old → new` per property plus the device's acceptance `code`.

### `xiaomi_device_info`
Params: `device_ref`.

One-probe latency diagnostic: `{info: {model, fw_ver, hw_ver, miio_ver, online, latency_ms}}`. The raw miIO.info reply is discarded (it echoes the token); only whitelisted fields are returned.

## Limitations

These are field-audited facts (2026-12-22), not guesses:

- **LAN-only.** No cloud API calls at runtime. The Xiaomi cloud API used by some integrations is registered exclusively for Home Assistant; reusing its client would violate Hermes catalog rule 11, so this plugin does not do it.
- **Token import required.** Tokenless LAN discovery is impossible on current firmware: unauthenticated miIO.info is rejected by every tested device, and legacy `miio:discover` broadcasts get zero responses. No tool here promises device discovery.
- **String-did devices are out of LAN scope.** Cameras (`yunyi....`) and TVs (`mitv....:...`) use string dids that cannot address MIoT LAN packets (the field is u64). They belong to the cloud/P2P domain.
- **Speakers are handled by xiaoai-speaker.** Speaker miot-RPC over the legacy transport does not work (LX06 answers miIO.info but not get_properties; LX05 rejects the legacy handshake). Use the xiaoai-speaker plugin (MiNA) for speaker control.
- **No scenes/automations.** Those are cloud-domain features; out of Phase-1 scope.
- **Only one model has a verified property map** (`chuangmi.plug.212a01`). Other models work through explicit `siid`/`piid` passthrough; maps are added from field evidence only.

## Known issues / quirks (for token obtainers)

If you obtain tokens via the Home Assistant xiaomi_home cloud API yourself, these are its documented quirks (this plugin does not use that API):

- It requires `Authorization: Bearer<token>` with **no space** after `Bearer`.
- Its MIoT spec cache files use `iid` keys (`service.iid` = siid, `property.iid` = piid).
- Home device lists must merge unassigned devices (`dids`) with room-level lists (`roomlist[].dids`).
- The device-list field is `localip` (no underscore); some clients read `local_ip` and always get `None`.

## Disclosures

- **Unofficial** Xiaomi client; not affiliated with Xiaomi. Xiaomi may change or block the LAN protocol without notice (the legacy transport has already changed once — tokenless discovery is dead on current firmware).
- **Derived from** the [xiaoai-speaker](https://github.com/dashiming/hermes-xiaoai-speaker) plugin (same author); it shares the plugin architecture and secret-scope patterns. Voice/speaker functions live in that plugin, not here.
- **No telemetry, no background daemons, no self-update.** The plugin acts only when a tool is called; every network packet goes directly from the Hermes host to a device you imported.
- **Tokens are never logged or stored** outside the Hermes secret config; device replies are whitelisted before they leave the transport layer.
- **Logging hygiene:** python-miio logs raw request/reply frames at DEBUG (`miio/miioprotocol.py`), and the miIO.info reply echoes the device token. The plugin raises the `miio` logger to INFO for the duration of every device operation (constructor and each send), so a Hermes `--verbose` (root DEBUG) session cannot receive those frames; the previous logger level is restored afterwards.

## Permissions, capability model, audit & reliability

- **Capability / permission model** (plugin-internal; no Hermes host capabilities are requested — only public `ctx.register_tool` + `ctx.register_hook`): every tool belongs to a scope — `read` (`xiaomi_devices`, `xiaomi_get_props`, `xiaomi_device_info`) or `write` (`xiaomi_set_props`). `xiaomi_permissions` (default `read,write`) is the comma-separated grant list; set it to `read` for an observe-only setup. Unknown scopes fail closed.
- **Fine-grained authorization:** `xiaomi_allowed_devices` optionally restricts every operation (listing, reads, writes, and the approval hook) to an exact-name/did allowlist. Writes still require the per-change approval (`rule_key` covers did + siid:piid + value).
- **Tool-call idempotency:** `xiaomi_set_props` accepts an optional `idempotency_key` (≤128 chars). Repeating the same call with the same key and identical device/properties/values within 10 minutes returns the original result (`idempotent_replay: true`) without touching the device — and the approval hook skips re-prompting for that replay. Reusing a key for different arguments is refused.
- **Timeout & failure recovery:** `xiaomi_timeout_seconds` (1–30 s, default 4) sets the LAN request timeout. Reads/info retry once; **writes are never re-sent blindly** — a UDP timeout is reported with `outcome_unknown: true` and instructions to read the property back before retrying.
- **Execution audit:** when `xiaomi_audit_log` is enabled (default), every tool call and approval decision appends a JSONL record to `audit.jsonl` in the plugin data dir (0600, rotated at 1 MB): tool, action class, target did, outcome, duration, and only *hashes* of write values / idempotency keys — tokens and raw values never enter the log.
- **Sensitive operations:** `xiaomi_set_props` is always escalated to Hermes' approval gate by the `pre_tool_call` hook; calls the handler or permission model would refuse are blocked before any approval prompt.

## 中文简介

xiaomi-home 是 Hermes Agent 的小米米家直控插件：通过局域网（MIoT 协议，python-miio 传输）直接读取和控制米家设备，设备 token 由用户自行导入，运行时不需要云端、不需要 Home Assistant。**所有写入操作（xiaomi_set_props）都会先通过 pre_tool_call hook 升级到用户审批门控**：hook 用与工具完全相同的解析逻辑，展示真正会写入的设备（名称 + did）、属性（名称 + siid/piid）和新值；`rule_key` 是该次变更的指纹：解析后的属性列表会规范化（排序、值按严格 JSON 确定性序列化，NaN / 不可 JSON 序列化的值直接拒绝）并用完整 SHA-256（64 位十六进制）做摘要，所以 `did + [siid, piid, value]…` 无论输入顺序如何都得到同一个 key，而不同设备、属性或值得到不同 key；「本次会话/始终允许」只覆盖这一项具体变更，其它写入会重新询问。工具会拒绝的调用（未知/冲突的设备或属性、name 与 siid/piid 不一致、同一批次里重复列出同一属性、缺少 value、只读属性）由 hook 直接拦截并返回同样的错误，不会让人去批准一个根本不会执行的写入；只读属性和缺少 value 的写入一律拒绝，设备名或 did 必须精确匹配。语音/音箱功能请使用配套的 xiaoai-speaker 插件。所有写入路径都必须经过 `_resolve_write_request()` 并返回同样的变更级 `rule_key`（没有第二条写入入口）。python-miio 在 DEBUG 级别会打印原始请求/响应帧（miIO.info 响应会回显 token），本插件在每次设备操作期间把 `miio` logger 临时提到 INFO 并在结束后恢复，避免 Hermes `--verbose` 日志泄露 token/原始响应。本插件为非官方项目，与小米公司无关。


### 权限、审计与可靠性

- **能力权限模型**：不向 Hermes 申请任何宿主 capability（只用公开的 `ctx.register_tool` / `ctx.register_hook`）。每个工具归属一个 scope：`read`（`xiaomi_devices` / `xiaomi_get_props` / `xiaomi_device_info`）或 `write`（`xiaomi_set_props`）；`xiaomi_permissions` 默认 `read,write`，设为 `read` 即只读模式，未知 scope 直接拒绝。
- **细粒度授权**：`xiaomi_allowed_devices` 可把列出/读取/写入/审批 hook 全部限制在精确名称或 did 白名单内；写入仍需逐次变更审批（`rule_key` 覆盖 did + siid:piid + value）。
- **工具调用幂等性**：`xiaomi_set_props` 支持可选 `idempotency_key`（≤128 字符）；同 key 同参数在 10 分钟内重复调用直接返回原结果（`idempotent_replay: true`），不会再次写入设备，审批 hook 对已缓存的重复调用也不再重复询问；同 key 换参数会被拒绝。
- **超时与失败恢复**：`xiaomi_timeout_seconds`（1–30 秒，默认 4）控制局域网超时。读取/info 允许重试一次；**写入绝不盲目重发**——UDP 超时会返回 `outcome_unknown: true` 并提示先用 `xiaomi_get_props` 回读再决定是否重试。
- **执行审计**：`xiaomi_audit_log` 默认开启，每次工具调用与审批决定以 JSONL 追加到插件数据目录 `audit.jsonl`（0600，1MB 轮转）：工具、动作类别、目标 did、结果、耗时，以及写入值/idempotency key 的**哈希**——token 与原始值永不入日志。
- **敏感操作审批**：`xiaomi_set_props` 始终经 `pre_tool_call` hook 升级到 Hermes 审批门控；handler 或权限模型会拒绝的调用在审批前直接 block。

## Project files

- [CHANGELOG.md](CHANGELOG.md) — release history.
- [SECURITY.md](SECURITY.md) — how to report a vulnerability privately.
- [RELEASING.md](RELEASING.md) — release checklist and the official catalog pin decision rule.

## License

Apache-2.0 — see [LICENSE](LICENSE).
