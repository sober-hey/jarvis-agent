# K0 设备指令协议（服务器 ↔ Sir 的设备）

版本：`k0.device.v1`　状态：**shadow**（服务器侧已实现并入账；设备侧尚未开通）

本文只定义服务器侧已经实现、并且有测试守着的部分。设备端（Mac）由 Hermes 实现，
不在本仓库里；这里写清它必须遵守的线格式与语义，好让设备端照着写、服务器端照着验。

> 思考模型读不到本文件。它在提示里看到的唯一请求契约（sandbox.exec / workspace.write /
> web.fetch / device.command 的必填、可选参数与最小示例）由
> `src/jarvis/k0/tasks/contract.py` 生成，拒绝回执也引用同一张表。改参数时先改那张表，
> 测试 `packaging/test_mind_governance.py` 会核对它与各 handler 的 `PARAM_KEYS` 一致。

## 1. 范围

- 服务器 → 设备：一条**信封**（envelope），经现有 iMessage 中继下发。
- 设备 → 服务器：一条**回执**（receipt），同样经中继回到服务器，落成 `device.receipt` 任务。
- 服务器不直接连接设备，设备不主动拉取指令。中继是唯一通道。

## 2. 信封格式

信封由 `src/jarvis/k0/tasks/handlers/device_command.py::build_envelope` 生成，
落在任务私有目录的 `envelope.json`，同时整行写入设备账本（`device_commands` 表）。

```json
{
  "protocol": "k0.device.v1",
  "envelope_id": "env-<24 位十六进制>",
  "job_id": "k0t-<...>",
  "device_id": "mac.sir.1",
  "command": "notify",
  "params": {"title": "来自 JARVIS", "body": "…"},
  "effects": ["device.ui.notify"],
  "release": "shadow",
  "origin": {"actor": "jarvis.self", "session_id": "…", "turn_id": "…", "round_index": 3},
  "issued_ms": 1793000000000,
  "deadline_ms": 1793000300000,
  "ttl_s": 300,
  "canonical_sha256": "<64 位十六进制>"
}
```

字段语义：

| 字段 | 说明 |
| --- | --- |
| `protocol` | 固定 `k0.device.v1`。设备见到别的值必须拒收，不得"猜"兼容。 |
| `envelope_id` | 由 `job_id + device_id + command + params` 的规范 JSON 算出，同一条指令重复下发得到同一个 id。设备用它做去重。 |
| `job_id` | K0 任务 id，回执要靠它回到账本。 |
| `command` / `params` | 见第 3 节白名单。服务器已校验，设备仍需再校验一次（不信任网络）。 |
| `effects` | 这条指令会碰到的能力面，给审计与设备端提示用。 |
| `release` | `shadow` 时信封**根本不会下发**，只留在服务器上；`active` 才经中继发出。 |
| `origin` | 谁发起的。`actor` 决定谁能撤销（第 6 节）。 |
| `issued_ms` / `deadline_ms` / `ttl_s` | 绝对时间，毫秒。设备只能在这个窗口内执行。 |
| `canonical_sha256` | 对 `job_id/device_id/command/params/deadline_ms` 的规范 JSON 摘要；设备可复核，服务器回执时也用它核对。 |

`ttl_s` 取值 1–3600，缺省 300；超出范围整条任务在提交时就被拒绝（`invalid_ttl`）。

## 3. 指令白名单

`command` 只允许下表里的名字，`params` 只允许表里列出的键——多一个少一个都拒。
校验码见同文件的 `validate()`。

| command | params | 限制 | effects |
| --- | --- | --- | --- |
| `clipboard.read` | （无） | — | `device.data.read` |
| `clipboard.write` | `text` | 非空、≤64 KiB、无 NUL | `device.data.write` |
| `notify` | `title`、`body` | title ≤128 字符，body ≤512 字符 | `device.ui.notify` |
| `open_url` | `url` | ≤2048 字符，必须 `http://` 或 `https://` | `device.ui.open` |
| `screenshot` | `display` | 整数 0–4 | `device.data.read` |
| `app.activate` | `bundle_id` | `[A-Za-z0-9][A-Za-z0-9._-]{2,127}` | `device.app.focus` |
| `volume.set` | `level` | 整数 0–100 | `device.settings.write` |

