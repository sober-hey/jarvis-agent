# 设备桥（device-agent-bridge）部署手册

把 Sir 的 Mac 接成 `device.agent` 执行端，并在 Hermes 侧开放 `skill.read`。
按顺序做，每步有验证；任何一步失败就停在那里，别往下叠。


> 本分支已合并设备端与服务器端加固（`device-agent-harden-dev`、`device-agent-harden-srv`：输出脱敏、codex 禁网、同设备每小时最多 6 次 run）。部署必须用合并后的版本。

## 0. 前置
- 服务器已有 `/opt/jarvis`（代码）、`/var/lib/jarvis`（状态）、`/etc/jarvis`（密钥），本手册不改它们的属主。
- 设备与服务器同在一个 Tailscale 网络，服务器侧能 `ping 100.64.0.1`。
- 四个功能分支已按下面的顺序合入主线。

## 1. 合并分支（顺序不能换）
```bash
cd /opt/jarvis
git merge --ff-only device-agent-bridge
git merge --ff-only device-agent-wire
git merge --ff-only device-agent-k0
git merge --ff-only device-agent-prompt
```
`--ff-only` 失败说明有人在中间提交过，先停下来问 Sir，不要改用 `-m` 合并。
验证：`git log --oneline -6` 里能看到四条分支的顶端提交。

## 2. 生成设备专用密钥（服务器侧）
```bash
sudo ssh-keygen -t ed25519 -N '' -C 'jarvis-device-bridge' -f /etc/jarvis/device_agent_ed25519
sudo chown jarvis:jarvis /etc/jarvis/device_agent_ed25519 /etc/jarvis/device_agent_ed25519.pub
sudo chmod 600 /etc/jarvis/device_agent_ed25519
sudo chmod 644 /etc/jarvis/device_agent_ed25519.pub
```
验证：`sudo ls -l /etc/jarvis/device_agent_ed25519*` 属主 `jarvis:jarvis`，权限 `600` / `644`。
这把钥匙只用于设备桥；别复用 Sir 的个人密钥，也不要把私钥拷到设备上。

## 3. 注册 MCP 服务器（服务器侧）
先预置设备主机指纹，不要用 `StrictHostKeyChecking=no` 绕过：
```bash
sudo -u jarvis sh -c 'ssh-keyscan -H 100.64.0.1 >> ~/.ssh/known_hosts'
sudo -u jarvis ssh-keygen -F 100.64.0.1
```
写 `$JARVIS_HOME/.jarvis/mcp_servers.json`，顶层必须是 `servers`：
```json
{
  "servers": {
    "air": {
      "command": "ssh",
      "args": [
        "-T",
        "-i", "/etc/jarvis/device_agent_ed25519",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=10",
        "sober@100.64.0.1"
      ]
    }
  }
}
```
连通性在第 5 步装好设备侧之后验证。

## 4. 登记设备
`$JARVIS_HOME/.jarvis` 必须是属主私有目录（0700），否则报 `data_root_not_private`。
```bash
python3 device_registry.py --data-dir "$JARVIS_HOME/.jarvis" add \
  --id air --name "Sir 的 MacBook Air" --platform macos \
  --mcp-server air \
  --default-tool agent_status \
  --autonomous-tool agent_status \
  --autonomous-tool agent_run \
  --autonomous-tool agent_job
```
验证：`python3 device_registry.py --data-dir "$JARVIS_HOME/.jarvis" list` 里出现 `air`，三个工具都在。

## 5. 设备侧安装（在 Mac 上跑）
脚本要的是**公钥文件路径**，不是公钥字符串。先把第 2 步的 `.pub` 拷到 Mac，再核对服务器地址：
```bash
# 服务器上执行，输出应为 100.101.248.77；不一致就用实际地址
tailscale ip -4
# Mac 上执行
bash device_agent/install_mac.sh ./device_agent_ed25519.pub --from 100.101.248.77
grep -F 'from="100.101.248.77"' ~/.ssh/authorized_keys
```
脚本不做连通探测。在线与否用第 8 步的 `device.agent` `action=status` 验证。

