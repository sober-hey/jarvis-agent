# 网页语音上线 Runbook（voice-deploy）

2026-10-31 · 分支 `voice-deploy` · 仓库 `jarvis-srv:/srv/jarvis-k0-scratch.git`

本文件只讲**怎么把已经合好、测过的 `voice-deploy` 部署到这台 ECS**。代码在 Mac 侧
的独立工作树 `/Volumes/扩展硬盘/hermes/.hermes/cache/scratch/wt-voice-deploy`，
线上 `/opt/jarvis` 本次准备期间**未被改动**（HEAD 仍是 `4b39ef9e`，工作树干净）。

---

## 0. 一句话状态

| 项 | 值 |
|---|---|
| 合入基线 | `origin/prod-main-1031`（= 线上 `4b39ef9e`） |
| 被合分支 | `origin/voice-web`（`d7851f79`，未改写历史） |
| 分叉点 | `04d9aa3e` |
| 合并提交 | `87966e6c`（`git merge --no-ff origin/voice-web`，真合并提交，非 rebase） |
| 分支尖端 | `origin/voice-deploy`（`87966e6c` 之后又有时序上更晚的测试/文档提交；部署就取该分支尖端，具体号见 `git log -1 --format=%h origin/voice-deploy`） |
| 冲突文件 | 只有 `packaging/chat_entry.py`（详见 §2） |
| 服务器测试 | 全部通过（详见 §3） |
| 新依赖 | **无**。Piper / SenseVoice / ffmpeg / 火山 key 服务器全部已就位（详见 §4） |
| systemd 改动 | **不需要** |
| nginx 改动 | **不需要** |
| 需重启的服务 | **`jarvis-web`**（必须）；`jarvis-daemon` 建议一并重启（见 §5.4） |
| 代码回退 | `git -C /opt/jarvis reset --hard 4b39ef9e` + 重启 `jarvis-web`（见 §7） |

---

## 1. 这次上线到底改了什么

`voice-deploy` = 线上 `prod-main-1031` + `voice-web` 两个来源，合起来是一次
「加上网页语音」的净增量（相对 `04d9aa3e` 的完整差异见
`git diff --stat 04d9aa3e voice-deploy`）：

- **新增** `packaging/voice_web.py`（HTTP 适配层：整段单音色判定、TTS 缓存/限流、
  ASR 解码沙箱）
- **新增** `packaging/test_voice_web.py`、`voice/tests/test_web_voice_endpoints.py`、
  `docs/reports/VOICE_WEB_CONTRACT.md`（前后端契约）
- **修改** `packaging/web_server.py`：新增 `POST /api/voice/asr`、`POST /api/voice/tts`
  两个路由（同源/同 Host 校验、10 次/60 秒限流、5 MiB 请求上限、单飞并发 2）
- **修改** `packaging/chat_entry.py`：见 §2（两条提示词规则）
- **修改** `packaging/integration_registry.py`：登记 `voice_web`（UI 类，依赖
  `voice_dashscope/voice_piper/voice_sensevoice/voice_speaker/voice_volcengine`）
- `prod-main-1031` 侧的 device-control 自研合入（`device_actions.py`、`tool_router.py`、
  `capabilities.py` 等）本来就在线上，本次不新增行为，只跟着合并树一起被复验。

**没有前端改动**：`apps/web/` 一行没动。这次上线只提供后端两个接口，HUD 上的麦克风
按钮（录音 → `/api/voice/asr` → 文本喂给 `/api/chat` → 回复喂 `/api/voice/tts`）
是**另一件活**，见 §8。

---

## 2. 唯一冲突：`packaging/chat_entry.py`（两条提示词规则抢同一个插入点）

两边都在 `_chat_turn()` 里「当前时间」那段之后追加 `system_content`：

| 来源 | 追加内容 | 作用范围 |
|---|---|---|
| **线上热修** `4b39ef9e` | 回复语言跟着 Sir 这条消息的**主体语言**走（中文问就中文答） | 所有通道 |
| **voice-web** | 用英文/中英混说时，英文正文后另起一行以「【中文】」给中文意思（只作字幕、不朗读） | 仅 `source_channel in {web, voice}` |

