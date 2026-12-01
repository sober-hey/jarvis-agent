# 启动手册

从零到能说话，按顺序做。每一步都有验证方式，做完能自查。

## 0. 你要准备什么

| 需要 | 说明 |
|---|---|
| macOS 14+ 或 Linux（Ubuntu 22.04+） | 开发与自用推荐 macOS；Linux 用于服务器 |
| Python 3.12 | 主程序 |
| Python 3.14 | 引擎运行环境用（脚本会自己找/装） |
| [uv](https://docs.astral.sh/uv/) | 装依赖、建引擎环境 |
| 一个 OpenAI 兼容的模型网关 + API Key | 大脑 |
| （可选）火山引擎语音合成账号 | TTS；不配就用 `--tts bailian` 或纯文本 |
| （可选）百炼账号 | ASR 与 CosyVoice |
| ffmpeg | 音频转换（语音链路必需） |
| （可选）[uv](https://docs.astral.sh/uv/) 建的独立 piper-venv | 英文 Piper 贾维斯音色；`scripts/install_piper_voice.sh` 一键装，不装也能用（英文自动降级到思思） |

## 1. 拉代码、装依赖

```sh
git clone https://github.com/sober-hey/jarvis-agent.git jarvis
cd jarvis
uv sync --frozen          # 生成 .venv（Python 3.12）
```

验证：

```sh
.venv/bin/python3 -c "import pydantic, typer; print('ok')"
```

## 2. 建引擎运行环境（关键一步）

模型调用与内心循环跑在一个独立的 Python 3.14 venv 里，它不在仓库里，要自己建。
需要先把上游 agent engine（Hermes Agent，MIT）放到 `components/agent_engine/upstream/`
（要有 `pyproject.toml` 与 `uv.lock`）。

```sh
scripts/build_engine_runtime.sh
```

脚本会：找 Python 3.14 → 建 venv → 按锁文件装 66 个包 → 补装产品侧依赖 →
`uv pip check` → 导入冒烟 → 写 `packaging/runtime/BUILD_RECORD.json`。

验证：

```sh
scripts/build_engine_runtime.sh --check
# 期望：环境可用：…/engine-venv（Python 3.14，77 个包）
```

## 3. 写配置

所有密钥都不进代码，放在 `~/.jarvis/`：

```sh
mkdir -p ~/.jarvis
cat > ~/.jarvis/config.json <<'JSON'
{
  "model": "你的模型名",
  "provider": "custom",
  "base_url": "https://你的网关/v1",
  "api_mode": "chat",
  "context_length": 128000,
  "reasoning_effort": "medium"
}
JSON
printf '%s' '你的 API Key' > ~/.jarvis/api.key
chmod 600 ~/.jarvis/api.key
```

可选备用模型（自动故障切换）：在同一个 config.json 里加 `"fallbacks": [{六个模型字段…, "key_file": "/绝对路径/backup.key"}]`（最多 4 条，各自独立 0600 密钥文件）。只有密钥/额度/模型不可用（401/403/402/404）会立刻切到备用；429/503/529 先退避，同一路由连续 3 次才切；500/502/504 等可能已执行的错误、超时、网络错误永不切换。切换后语音、Web 和守护进程会跟着同一个数据根一起走，主路由恢复后自动切回；切换不额外占用每日调用额度。**已有数据根上新增、修改或删除 fallbacks 必须走 `switch_model`（先 dry-run，再 `--apply --data-root …`）**；直接手改 config.json 时新组不会生效（只用主路由），数据根若停在已审批的备用路由上，会在主路由退出自身退避期（密钥/额度/模型错误的退避）后被守护进程切回主路由，退避期内保持在该备用路由上；更换主模型本身仍须 `switch_model`。`jarvis config check` 对任何一条写错的 fallbacks 都会报失败；运行时某条备用写错只会被忽略并记日志，不影响主路由。

语音网关另需一个设备共享令牌（44 字符随机串）：

```sh
LC_ALL=C tr -dc 'A-Za-z0-9_-' </dev/urandom | head -c 43 > ~/.jarvis/voice-gateway.token
chmod 600 ~/.jarvis/voice-gateway.token
```

### 3.1 记忆注入 / 蒸馏防幻觉（独立评审批次 K，默认影子模式）

两个开关都是环境变量，缺省即关闭/只观察，不用配也不影响现有行为：

| 变量 | 取值 | 默认 | 作用 |
|---|---|---|---|
| `JARVIS_SIR_MEMORY_MODE` | `off` / `shadow` / `on` | `off` | 内心上下文是否带 Sir 画像/知识图谱条目（`sir_memory`） |
| `JARVIS_DISTILL_GUARD_MODE` | `off` / `shadow` / `enforce` | `shadow` | 蒸馏防幻觉是否真的丢弃不支持的条目 |

`off`/`shadow` 都不改变最终结果（`shadow` 只多记指标，不注入/不丢弃），确认指标正常后再把变量设成
`on` / `enforce`（daemon 和语音网关都要带着同一个环境变量重启才生效）。拼错的取值会回退默认并在日志里记
`JARVIS_*_MODE_unknown_value`。

常驻服务里设置（shell 里 `export` 对 launchd/systemd 无效）：launchd 在
`~/Library/LaunchAgents/com.jarvis.daemon.plist` 的 `EnvironmentVariables` 字典里加
`<key>JARVIS_SIR_MEMORY_MODE</key><string>shadow</string>`，然后
`launchctl bootout gui/$(id -u)/com.jarvis.daemon && launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.jarvis.daemon.plist`；
systemd 在单元里加 `Environment=JARVIS_SIR_MEMORY_MODE=shadow`，再 `systemctl daemon-reload && systemctl restart jarvis-daemon`。

对比效果：

```sh
# sir_memory：shadow 期观察 mind.db 里的 sir_memory_shadow 条目（命中条数/字节/来源类型）
PYTHONPATH=packaging .venv/bin/python3 -c "
import sqlite3, json
db = sqlite3.connect('~/.jarvis/loop-data/.../mind.db')  # 换成实际 data-root
for row in db.execute(\"SELECT payload FROM entries WHERE category='sir_memory_shadow' ORDER BY seq DESC LIMIT 20\"):
    print(json.loads(row[0]))
"

# 念头成功率 / validation_error 率：开关切换前后各跑一段时间，分别导出对比
.venv/bin/python3 scripts/export_mind_stats.py --launch .runs_01/<run>/LAUNCH.json --out before.json
.venv/bin/python3 scripts/export_mind_stats.py --launch .runs_01/<run>/LAUNCH.json --out after.json
```

`export_mind_stats.py` 导出的 `reject_rate`（思考轮被拒率）与 `counts.validation_error`
就是切换开关前后该比较的两个数。蒸馏的 shadow 指标在
`~/.jarvis/loop-data/distillation_log.json` 的 `guard_mode`/`items_would_reject`/
`would_reject_items`（只有原因码与哈希，不含原文）。

## 4. 先跑测试，确认环境没问题

```sh
mkdir -p ~/.tmp-pytest

# 内核层与契约（约 40 秒，应 2381 passed）
TMPDIR=$HOME/.tmp-pytest PYTHONPATH=src:packaging:. .venv/bin/python3 -m pytest tests -q

# 语音子系统（约 15 秒；引擎环境缺一条会 skip）
PYTHONPATH=voice:packaging .venv/bin/python3 -m pytest voice/tests -q

# 运行时全量（约 20 分钟，别并行跑两份）
TMPDIR=$HOME/.tmp-pytest PYTHONPATH=packaging .venv/bin/python3 -m pytest packaging/ -q
```

## 5. 起服务

### 前台手动起（调试用）

```sh
# 语音网关：设备接入，默认 8765
PYTHONPATH=voice:packaging .venv/bin/python3 voice/voice_gateway.py \
  --token-file ~/.jarvis/voice-gateway.token \
  --config ~/.jarvis/config.json \
  --brain-key ~/.jarvis/api.key \
  --data-dir ~/.jarvis/loop-data \
  --log ~/.jarvis/voice-gateway.log

# 一次性：装英文 Piper 贾维斯音色（独立 venv，不进主 .venv；下模型；自检合成一句话）
scripts/install_piper_voice.sh
# 顺便生成一段试听 MP3：
scripts/install_piper_voice.sh --sample ~/Desktop/jarvis-piper-sample.mp3

# 另一个终端：守护进程（内心循环）
PYTHONPATH=packaging .venv/bin/python3 packaging/jarvis_daemon.py \
  --data-root ~/.jarvis/loop-data \
  --config ~/.jarvis/config.json \
  --key-file ~/.jarvis/api.key
```

验证网关：

```sh
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8765/     # 期望 401（无令牌被拒）
lsof -nP -iTCP:8765 -sTCP:LISTEN                                    # 期望只监听回环/内网地址
```

### 开机自启（macOS）

```sh
# 网关：com.jarvis.voice-gateway
cp deploy/launchd/com.jarvis.voice-gateway.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.jarvis.voice-gateway.plist
launchctl kickstart -k gui/$(id -u)/com.jarvis.voice-gateway

# 守护进程：com.jarvis.daemon
cp deploy/launchd/com.jarvis.daemon.plist ~/Library/LaunchAgents/
# 先把 plist 里的路径改成你的仓库位置
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.jarvis.daemon.plist
```

> `deploy/launchd/` 里的 plist 是模板，路径写成 `{{REPO}}` / `{{HOME}}` 占位，用之前 sed 替换成实际路径
> （替换命令见 [../../deploy/launchd/README.md](../../deploy/launchd/README.md)）。

### 服务器部署（Linux）

见 [../deploy/README.md](../../deploy/README.md)：systemd 单元、目录约定、密钥落在专属用户
`jarvis` 拥有的 0600 文件（不是 `LoadCredential`，见该文档 ENG-006 说明）。

## 6. 接设备

| 端 | 做法 |
|---|---|
| Mac | `cd apps/mac/JarvisMac && python3 Scripts/build_app.py` → `Output/JARVIS.app`，设置页填网关地址与令牌 |
| iPhone | Xcode 打开 `apps/ios/JarvisVoice`，选自己的 Team，Run |
| Watch | Xcode 打开 `apps/watchos/JarvisWatch`，同上 |
| Web 面板 | 手动 `jarvis web`（或用 `packaging/supervisor.py run` 监督启动），不随守护进程自动起，只监听本机 |

网关地址填 `ws://<内网地址>:8765`；跨网用 Tailscale 时填 `wss://<tailscale 地址>:8765`。

## 7. 出问题先看哪里

| 现象 | 先查 |
|---|---|
| 设备连不上 | 网关日志 `~/.jarvis/voice-gateway.log`；令牌是否一致；地址是否走 IPv6 |
| 说话没反应 | 声纹是否把你自己判成"他人"（日志 `speaker_foreign`）；端点检测阈值 |
| 只有一句就断 | `playback_done` 有没有回；见 [VOICE.md](VOICE.md) |
| 声音变成百炼音色，网关日志有 `volcengine_key_unavailable reason=key_file_unsafe` | `chmod 600 ~/.jarvis/volcengine.key`（须是本人拥有的普通文件，不能是符号链接） |
| 模型一直失败 | `~/.jarvis/api.key` 与 `config.json`；`scripts/route_compliance_probe.py` |
| 报 `Fixed vendor manifest mismatch` | 有人在 `components/agent_engine/upstream` 里跑过 Python，写了 `__pycache__`。清掉并自检（见 CONTRIBUTING「一个会把人坑半天的点」） |
| 守护进程起不来 | `~/.jarvis/daemon.log`；数据根权限是否 0700 |

## 8. 台词都是模型现场生成的（审计 BRAIN-009 / TASK-004 / MEM-005）

README 设计约束 2：面向 Sir 的话不写死，除系统级提示外都由模型现场生成。几处实现：

- **iMessage 忙碌回执**：`daemon_wiring.py` 的 `refresh_busy_acks()` 在每次 `dispatch()`
  末尾趁空闲（没在想、没被打断）调用现有模型/预算路径，预生成一小池回执文案，每天刷新一次
  （失败按小时重试）。收到消息时忙碌，`_pick_busy_ack()` 随机挑一条、避免紧邻重复；池为空或
  超过 7 天未刷新就什么都不发，只记机器事件，不临时编一句。
- **模型 API Key 申请**：`check_key_requests()` 不再直接拼"Sir，我研究了一下…"的句子，改成
  写一条结构化 Outreach intent（provider/model/key 路径等事实），由 `render_outreach` 在派发时
  让模型现场措辞。
- **降级确认**：`dialogue_affect.py` 的 `degraded_confirmation` 只返回一个固定的机器协议标记
  `DEGRADED_MARKER`（不是话，Sir 看到的是机器标记），下一轮 `prepare_turn()` 识别到这个标记，
  把"需要确认"变成系统提示里的结构化指令，让模型自己措辞确认，不是回声式的"[降级] 已收到：…"。
- **健康提醒/日报**：`health_rules.py`/`health_alert.py`/`health_scheduler.py` 不再拼中文句子，
  改成结构化事实（metric/rule/value/threshold/severity/time/evidence id/guidance 代码），写成
  Outreach intent，模型在 `Wiring.dispatch()` 派发时据此措辞。**安全例外**（README 允许的
  系统级提示）：严重告警若在 `CRITICAL_AUTHOR_DEADLINE`（2 分钟）内仍没有模型写好的文本，
  发一条固定格式的机器通知（`health_scheduler.py::_system_notice`，形如
  `[JARVIS SYSTEM ALERT] metric=... rule=... value=... threshold=... date=... checked=... non_diagnostic`，
  只有机器量/机器时间戳，没有寒暄、建议或诊断），模型授权的那条 intent 仍留在队列里，等模型可用
  后照常送达。非紧急的晨间日报没有这个例外：模型暂不可用就一直等（`needs_author` 退避），不发
  任何东西。
- **知识图谱写入性能**（MEM-005）：健康告警热路径不再调用 `knowledge_graph.py` 的全图
  `auto_link()`（整图快照），改用新增的 `auto_link_nodes(node_ids)`：只对刚写入的节点查询有限
  候选（固定上限的 LIMIT 查询，与图总大小无关），由 `health_alert.py::process_alerts()` 每批调用
  一次。`auto_link()` 仅保留给低频后台维护用；`test_knowledge_graph.py` 里有专门断言"从不触发整图
  快照 / 候选数量有固定上限"的测试。

## 9. 按意思找记忆（百炼向量检索 + 重排，默认关闭）

`packaging/semantic_memory.py` 在现有字面检索（FTS5）之外加一路"按意思"的检索：思考上下文
（`inner_loop_fts.RecallIndex`）和事实记忆（`product_memory.MemoryStore`）的检索入口各有一个钩子。
复用现有百炼 key（`~/.jarvis/dashscope.key`，必须 0600、无符号链接）。数据会发到阿里云百炼、按量计费
（⚠️ 受约束；同系列 Qwen3-Embedding / Qwen3-Reranker 有开源权重，可随时改成自部署）。

```bash
# 默认 off：与改动前完全一样，不读 key、不联网、不建表
export JARVIS_SEMANTIC_RECALL_MODE=shadow   # 照常返回字面结果，只把对比指标记到 <数据根>/semantic_shadow.jsonl
export JARVIS_SEMANTIC_RECALL_MODE=on       # 字面 + 向量 RRF 融合后返回
export JARVIS_SEMANTIC_RERANK=on            # 可选：再用 qwen3-rerank 精排（默认 off）
export JARVIS_EMBEDDING_MODEL=qwen3.7-text-embedding   # 默认 text-embedding-v4
```

- 开机自启的服务要把这些变量写进对应 plist 的 `EnvironmentVariables`（或服务器的 systemd `Environment=`），改完重启服务。
- **只有这三个开关会传进对话子进程**（`JARVIS_SEMANTIC_RECALL_MODE` / `JARVIS_SEMANTIC_RERANK` /
  `JARVIS_EMBEDDING_MODEL`），而且是按**值白名单**传：只认上面列出的取值，别的一律不传、子进程用默认值，
  并在日志里记一条限频 warning（10 分钟最多一条，不打印写错的值）。key、代理、`HOME` 相关变量永远不传。
  `JARVIS_SEMANTIC_DAILY_TOKENS` 不在白名单里，父进程自己按它算预算。
- 写错的值会退回默认并记一条 warning。没网、欠费、超时、key 不对：静默退回字面结果，同类 warning 10 分钟最多一条。
- 花销有上限：`JARVIS_SEMANTIC_DAILY_TOKENS` 是每天（按本地日期，记在 `<数据根>/semantic_usage.json`）
  的 token 预算，默认 200000，`0` 表示不限。当天用完就只用 FTS5，并记一次
  `semantic_disabled reason=daily_token_budget`，不再每轮重试。
- 连续 3 次失败会熔断 10 分钟（期间一次请求都不发），成功一次就清零。
- 向量存在各自数据库的 `semantic_vectors_v1` 表，文字没变就不重算。**检索本身不补算**（每次检索只花一次
  query 向量，不按条数烧钱）；要补算历史请显式跑：

  ```bash
  .venv/bin/python packaging/semantic_memory.py --data-root ~/.jarvis/loop-data --limit 500
  ```

  回滚：把开关设回 off 即可；要删表可调用 `semantic_memory.drop_vectors(<db 路径>)`。
- **对话路径**：文本对话跑在受限子进程里（`HOME` 被重映射到 `<数据根>/home`，且装了
  审计钩子禁止 DNS），所以 `on` 模式下它自己**连不上百炼**。它只记一次
  `semantic_disabled reason=restricted_child` 然后照常用 FTS5，不会每轮重试。
  所以向量检索在对话里靠父进程预取：发请求前，启动器先调
  `semantic_memory.prefetch_for(<数据根>, <问题>)` 把命中 id 写进 `<数据根>/semantic_prefetch.json`
  （只有 id、没有原文），子进程只做本地融合。这条线现在是**通的**：上面三个开关会按值白名单传进子进程，
  子进程看到 `on`/`shadow` 才会读预取文件，`off` 时不读、父进程也不写。
  预取文件绑定了当轮问题的 sha256，并且 120 秒后失效——换问题、复用子进程、跨轮残留都不会串味。
  内心循环/后台任务（守护进程里）不受此限。
- 影子期看 `semantic_shadow.jsonl`：`overlap`/`new_hits`/`dropped`（两路命中重合与新增）、`latency_ms`、`embed_tokens`/`rerank_tokens`；不含问题原文。

**记忆考卷**（先考后开，决定用哪个模型、要不要开 on）：

```bash
.venv/bin/python scripts/memory_eval.py build --data-root ~/.jarvis/loop-data --out ~/.jarvis/memory-exam.json   # 抽样生成候选题（不调模型）
# 人工补 question（同义改写 / 中英跨语言 / 无答案），核对 expected_ids，确认后把 confirmed 改成 true
.venv/bin/python scripts/memory_eval.py run --questions ~/.jarvis/memory-exam.json --data-root ~/.jarvis/loop-data --k 5 --json-out ~/.jarvis/memory-exam-result.json
.venv/bin/python scripts/memory_eval.py run ... --model qwen3.7-text-embedding              # 换模型再考一遍对比
```

- `--data-root` 必须是已存在、含 `mind.db` 与 `memory.db` 的数据目录：写错会直接报错，**不会**替你新建空库。
- `--out` / `--json-out` 默认不覆盖已有文件（私密文件被误删难补）；确实要覆盖加 `--force`。
- 输出 FTS5 / 语义 / 混合 / 混合+重排 四行：Recall@5、MRR、无答案误召回率、平均耗时、token 用量。
- ⚠️ **考题与结果文件含记忆原文**（`question`、`reference`、`per_item` 都是真事），所以示例都写到
  `~/.jarvis/` 而不是仓库根；**不要提交进仓库**（`.gitignore` 已兜底，但别把私事放进工作区）。
- 费用量级：向量约每百万 token 0.5 元，几千条记忆补算一次只要几分钱；重排另计。
  混合结果稳定好于字面、且无答案误召回不升高，再从 shadow 切到 on。

## 10. 导入与批准 SKILL.md 技能（已接入主脑上下文）

除了原有的可执行技能（`manifest.json` + `skill.py`，跑在 Seatbelt 沙箱里），现在还支持社区通用的
"Agent Skills" 格式：一个目录里一份 `SKILL.md`（文字说明，不是代码），可选带 `references/` /
`scripts/` / `assets/` 子目录。这类技能只是给模型看的资料（工作方法），不是权限；`scripts/` 里的
脚本**永不执行**，只作为文本被 `skill_read` 读取。**已接入主脑上下文**：批准后的技能会自动出现在
内心独白的系统提示索引中（仅名字+描述，正文不常驻），模型按需用 `skill_read` 工具读取完整正文。

```bash
# 导入（复制进 ~/.jarvis/skills_md/<name>/pending，记录来源路径与整树 sha256）
PYTHONPATH=packaging .venv/bin/python3 packaging/skill_markdown.py import 优秀项目借鉴/anatomy-1.1.0

# 看现在有哪些技能、各自是 pending 还是 active
PYTHONPATH=packaging .venv/bin/python3 packaging/skill_markdown.py list

# 批准（校验内容自导入后没被改过，再把 pending 提升为 active；批准后自动进入主脑索引）
PYTHONPATH=packaging .venv/bin/python3 packaging/skill_markdown.py approve anatomy
```

- 技能目录名以 `SKILL.md` 里 `name` 字段为准，不是源文件夹名（所以 `anatomy-1.1.0` 这种带版本号的发布包导入后叫 `anatomy`）。
- 默认根目录 `~/.jarvis/skills_md`；每条命令都可以加 `--root <路径>` 换地方（比如演练、测试）。
- `approve` 之前改过 pending 目录里的文件会被发现（sha256 不匹配），拒绝批准，必须重新 `import`。
- 这套跟原有可执行技能的 SQLite 登记表完全分开，互不影响；也不会联网下载，只认本地路径或目录。

**两套技能体系的隔离**

| 层面 | SKILL.md 技能 | 可执行技能 |
|------|---------------|------------|
| 格式 | `SKILL.md` + 可选 `references/` `scripts/` `assets/` | `manifest.json` + `skill.py` |
| 存储 | `~/.jarvis/skills_md/<name>/active` (JSON ledger + 文件树) | SQLite (`skill_registry.db`) + 沙箱代码 |
| 用途 | 仅给主脑读取的**工作方法/资料**（类 README） | 在 Seatbelt 沙箱里**真实执行**的代码 |
| `scripts/` | **永不执行**，只作为文本被 `skill_read` 读取 | N/A（执行入口在 `skill.py` 的 `run()`） |
| 批准流程 | `import` → `pending` → `approve` → `active` | `SkillRegistry.install()` 直接生效 |
| 主脑可见性 | 索引自动注入系统提示（名字+描述），正文按需 `skill_read` | `SkillRegistry.list_installed()` |

**主脑工具（已接入 `tool_router.py`，风险级 `read`）**

```bash
# 列出已批准技能（名字、描述、是否有 references/scripts/assets）——不读正文
PYTHONPATH=packaging .venv/bin/python3 -c "
from tool_router import ToolRouter
r = ToolRouter(allowed_roots=[Path('.')])
print(r.route('skill_list', {}))
"

# 读取某技能的完整正文（或 references/ 下的某文件）——返回带 NOTE_FOR_MODEL 的文本，上限 64 KiB
PYTHONPATH=packaging .venv/bin/python3 -c "
from tool_router import ToolRouter
r = ToolRouter(allowed_roots=[Path('.')])
print(r.route('skill_read', {'name': 'anatomy'}))
print(r.route('skill_read', {'name': 'anatomy', 'path': 'references/craft.md'}))
"
```

- 未批准/不存在技能 → 结构化拒绝（`skill_not_approved` / `skill_not_found`），不抛异常。
- 路径穿越（`../`、绝对路径）被拦截；`scripts/` 文本可读但**永不执行**。

**Sir 想真装时的两条命令（用 `~/.jarvis/skills_md` 作为 root）：**

```bash
# 1) 解剖学作图技能（完整导入演练已验证）
PYTHONPATH=packaging .venv/bin/python3 packaging/skill_markdown.py import 优秀项目借鉴/anatomy-1.1.0
PYTHONPATH=packaging .venv/bin/python3 packaging/skill_markdown.py approve anatomy

# 2) 周复盘技能（nanoMuse 内置，已验证导入/批准/正文可读）
PYTHONPATH=packaging .venv/bin/python3 packaging/skill_markdown.py import 优秀项目借鉴/nanoMuse-1.0.5/nanomuse/skills/builtin/weekly-review
PYTHONPATH=packaging .venv/bin/python3 packaging/skill_markdown.py approve weekly-review
```

**已知问题（humanities-thesis-skill 类技能的典型坑，安装后需自行修）：**

- **Issue #3 检索脚本 NameError**：部分技能的 `scripts/` 里引用了未定义变量（如 `query` 未传入），需补全参数或改用 `argparse`。
- **Issue #4 数据源失效**：技能里写死的外部 API/数据源可能已下线/变更，需按实际可用源替换或打补丁。

> 完整技能管理指南见 [SKILLS.md](SKILLS.md)。

## 11. 审批门与管理命令（执行前先问 Sir）

所有工具调用（本机，以及将来通过 MCP 让设备上的 Codex/Claude Code/Hermes 做的事）执行前都要过
`packaging/tool_policy.py`：只读的直接放行；写文件、跑命令、外发、安装、花钱先停下等批准；
`curl … | sh`、`sudo`、`rm -rf ~` 这类危险写法直接拒绝。被拦下的调用状态是 `awaiting_approval`，
任务会停在那一步（状态 `awaiting_execution_approval`），后面的步骤不跑；`--publish` 只批准发布报告，
不等于批准执行。策略文件在数据根 `tool_policy.json`（0600，首次使用自动写入保守默认值，可手改），
待批记录、授权与审计（`approvals/audit.jsonl`，按大小轮转）在数据根 `approvals/` 下。

```bash
# 看有哪些在等批准（JSON：工具、目标、风险、警告、可选授权范围、过期时间）
PYTHONPATH=packaging .venv/bin/python3 packaging/tool_policy.py --data-dir ~/.jarvis list-pending
# 批准并执行一次；--scope 可选 once / conversation / 24h / always（带警告的只能 once）
PYTHONPATH=packaging .venv/bin/python3 packaging/tool_policy.py --data-dir ~/.jarvis approve apr-… --scope 24h
# 拒绝；撤销某条长期授权；列出现有授权
PYTHONPATH=packaging .venv/bin/python3 packaging/tool_policy.py --data-dir ~/.jarvis reject apr-…
PYTHONPATH=packaging .venv/bin/python3 packaging/tool_policy.py --data-dir ~/.jarvis revoke execute:git
PYTHONPATH=packaging .venv/bin/python3 packaging/tool_policy.py --data-dir ~/.jarvis grants
```

- 批准后用同样参数再跑一次 `jarvis task submit`，任务从停下的那一步继续；已批准执行过的步骤只取结果，绝不重跑。
- **停下时会主动发一封确认邮件**：任务停在那一步时，`task_api` 往 `JARVIS_DATA_ROOT/outbox/`
  落一封 `sir-confirm-<编号>.eml`（0600，正文含编号、动作、目标、风险、作废时间，没有任何凭据），
  由 `mail_bridge` 按 `MAIL_TO` 真发（写盘=queued，不等于已送达；同一个编号只落一封，重发会被同
  Message-ID 去重）。`JARVIS_SIR_EMAIL` 没配或 `JARVIS_SIR_CONFIRM_MAIL=off` 时不发信，任务照常停下。
- **Sir 回一行就能处理**（只认 Sir 注册邮箱、只认可信邮件通道的一次性凭证，引用原文/多行一律不算）：

  | 回信 | 效果 |
  | --- | --- |
  | `放行 apr-…` | 按原参数执行一次（与 CLI `approve` 同一条 `tool_policy.approve_pending` 路径），不重跑 |
  | `重做 apr-…` | 作废这次申请（`reject`），清掉该步的暂停记录；任务下次跑到这一步重新申请、重新发信 |
  | `取消 apr-…` | 作废这次申请并给任务打取消标记，后面步骤不再执行 |

  三条命令都必须整行精确匹配；凭证在改动任何状态之前先消费，所以同一封信重放只会被拒。任何一条
  命令都不会让任务自己续跑——放行之后仍要一次同参数的 `jarvis task submit` 才会采纳那次结果。
  失败一律回一句说明（未知编号、已处理、非待确认状态、任务不挂在编号上…），不会退回模型去“聊”。

### 11.1 后台任务停下（`waiting_sir`）也发信，也认一行回信 `t-…`

执行审批门管的是“这一步要不要执行”；后台任务池（`packaging/task_workers.py`）管的是“这个任务
跑完了/跑不动了要不要交付”。后者停下时状态是 `waiting_sir`，编号就是任务号 `t-<12 位十六进制>`。

- **停下就发一封**：任务转 `waiting_sir` 时，池子在每一轮调度（默认 1 秒一次）里给**还没发过通知**
  的任务落一封 `JARVIS_DATA_ROOT/outbox/sir-confirm-<任务号>-<第几次>.eml`（0600）。正文含任务号、
  标题、原因码、按原因写的中文状态、三种回信整行写法，**不含任何凭据**。写盘只是排队，真发仍是
  `mail_bridge` 按 `MAIL_TO` + Message-ID 去重；`JARVIS_SIR_EMAIL` 没配或
  `JARVIS_SIR_CONFIRM_MAIL=off` 时不发信，暂停本身照旧（邮件写不成只记 `sir_notice_failed` 事件）。
- **一轮暂停只通知一次**：去重键是 `任务 + 版本 + state_seq`（落在 `task_effects` 的 `sir_notice`），
  所以守护进程重跑、或补发脚本与守护进程同时跑，都不会多发一封；同一个任务下次再停下会是新的一封
  （序号 +1，Message-ID 不同）。
- **存量补发**：本功能上线前停下的任务一封通知都没有，用脚本一次性补：

  ```bash
  # 先看有几条要补（不写盘）
  PYTHONPATH=packaging .venv/bin/python3 scripts/sir_notice_backfill.py --dry-run
  # 真补（幂等：补过的不会再补，和守护进程抢也不会重复）
  PYTHONPATH=packaging .venv/bin/python3 scripts/sir_notice_backfill.py
  ```

- **Sir 回一行处理**（同一道门、同一张一次性凭证，只认 Sir 注册邮箱、整行精确匹配）：

  | 回信 | 效果 |
  | --- | --- |
  | `放行 t-…` | 接受这次结果：把**已落盘**的那次产出交付一次（不重跑）；没有可交付的产出就直接收尾，不补发任何外面动作 |
  | `重做 t-…` | 作废这次结果，版本号 +1 重新排一次执行（结果未知的 attempt 会被关闭，否则永远拾不起来）；再跑完或再卡住都会再发一封 |
  | `取消 t-…` | 停止这个任务，后面步骤不再执行；已经发生的调用或外发不能撤回 |

  放行**绝不重放**：交付前先查副作用账本（`web_post`/`socket_reply`/`email_send` 与
  `review_delivery_*` 事件），这次结果可能已经发出去过就一封都不再发，只把暂停收尾。放行把
  `waiting_sir` 走到 `done`；这是状态机里唯一一条“停下被 Sir 合上”的边，别处没有。
- 状态标签按原因给（`task_workers.waiting_label`，控制台 `status_label` 与 `status` 命令同一份）：
  `redteam_rejected`＝审查拒收未交付、`review_delivery_uncertain`＝结果可能已交付不重发、
  `review_deadline_exceeded`/`review_attempts_exhausted`/`review_resume_failed`＝审查这一关没走完、
  `orphaned_attempt_unknown`＝守护进程重启导致执行状态不明、`worker_lanes_incomplete`/`task_child_timeout`
  ＝子任务没跑完、`failed`/`unknown`＝执行本身失败或结果不明、（空）=结果已就绪只差交付。
  不认识的原因码原样带上，不假装认识。

- 同一个批准只会执行一次；重复 `approve` 只回放结果；执行中断、结果不明的不会重发。待批超过 24 小时自动作废。
- **排队后策略收紧，旧的待批自动作废**：`approve` 执行前会按当前 `tool_policy.json` 重新判一遍。
  把工具加进 `deny_tools`、把写法加进 `deny_patterns`、或新增一条 deny 规则之后，之前排队的批准
  返回 `denied` + `approval_policy_changed`（拒绝原因在 `policy.reasons`），文件/命令都不会执行；
  想继续就重新发起调用、重新批准。改宽松（比如临时加 `always_allow_tools`）不会让旧待批复活。
- **没有目标可绑的命令只能批一次**：像 `nohup curl …` 这种程序名推不出来的命令，`grant_options`
  只有 `once`。因为绑不到具体程序，选“本次会话/24 小时/一直”等于把整个 `execute` 交出去，所以不做。
- **会话授权会过期，任务收尾就清掉**：`conversation` 授权除任务正常结束、失败、取消时由任务层清理外，
  自己最多活 24 小时；任务崩了也不会留下一条永久有效的授权。
- **读私密数据后外发会被拦**：`read_file`/`search`，以及 `execute` 里带 `~/.ssh`、`~/.aws`、
  `.env`、`api.key` 这类路径或 `cat`/`grep`/解释器等读取类程序、`mcp_call_tool`，都算“读过私密数据”。
  之后往外发（不在 `egress_allowlist` 里）一律要 Sir 当场批准，长期授权顶不掉这一次。
- **超大结果不会卡死审批门**：单条结果落盘前会先脱敏再截断（每个字符串 4KB 上限），整条记录有硬上限；
  万一某条记录损坏或超限，只隔离那一条并在审计里记 `approval_quarantined`，门继续可用，不会“之后所有调用全被拒”。
- **任何调用方拿到的结果都有界**：`route()` 的返回值本身也截断（保留开头和结尾，去掉中间），
  并在 `audit.result_truncated`、`audit.result_original_bytes` 里标明“截过”和原始大小。
  不经过任务层（那里还有 64KB 上限）直接调用的地方，也不会一次拿到几 MB 的 stdout。
- **审计只记“做了什么”，不记“看到了什么”**：`approvals/audit.jsonl` 里每次执行只留
  `result_sha256`、`result_bytes`、`result_lines`、`result_truncated` 和状态码；
  `read_file`/`search`/`git_*` 这类读取工具**不写任何内容片段**（读病历、密钥库也一样）。
  唯一的人类可读预览是“带警告的命令行 / 写入目标路径”，取自调用方自己给的参数，最长 120 字符，
  记在 `request_preview`；`args_preview`（待批记录里的参数摘要）同样脱敏并限长。
- **数据根不能当允许目录**：`jarvis task submit --allowed-root` 指到数据根本身（或它的上级）会直接报错
  `allowed_root_contains_data_root`；如果是代码里传进去的，那次调用返回 `denied`，`policy.reasons` 为
  `policy_state_inside_allowed_root`，并附一条机器可读的 `warnings`。原因：审批门自己的状态就在数据根里，
  让它同时是可写目录等于把锁和钥匙放一起。

## 12. 回看每轮实际看到了什么（turn-trace）

每次真正调用模型（对话、内心思考/外联渲染、记忆抽取）都会记一条 trace：那一刻模型实际收到的
messages（system/user/assistant 各段）、它的回复、推理内容（如果有）、token 用量、耗时、结果状态。
记录点在父进程 `chat_launcher.py` 一侧，隔离子进程 `chat_entry.py` 只把本轮数据写到数据根下一个
很小的临时文件再把引用交回来，不经过已有的 stdout 安全上限。默认为影子模式（`JARVIS_TURN_TRACE=shadow`），
存 7 天（`JARVIS_TURN_TRACE_DAYS` 可改），只在本机可读的 0700 目录 / 0600 文件里，单条超过 256KB
截断、总量超过 50MB 按文件轮转；记录内容命中 API key 整条丢弃，其余看起来像凭据的值也会脱敏；
记录失败绝不影响那一轮真实的模型调用。

三档模式（环境变量 `JARVIS_TURN_TRACE`）：

| 取值 | 行为 |
|---|---|
| `off` | 完全禁用，零写入。 |
| `shadow`（默认） | 仅记**指标**：attempt_id、phase、route_id、模型/提供商/推理等级、耗时、token 用量、状态、消息条数与字节数、是否命中凭据过滤。**不落任何正文**（messages / response_text / reasoning_text）。满足“为何没回话/耗时多少/用了多少 token”可诊断，又不把用户原话与模型回复留在磁盘。 |
| `on` | 完整回放模式：messages、回复、推理全记。适合需要完整复盘某一轮的场景。需显式 `export JARVIS_TURN_TRACE=on` 并重启相关进程生效。 |

```bash
# 终端里看最近几轮 / 看某一轮详情 / 清空本机记录
PYTHONPATH=packaging python3 -B packaging/turn_trace.py tail 20
PYTHONPATH=packaging python3 -B packaging/turn_trace.py show <attempt_id>
PYTHONPATH=packaging python3 -B packaging/turn_trace.py purge
```

- Web 面板打开 `/turn-trace.html` 逐轮回放（列表 + 点开看 messages、回复、耗时、状态），也有只读接口
  `GET /api/turn-trace?limit=&phase=&since=` 与 `GET /api/turn-trace/<attempt_id>`，走和其它接口一样的
  本机 Host/Origin 校验。
- 这是诊断用的本机留痕，不是对外的台词或日志上报；想临时关掉就设 `JARVIS_TURN_TRACE=off` 后重启。