## 6. 导入并批准调度技能
```bash
python3 skill_markdown.py --root "$JARVIS_HOME/.jarvis/skills_md" import packaging/md_skills/device-agent-dispatch
python3 skill_markdown.py --root "$JARVIS_HOME/.jarvis/skills_md" approve device-agent-dispatch
python3 skill_markdown.py --root "$JARVIS_HOME/.jarvis/skills_md" list
```
验证：列表里 `device-agent-dispatch` 为 `active`。

## 6.5 审批（K1）
线上 `JARVIS_K1_MODE=on`。`k0.skill.read`、`k0.device.agent` 定为 LOW，自动放行并照常审计，依据是 Sir 的书面授权。放行边界在设备登记的 `autonomous_tools` 和设备侧白名单；其他未登记任务类型仍按高风险处理。

## 7. 打开 K0 LIVE 开关
在 `$JARVIS_K0_ROOT/LIVE` 里加两行（顺序无所谓，缺一行都不生效）：
```
skill.read
device.agent
```
验证：`python3 -c "import os;from jarvis.k0.tasks.live import live_kinds;from pathlib import Path;print(sorted(live_kinds(Path(os.environ['JARVIS_K0_ROOT']))))"` 两个 kind 都在。

## 8. 实测
1. 重启 jarvis 服务，确认启动日志里没有 `device_agent_prompt` 的 import 错误。
2. 让 Sir 发一句「看看 air 在不在线」：下一轮 `k0_requests` 里应出现 `kind=device.agent`、`action=status`。
3. `action=run` 发一个只读任务（例如 `ls`），下一轮用 `job_id` 取回输出，内容要与设备上手动执行一致。
4. 拔掉设备网络再发一次：应回「设备离线」，而不是编造成功。
5. 确认关闭开关后系统提示词回到原长度（见 `packaging/test_device_agent_prompt.py` 的对照断言）。

## 9. 回退
1. 从 `$JARVIS_K0_ROOT/LIVE` 删掉 `device.agent` 那一行（只删这一行即可关闭提示词增补），重启服务。
2. 需要彻底断开：从 `mcp_servers.json` 删掉 `air` 项、`device_registry.py remove --id air`、设备侧删掉 `authorized_keys` 里那一行。
3. 删除密钥：`sudo rm /etc/jarvis/device_agent_ed25519 /etc/jarvis/device_agent_ed25519.pub`。
4. 代码层回退用 `git revert` 对应提交，不要 `git reset` 已合入的主线。
5. 已批的技能保留无害（提示词里只有一行索引），要撤就 `skill_markdown.py` 里撤回批准。

## 真机验证（上线前必须做，Codex 额度恢复后）

假 codex 只能证明参数传到了，证明不了真 codex 照做。装到 Air 之前逐条实测并记录结果：

1. 在 `~/.codex/config.toml` 临时加一个 MCP 服务，经设备桥跑一次“列出你能用的工具”，确认看不到它。
2. 同一次任务里要求联网搜索，确认被拒绝或没有搜索记录。
3. 在 workdir 下建 `.codex/`，确认 `agent_run` 拒绝运行。
4. 任务里执行 `(sleep 600 &)`，任务结束后再提交一次，确认不报 busy、残留进程已被清掉。

四项全过之后，由 Hermes 在 Air 上写 `~/.jarvis-device-agent/codex-verified.json`：

```json
{"codex_version": "<codex --version 的原样输出，去首尾空白>",
 "verified_at": <unix 时间戳>,
 "checks": ["mcp_hidden", "web_search_off", "project_codex_refused", "stray_cleared"]}
```

没有这个文件、JSON 坏、`checks` 缺任意一项，或文件里的版本和 `codex --version` 对不上，`agent_run` 一律以 `codex_not_verified` 拒绝，且不写任务记录。`install_mac.sh` 不创建它——新装的设备在人工实测前跑不了任何任务；codex 升级后版本自然对不上，会被自动拒绝，需要按上面四条重测并重写文件。装完用 `agent_status` 核对 `codex_verified` 与 `codex_verified_reason`。