**处理**：两条都保留，顺序是「先语言规则，后字幕格式规则」——先由语言规则决定这轮
用不用英文，再由字幕规则决定英文该长什么样。语音/网页之外的范围保持原样：
字幕规则外面仍是 `if source_channel in {"web", "voice"}`，`email`/`imessage` 拿不到它。

```python
# 1) 语言跟随（线上热修，所有通道）
system_content += "\n回复语言跟着 Sir 这条消息的主体语言走：……"
# 2) 【中文】字幕行（voice-web，只有 web/voice 通道）
if source_channel in {"web", "voice"}:
    system_content += "\n用英文回答或中英混说时，英文正文之后另起一行，以“【中文】”开头，……"
```

相对两边的差异都只有「多出来的一小段」，没有别的改动被吃掉：

- `git diff origin/prod-main-1031 -- packaging/chat_entry.py` → 只有【中文】那一段
- `git diff origin/voice-web -- packaging/chat_entry.py` → 只有语言那段

`packaging/integration_registry.py` 两边也改了同一个文件，但落点相距很远（`voice_web`
在 `~2249` 一带、`device_actions` 在 `~1038`），git 自动合并成功，人工复核了字母序与
依赖项都已就位（`test_integration_registry` / `test_integration_contract` 全绿）。

**新增回归测试**（`packaging/test_chat_entry.py`，本次合并时补的，专防这次冲突被合错）：

- `test_language_rule_precedes_subtitle_rule_for_web_and_voice`：web 与 voice 两个通道
  的 system prompt 里**两条规则都在**，且语言规则的下标在字幕规则之前；
- `test_subtitle_rule_never_reaches_email_or_imessage`：email/imessage 有语言规则、
  **没有**字幕规则（范围没被放大）。

---

## 3. 服务器上的测试结果

只在服务器跑（`srvtest.sh`：干净检出 + 打补丁 + 独立 venv + 系统级超时），Mac 本地不跑 pytest。
每一批跑完都已清理 `/var/tmp/ct-*` 与 `systemctl reset-failed`。

| 批次 | 文件 | 结果 |
|---|---|---|
| 1 | `packaging/test_voice_web.py`、`voice/tests/test_web_voice_endpoints.py`、`packaging/test_web_server.py`、`packaging/test_local_time_freshness.py` | **96 passed, 6 subtests passed** |
| 2 | `packaging/test_integration_registry.py`、`packaging/test_integration_contract.py`、`packaging/test_capability_catalog.py` | **73 passed, 356 subtests passed** |
| 3 | `packaging/test_device_actions_routing.py`、`packaging/test_evidence_time_poison.py`、`packaging/test_sql_bounded.py`、`packaging/test_sql_bounded_write.py`、`packaging/test_inner_loop.py` | **112 passed, 31 subtests passed** |
| 4 | `packaging/test_chat_entry.py -k 'language_rule or subtitle_rule'`（新加的两条） | **2 passed, 4 subtests passed** |
| 5 | `packaging/test_chat_entry.py`（整文件回归，热修没被合并弄坏） | **54 passed, 23 subtests passed**（628 s） |

合计 **337 passed / 420 subtests passed，0 failed、0 error、0 skipped**（五批都是
`pytest-exit=0`）。第 3 批挑的是 `git diff --stat 04d9aa3e origin/prod-main-1031` 里
device-control 自研新增/改动的测试文件（`test_device_actions_routing.py`、
`test_evidence_time_poison.py` 新增，`test_sql_bounded.py`、`test_sql_bounded_write.py`、
`test_inner_loop.py` 改动）。

没有 skip 任何既有测试，也没有改测试去迁就实现。

---

## 4. 依赖就位核对（服务器实测，2026-10-31）

只用 `os.path.exists` / `stat` / `import` 探针**脚本**查存在性与权限，脚本已删除；
**没有打开或打印任何密钥文件内容**。探测用的是 `jarvis-web` 自己的运行身份与解释器
（`User=jarvis`，`HOME=/var/lib/jarvis`，`/opt/jarvis/packaging/runtime/engine-venv/bin/python3`），
所以下面 `~/.jarvis/...` 实际解析到 `/var/lib/jarvis/.jarvis/...`。