任务级参数（信封外面那层）：`device_id`（`[a-z0-9][a-z0-9._-]{2,63}`）、`command`、
`params`（≤16 键）、`ttl_s`、`note`（≤512 字符）。其他键一律 `unknown_param`。

白名单是**封闭**的：要加指令，先改代码、改本文件、补测试，再重新开放。设备端不许
凭信封内容自行扩展可执行的动作。

## 4. 回执

设备经中继回一条 `device.receipt` 任务，参数为：

```json
{"envelope_id": "env-...", "state": "receipted", "detail": {"ok": true}, "note": "可选"}
```

- `state` ∈ `delivered` / `receipted` / `failed` / `expired` / `revoked` / `canceled`。
- `detail` 是对象，≤16 键，内容自由，但不许塞凭据。
- 服务器不接受无状态机的回执，迁移规则（`device_receipt.py::_transition_allowed`）：

```
queued    → delivered | revoked | canceled | expired | failed
delivered → receipted | failed | expired | revoked | canceled
终态（receipted/failed/expired/revoked/canceled）→ 不再接受任何事件
```

- 越级迁移一律 `invalid_transition`；对终态再发任何回执一律 `envelope_terminal`。
- `envelope_id` 必须是账本里有的、格式为 `env-` + 24 位十六进制；否则 `envelope_unknown` /
  `invalid_envelope_id`。
- 回执会落盘到任务私有目录 `receipts/<envelope_id>.<state>.json`，同时追加到
  `device_command_events`（该表有触发器禁止 UPDATE 与 DELETE）。

## 5. 超时

- 到期时间以**服务器时间**为准：`deadline_ms = issued_ms + ttl_s * 1000`。
- 迟到的 `delivered` / `receipted` 被拒（`envelope_expired`）——过了期就不算送达。
- 过早的 `expired` 也被拒（`not_expired`）——设备不能提前给自己判超时。
- 真超时之后，服务器用 `expired` 收尾；不确定是否执行过的指令**不自动重放**，由人看账本决定。

## 6. 谁能撤销

- `revoked` 只接受服务器侧 actor：`origin.actor` 为空或以 `device:` 开头的回执一律
  `revocation_not_authorized`。设备收到了指令，不能自己把自己从指令里放出来。
- 服务器侧（Sir / Hermes / `jarvis.self`）可以随时撤销 `queued` 或 `delivered` 的信封。
- 撤销和取消都是终态，之后不会再被任何回执改动。

## 7. shadow 与正式

- 新任务类型默认 `release=shadow`：信封只写服务器私有目录，**不经中继发出**，
  结果里 `delivery` 为 `suppressed_shadow`。这样影子任务不可能让 Sir 的 Mac 做事。
- 只有 Hermes 复审通过、把 kind 提升为 `active` 之后，`device.command` 才会调中继；
  这时若中继不可用，任务以 `relay_unavailable` 拒绝或以 `delivery_failed` 失败（带 `effect_applied=True`），
  不会静默降级成"当作已发送"。

## 8. 设备端红线

设备端（Hermes 在 Mac 上实现）至少要做到：

1. 非 `k0.device.v1` 的信封拒收并回 `failed`，不要尝试兼容旧格式。
2. `command` / `params` 按第 3 节独立校验一遍，超出白名单的动作不执行。
3. 过期信封（`now > deadline_ms`）不执行，回 `expired`。
4. 同一 `envelope_id` 只执行一次；重复收到就再回一次同样的终态，不重复做动作。
5. 执行完回 `receipted`（带 `detail`），失败回 `failed`，不要留"不知道成没成"的状态。
6. 不回 `revoked` ——撤销权在服务器。

## 9. 当前状态

- 服务器侧：`device.command` / `device.receipt` 两个 kind 已实现、有 17 项正负控测试
  （`tests/k0/test_k0_tasks_device.py`），默认仍为 shadow。
- 设备侧：未实现（按任务分工归 Hermes）。本文即是设备侧的验收依据。