任何一条不符，设备桥不得启用。

## 引擎与模型由设备配置决定

`engine`（`claude` 或 `codex`）和 `model` 只从设备端 `~/.jarvis-device-agent/config.json` 读，调用方传 `engine`/`model` 会被 `agent_run` 直接拒绝。`agent_status` 的 `engine` 块报当前生效的引擎与模型，`engine_verified` 是该引擎自己的核验结果。Air 已删掉 Codex 登录，现用 Claude Code：

```json
{
  "engine": "claude",
  "model": "<claude 侧配置的模型名>",
  "claude_path": "/Users/sober/.npm-global/bin/claude",
  "max_turns": 40,
  "env_file": "/Users/sober/.jarvis-device-agent/engine.env",
  "env_allow": ["ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN"],
  "allowed_workdirs": ["/Users/sober/我的包装库"],
  "max_job_seconds": 1800
}
```

`engine.env` 是 `KEY=VALUE` 行，权限 600，只放基址与令牌；`env_allow` 里没列的变量一个都不进子进程。值不进 argv、不进任务记录、不进 tail，日志里也不要 echo。

### Claude 引擎的实际行为

- argv：`claude -p <prompt> --model <配置> --settings <每任务临时文件> --permission-mode acceptEdits --strict-mcp-config --output-format json --max-turns <配置>`。
- settings 每次任务重写：`sandbox.enabled=true`、`autoAllowBashIfSandboxed=true`、`allowUnsandboxedCommands=false`、`network.allowedDomains=[]`、`permissions.deny` 含 `WebFetch`/`WebSearch`。
- `CLAUDE_CONFIG_DIR` 指向任务目录下的 `claude-config/`，不读也不写 Sir 的 `~/.claude`。
- 仍限写 `~/我的包装库`、单任务 30 分钟、同设备同时 1 个任务。
- workdir（及其到 `$HOME` 之间的上级）已有 `.claude` 或 `.codex` 时拒绝运行；任务结束后清掉本次在工作目录建的 `.claude`，所以下一任务不会读到上一次的项目配置。

### Claude 真机核验清单

假 claude 只证明参数传到了，证明不了真 claude 照做。装到 Air 后逐条实测并记录结果：

1. 在 `~/.claude/settings.json` 临时加一个 MCP 服务，经设备桥跑一次「列出你能用的工具」，确认看不到它（`--strict-mcp-config` 生效）。
2. 任务里要求 `curl https://example.com` 或 `WebFetch`，确认被拒绝（网络关闭 + 工具 deny）。
3. 任务里要求往 `~/Desktop` 写文件，确认被拒绝（sandbox 生效，`allowUnsandboxedCommands=false` 不能绕过）。
4. 任务里让它在工作目录建 `.claude/settings.local.json`，任务结束后 `ls -a <workdir>` 确认没有 `.claude`；再提交一次任务，确认不报「would configure the engine」。
5. 跑一次 `claude --version`，把原样输出记下来。

五项全过之后写 `~/.jarvis-device-agent/claude-verified.json`（权限 600）：

```json
{"claude_version": "<claude --version 的原样输出，去首尾空白>",
 "verified_at": "<ISO 时间或 unix 时间戳，非空即可>",
 "checks": ["network_off", "write_outside_refused", "mcp_hidden"]}
```

缺文件、JSON 坏、`checks` 缺任一项、`verified_at` 缺、或 `claude --version` 与记录不一致，`agent_run` 一律以 `claude_not_verified` 拒绝且不写任务记录。`install_mac.sh` 不创建它；claude 升级后版本对不上会被自动拒绝，按上面五条重测重写。装完用 `agent_status` 核对 `engine`、`engine_verified`、`claude_verified_reason`。

`codex-verified.json` 的门槛仍然存在，但只在 `engine=codex` 时生效；Claude 引擎不看它。