| 依赖 | 期望位置 | 实测 |
|---|---|---|
| **ffmpeg**（ASR 解码必经） | `PATH` 或 `/usr/local/bin/ffmpeg` | ✅ `/usr/local/bin/ffmpeg`，`ffmpeg version 7.0.2-static` |
| **Piper venv**（英文 TTS） | `~/.jarvis/piper-venv/bin/python3` | ✅ 存在，Python 3.12.15，`import piper, numpy` 通过 |
| **Piper 模型** | `~/.jarvis/models/piper/jarvis-high.onnx` | ✅ 114,199,108 B，`0644 jarvis`；`jarvis-high.onnx.json` 也在 |
| **SenseVoice 模型** | `~/.jarvis/models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17/` | ✅ `model.int8.onnx` + `tokens.txt` 都在 |
| **sherpa_onnx**（本地 ASR 回退） | `jarvis-web` 的 engine-venv | ✅ `import sherpa_onnx, numpy` 通过（engine-venv Python 3.14.9） |
| **火山 TTS key** | `~/.jarvis/volcengine.key` | ✅ 存在，`0600`，owner `jarvis`，非符号链接，大小 37 B（只看元数据） |
| `VOLCENGINE_API_KEY` 环境变量 | — | 未设置（走 key 文件，符合预期） |
| **`voice/voice_config.json`（线上已部署那份）** | `/opt/jarvis/voice/voice_config.json` | ✅ `asr_fallback='sensevoice'`、`asr_affect='off'`、`english_voice.engine='piper'` |
| 磁盘 | — | ✅ 48.4 GiB 可用 |

**结论：不需要装任何东西、不需要重建 venv。** `packaging/voice_web.py` 只 import 标准库
（`asyncio/hashlib/logging/os/re/subprocess/sys/tempfile/threading/time/collections/dataclasses/typing`
+ 子进程里的 `resource`），语音 SDK 全是懒加载（第一次请求才 `import voice_volcengine` 等）。
所以本次**不触发** `scripts/deploy_server.sh` 的「依赖有变 → 重建两套 Python 环境」分支。

---

## 5. 部署步骤（在服务器上，root）

前置：`voice-deploy` 已推到 `/srv/jarvis-k0-scratch.git`；`/opt/jarvis` 工作树干净。

### 5.1 记录回退点

```bash
cd /opt/jarvis
git rev-parse HEAD                 # 期望 4b39ef9e（记下来）
git status --porcelain             # 期望空；不空就先人工看是不是线上热修，别直接丢
```

### 5.2 取代码并快进合并

`/opt/jarvis` 的 `origin` 是 `/srv/jarvis.git`（老仓库，没有本次分支），所以**按路径直接
从 scratch 仓取**，不走 origin：

```bash
cd /opt/jarvis
git fetch /srv/jarvis-k0-scratch.git voice-deploy:refs/remotes/k0/voice-deploy
git merge-base --is-ancestor HEAD refs/remotes/k0/voice-deploy && echo FF_OK || echo 不能快进，停下来查
git merge --ff-only refs/remotes/k0/voice-deploy
git rev-parse HEAD                 # 期望 = voice-deploy 的提交号
```

`/opt/jarvis` 当前在 `main` 分支上（`4b39ef9e`），所以这次 ff 会**把 `main` 推到目标提交**——
记住这一点，回退时 `reset --hard` 也是回 `main`。

`--ff-only` 是有意的：`voice-deploy` 就是 `4b39ef9e` 的后代，能快进说明服务器上没人偷偷
改过代码；不能快进就**停下来查**，不要 `-f` 硬上。

### 5.3 不重建环境

不需要 `uv sync`，不需要 `bash scripts/deploy_server.sh --rebuild`。若坚持走
`deploy_server.sh`，它只会重启 `jarvis-daemon`（以及已启用的 `jarvis-voice-gateway`），
**不会**重启 `jarvis-web`，所以第 5.4 步仍然必须手工做。

### 5.4 重启服务

```bash
systemctl restart jarvis-web       # 必须：新路由与新提示词在这进程里
systemctl is-active jarvis-web     # 期望 active
```

