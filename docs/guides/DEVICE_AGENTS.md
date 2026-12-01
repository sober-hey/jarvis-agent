# 让 JARVIS 指挥你设备上现成的 agent

> 依据：`docs/planning/CAPABILITY_ABSORPTION_PRINCIPLES.md` 4.5 节（服务器优先部署）与能力清单规则。
> 一句话：**JARVIS 的大脑在服务器上，干活的手在你自己的设备上**。设备上不另装 JARVIS 的执行程序，
> 只把它已经有的 agent（Codex / [CC] / Hermes，或任何提供 MCP 服务的程序）接过来。

## 1. 它是怎么工作的

```
Sir 说话 ──▶ 服务器上的 JARVIS（思考、记忆、审批）
                  │  device_run / capability_install（工具调用）
                  ▼
          mcp_servers.json 里配置的 MCP 服务
                  │  stdio JSON-RPC（本机权限）
                  ▼
          设备上现成的 agent 去真正执行
```

三点必须记住：

1. **JARVIS 不拼 shell 命令、不自己起进程**。它只做一次 `call_tool`，剩下的事交给设备上的 agent。
2. **设备 agent 拥有本机权限**。JARVIS 只是调用者，不是沙箱；设备上能做什么，取决于你给它配了什么。
3. **状态台账只记配置事实**。`devices.json` 里写着「这台设备装了某某能力」，不等于它现在能跑；
   要看 `verified_at`，空的就表示**还没验证过**。

## 2. 一次性配置

### 2.1 在设备上确认 agent 能作为 MCP 服务被调用

先用设备自己的方式确认这个 agent 支持 MCP（stdio）模式，并记下**确切的启动命令**。各家命令不同，
本仓库不替你猜；请以该 agent 官方文档为准。

### 2.2 把服务写进 `mcp_servers.json`

文件位置：`<数据根>/mcp_servers.json`（默认 `~/.jarvis/mcp_servers.json`），权限 0600。
结构如下（`command` / `args` 换成你设备上实际的启动方式）：

```json
{
  "servers": {
    "mac-codex": {
      "command": "/绝对路径/到/该 agent 的可执行文件",
      "args": ["--mcp", "--stdio"],
      "env": {}
    }
  }
}
```

注意：`env` 里的值会被登记为敏感值，日志与工具输出里会自动打码；**不要把密钥写进 `args`**。

### 2.3 登记这台设备

```sh
python3 packaging/device_registry.py --data-dir ~/.jarvis add \
  --id mac --name "Sir 的 Mac" --platform macos \
  --mcp-server mac-codex --default-tool <该服务里执行任务的工具名> \
  --instruction-field <该工具接收任务的参数名>
```

- `--mcp-server` 必须与 2.2 里的键名一致；留空则该设备只能被列出、不能被执行（返回 `device_not_configured`）。
- `--default-tool` / `--instruction-field` 决定 `device_run` 把自然语言任务塞进哪个参数。

### 2.4 验证

```sh
python3 packaging/device_registry.py --data-dir ~/.jarvis list
python3 packaging/device_registry.py --data-dir ~/.jarvis show mac
```

然后用 JARVIS 自己的工具试一次（只读，不改任何东西）：

```
device_list
```

看到 `status_proves_reachable: false` 是**正常的**——那是台账的事实，不是探活结果。真正的探活发生在
`device_run` 里：连不上会返回 `device_unreachable`，并把台账状态标成 `unreachable`，**不会重发那次调用**。

## 3. 能力清单：重活装到设备上，不装服务器

清单在 `packaging/capability_catalog.py`（内置条目）与 `<数据根>/capability_catalog.json`（覆盖，只能收紧不能放宽）。

| 能力 | 干什么 | 授权 | 许可 | 为什么不在服务器 |
|---|---|---|---|---|
| `real-esrgan` | 图片变清晰 | L2.5（清单内自动装） | ✅ BSD | 要显卡/大内存，按需加载 |
| `lama` | 擦掉图里的东西并补全 | L2.5 | ✅ Apache-2.0 | 同上 |
| `locate-anything` | 看图找东西、指出位置 | **L3（必须你批准）** | ⚠️ 仅研究/非营利 | 约 4–6 GB 内存，且许可受限 |
| `open-design` | 做幻灯片/海报/网页 | **L3** | ⚠️ 插件模板另核 | 体量大，需隔离目录 |

规则：

- **L2.5**：`capability_install` 直接交给设备 agent 装，装完记为**未验证**，你按返回里的 `verify_required`
  跑一遍命令，才算真的可用。
- **L3 / 清单外**：`capability_install` **什么都不做**，返回 `awaiting_owner_approval`，并附一段
  `notify.outreach_fields`（字段与 `outreach.enqueue_intent` 一一对应）。你批准后再调一次才执行。
- 清单外的能力**永远不会**因为覆盖文件而变成 L2.5；覆盖只能收紧。

```sh
python3 packaging/capability_catalog.py --data-dir ~/.jarvis list
python3 packaging/capability_catalog.py --data-dir ~/.jarvis show locate-anything
python3 packaging/capability_catalog.py --data-dir ~/.jarvis plan locate-anything --device mac
```

`plan` 只打印步骤，**不执行**。

## 4. 审批与失败

- `device_run` / `capability_install` 属于执行类工具，和本机命令一样要过执行前审批门（见 `RUN.md` 第 11 节），
  审批记录里的 `executor` 是 `device:mac`，与本地动作分开记。
- 失败分类沿用全局三分类：拒绝（`device_not_configured` / `device_not_found` / `device_platform_mismatch` /
  `device_tool_invalid`）、失败（`device_call_failed`）、**结果未知**（`device_outcome_unknown`）。
  未知的一律不重发——设备那边可能已经动手了。

## 5. 现在还没做到的（别当成已有）

- 本仓库沙盒里**没有** Codex / [CC] / Hermes，**真实设备调用路径未验证**；测试全部对着假桥跑。
- 设备 agent 的启动命令因版本而异，本文只给结构，不给具体参数。
- `notify` 建议目前只是返回值里的结构化字段，**还没有**真正排队成外联消息（下一步接线）。
- 能力清单里的安装步骤是给设备 agent 的指令，**未在本仓库验证过**；许可受限项由 Sir 判断是否接受。