`jarvis-daemon` 也 import 同一份 `packaging/chat_entry.py`。它当前进程里已经是线上热修
（语言跟随），本次合并只是**给它多了一个用不到的 `if source_channel in {"web","voice"}` 分支**
（daemon 走 email/imessage，不触发）。为了「内存里的代码 = 磁盘上的代码」，建议顺手
重启，但**不是**上线成功的前提：

```bash
systemctl restart jarvis-daemon && systemctl is-active jarvis-daemon
```

`jarvis-voice-gateway` 保持停用状态（设备 WebSocket 网关，本次不涉及），不要顺手启用。

### 5.5 nginx / systemd

两者**都不需要改**，理由（已实测核对当前配置）：

- nginx `location ^~ /chat/` 已经：`proxy_set_header Host 127.0.0.1:8767`、
  `proxy_set_header Origin http://127.0.0.1:8767`、清空 `Sec-Fetch-Site`、
  `auth_request /__sir_auth` 口令把关 —— 正好满足 `/api/voice/*` 的同源校验
  （`Host` 必须严格等于 `127.0.0.1:8767`，`Origin` 必须是 `http://127.0.0.1:8767`）；
- `client_max_body_size 40m` ≥ ASR 的 5 MiB 上限（`MAX_ASR_BYTES`），不会 413；
- `proxy_read_timeout 3600s` ≥ TTS 单次 120 秒预算；
- `jarvis-web.service` 已在 `/etc/systemd/system/`，`WantedBy=multi-user.target`、`enabled`、
  `Restart=on-failure`，`Environment=HOME=/var/lib/jarvis` 正是 Piper/SenseVoice 模型路径的解析根。

### 5.6 冒烟（不碰密钥、只在服务器本机做）

```bash
# 1) 进程与监听
systemctl is-active jarvis-web
ss -ltnp | grep 8767

# 2) 老路径没坏（chat 页面 + /api/chat 的同源校验仍然生效）
curl -s -o /dev/null -w '%{http_code}\n' -H 'Host: 127.0.0.1:8767' http://127.0.0.1:8767/

# 3) TTS 一次（中文 → 火山思思；响应头能看出引擎）
curl -s -D - -o /tmp/vt.mp3 -X POST \
  -H 'Host: 127.0.0.1:8767' -H 'Origin: http://127.0.0.1:8767' \
  -H 'Content-Type: application/json' \
  --data '{"text":"上线自检，晚上好。"}' http://127.0.0.1:8767/api/voice/tts | grep -i 'x-voice'
ls -l /tmp/vt.mp3   # 期望非空 mp3

# 4) 英文 → Piper（首次会冷启动，最多 60 秒）
curl -s -D - -o /tmp/vt-en.mp3 -X POST \
  -H 'Host: 127.0.0.1:8767' -H 'Origin: http://127.0.0.1:8767' \
  -H 'Content-Type: application/json' \
  --data '{"text":"Good evening, Sir."}' http://127.0.0.1:8767/api/voice/tts | grep -i 'x-voice'

# 5) 日志：能力探针的结论（piper ready / sensevoice ok）
journalctl -u jarvis-web -n 200 --no-pager | grep -E 'voice_web_(piper|asr_local|ffmpeg)'
```

判读：

- `/api/voice/tts` 中文返回 `X-Voice-Engine: volcengine` + `X-Voice-Lang: zh`；
- 英文返回 `X-Voice-Engine: piper` + `X-Voice-Lang: en`（`X-Voice-Engine` 是本次合成用到的
  引擎列表，多段时用逗号连起来；一段回复一个音色，正常只有一个）；若日志是
  `voice_web_piper ... status=missing`，说明 key/model 路径没对上（当前实测是对得上的）；
- `X-Voice-Cache` 第二次同一句应为 `hit`；
- 带 `origin` 外站头或直连 8767 应当 `403 local_origin_required`（这是设计，不是故障）；
- 连续打 10 次以上会 `429 rate_limited`，正常。

ASR 需要真录音，**不在** curl 冒烟里造：前端接上后用一次真实录音验，或临时用一段
服务器上已有的 wav（若没有就别造，避免把假数据当证据）。

---

## 6. 上线后要盯的

- `journalctl -u jarvis-web -f | grep -E 'voice_web|api/voice'`：`voice_web_busy`、
  `voice_web_rate_limited`、`rate_limited`、`decoder_*` 这类 code 的出现频率；
- Piper worker 常驻内存（模型 ~114 MB），单飞并发 2 —— 小机器上盯一下 `free -m`；
- 火山 TTS 是**付费**接口，限流 10 次/60 秒/接口，缓存 TTL 300 s、最多 32 条 / 24 MB；
- 回复里出现「【中文】」行是**预期**（只作字幕，不进 TTS 朗读）。

---

## 7. 回退

代码回退（推荐，最快）：

```bash
cd /opt/jarvis
git rev-parse HEAD                 # 记下当前（新）提交号，便于复现
git reset --hard 4b39ef9e          # 回到上线前线上提交
systemctl restart jarvis-web
systemctl is-active jarvis-web
```

回退后自检：`/api/voice/tts` 应变成 404/未实现，`/` 与 `/api/chat` 正常，`journalctl`
无 import 错误。`jarvis-daemon` 若第 5.4 步重启过，回退后也重启一次。

- 回退**不涉及数据**：本次没有 schema 迁移、没有新表；`SessionDB` 的
  `display_metadata.source_channel` 是 JSON 字段（voice-web 已有测试覆盖），旧代码读到也不解析失败。
- `/var/lib/jarvis`、`/etc/jarvis` 未改；`voice/voice_config.json` 回退后仍是线上原来那份
  （本次没有改它）。
- 若已经 `git merge` 且服务器上有人做了本地改动，先 `git stash` 再 `reset --hard`，
  不要用 `checkout -f` 把别人的东西冲掉。

---

## 8. 未完成 / 已知边界（上线不阻塞，但要记着）

1. **前端没做**：`apps/web/` 无改动，HUD 上没有麦克风按钮，也没有「英文正文 + 【中文】字幕」
   的渲染。后端两个接口上线后，用 `docs/reports/VOICE_WEB_CONTRACT.md` 的契约接前端
   （同源 `fetch`、`Content-Type: application/json`、TTS 返回 `audio/mpeg` blob 直接
   `new Audio(url)`）。
2. **【中文】规则只在提示词层**：模型可能不遵守（尤其中英混说时）。`split_reply()` 对缺失
   标记有兜底（无标记就按中文字符占比判语言），但「英文回复该不该带字幕」本身是模型行为，
   只能靠线上观察，没有断言可写。
3. **本地 ASR 回退没在线上真实音频上验过**：`sherpa_onnx` 能 import、模型文件齐，但服务器上
   没跑过一段真实录音。首次真实使用时看 `journalctl` 里 `voice_web_asr_local` 与
   `engine: sensevoice` 是否出现。
4. **Piper 冷启动**：第一次英文请求最多等 60 秒（`WARMUP_TIMEOUT`），之后 worker 常驻。
   浏览器端要有 loading 态，否则像卡死。
5. **`/api/voice/asr` 的 5 MiB / 60 秒上限**是硬上限：网页录音超过 60 秒会被截断
   （`MAX_ASR_SECONDS`），前端应自己限时。
6. **`jarvis-voice-gateway` 仍停用**：设备 WebSocket 语音网关不在本次范围。

---

## 9. 实测记录

- **对已推分支的复验（patch=0，测的就是提交树本身）**：`base 456b98d8 patch 0 bytes`
  → `169 passed, 362 subtests passed`（批次 1 + 2 合跑）。之后只有本文件所在的 docs 提交，
  代码字节没变。
- **合计** 337 passed / 420 subtests passed，0 failed / 0 error / 0 skipped，五批
  `pytest-exit=0`；跑完已 `rm -rf /var/tmp/ct-vd*` + `systemctl reset-failed 'ct-vd*'`
  （`systemctl list-units 'ct-vd*'` 现在 0 条）。
- **探针脚本**：`/var/tmp/vprobe.py` 用完即删（只 `exists`/`stat`/`import`，不读任何 key 内容）。
- **线上未被改动**：`/opt/jarvis` 仍 `4b39ef9e`、工作树干净；`/var/lib/jarvis`、`/etc/jarvis`、
  systemd 单元、nginx 配置全程只读，没有重启任何服务。

