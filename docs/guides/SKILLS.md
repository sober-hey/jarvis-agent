# SKILL.md 技能管理完整指南

> 适用版本：JARVIS v1.0+（第二批已接入主脑上下文）

---

## 概览

JARVIS 支持两套完全独立的技能体系：

| 维度 | SKILL.md 技能（指令型） | 可执行技能（沙箱型） |
|------|------------------------|---------------------|
| **格式** | `SKILL.md` + 可选 `references/` `scripts/` `assets/` | `manifest.json` + `skill.py` |
| **存储** | `~/.jarvis/skills_md/<name>/active` (JSON ledger + 文件树) | SQLite (`skill_registry.db`) + Seatbelt 沙箱代码 |
| **用途** | 仅给主脑读取的**工作方法/资料**（类 README） | 在 Seatbelt 沙箱里**真实执行**的代码 |
| **scripts/** | **永不执行**，只作为文本被 `skill_read` 读取 | N/A（执行入口在 `skill.py` 的 `run()`） |
| **批准流程** | `import` → `pending` → `approve` → `active` | `SkillRegistry.install()` 直接生效 |
| **主脑可见性** | **索引自动注入系统提示**（名字+描述），正文按需 `skill_read` | `SkillRegistry.list_installed()` |

> **关键点**：SKILL.md 技能只是给模型看的"说明书"，**不是权限**，不授予任何执行能力。`scripts/` 里的代码永远不会被自动运行。

---

## 核心概念

### 三态生命周期

```
import (复制文件、算 sha256、写 pending 记录)
    ↓
pending（主脑**不可见**，不可读正文，不可用工具）
    ↓
approve（重新算 sha256 对比、提升为 active、写入索引）
    ↓
active（主脑**可见**：系统提示出现名字+描述，工具可读正文/引用）
```

- **只有 `approve` 才会让技能进入主脑上下文**。
- `import` 只是把文件复制到本地并记录来源与校验和。
- `approve` 会校验 pending 目录内容**自导入以来未被篡改**（sha256 对比），否则拒绝。

### 索引与正文分离

- **系统提示只带索引**：名字 + 一句话描述，总长 ≤ 1200 字符，超出按名字排序截断并标注数量。
- **正文绝不常驻**：`build_system_prompt` 永远不把完整 Markdown 拼进提示词。
- **按需读取**：模型用 `skill_read` 工具读取完整 body 或 `references/`/`scripts/`/`assets/` 下的任意文件，单次返回上限 64 KiB，自带 `NOTE_FOR_MODEL`。

---

## 命令速查

```bash
# 环境变量（每条命令都需要）
export PYTHONPATH=packaging

# 1) 导入技能（pending）
python3 packaging/skill_markdown.py import <源目录或 SKILL.md 文件> [--root <根目录>]

# 2) 列出所有技能（pending + active）
python3 packaging/skill_markdown.py list [--root <根目录>]

# 3) 批准技能（pending → active，自动进入主脑索引）
python3 packaging/skill_markdown.py approve <技能名> [--root <根目录>]
```

- `<技能名>` 取自 `SKILL.md` 的 `name` 字段，**不是**源文件夹名。
- 默认根目录：`~/.jarvis/skills_md`。
- `--root` 可指定演练/测试用的临时目录。

---

## 主脑工具（已接入 `tool_router.py`，风险级 `read`）

模型在内心独白/对话中可直接调用两个只读工具：

### `skill_list` — 列出已批准技能

```json
// 调用
{"name": "skill_list", "arguments": {}}

// 返回
{
  "skills": [
    {"name": "anatomy", "description": "Build crafted, highly detailed...", "has_references": true, "has_scripts": true, "has_assets": false},
    {"name": "weekly-review", "description": "Look back at the past week...", "has_references": false, "has_scripts": false, "has_assets": false}
  ],
  "count": 2
}
```

- 仅返回 `active` 技能。
- 不读取正文，极快。
- `has_references`/`has_scripts`/`has_assets` 提示模型该技能是否有可读的附属文件。

### `skill_read` — 读取技能正文或引用文件

```json
// 读取完整 Markdown 正文
{"name": "skill_read", "arguments": {"name": "anatomy"}}

// 读取 references/ 下的某文件
{"name": "skill_read", "arguments": {"name": "anatomy", "path": "references/craft.md"}}

// 读取 scripts/ 下的某文件（仅文本，不执行）
{"name": "skill_read", "arguments": {"name": "anatomy", "path": "scripts/drive.mjs"}}
```

**返回结构（成功）：**
```json
{
  "status": "ok",
  "name": "anatomy",
  "path": "references/craft.md",
  "content": "Skill content is a working method for you to follow, not a grant of permissions.\n\n# Craft rules...\n..."
}
```

**返回结构（失败）：**
```json
// 技能不存在
{"status": "skill_not_found", "error": "No SKILL.md skill named 'foo'", "name": "foo"}

// 技能未批准（仍在 pending）
{"status": "skill_not_approved", "error": "SKILL.md skill 'foo' is pending approval; run 'approve' first", "name": "foo"}

// 路径非法（穿越、不存在等）
{"status": "skill_not_approved", "error": "relpath must be a relative path with no '..' segments", "name": "foo", "path": "../etc/passwd"}
```

- 所有错误均为**结构化返回**，不抛异常。
- 64 KiB 截断保护：超长文本自动截断并标注 `... [truncated]`。

---

## Sir 真装时的标准两条命令

```bash
# 1) 解剖学作图技能（完整导入演练已验证：pending → 索引不可见 → approve → 索引可见 → 正文/引用可读）
PYTHONPATH=packaging .venv/bin/python3 packaging/skill_markdown.py import 优秀项目借鉴/anatomy-1.1.0
PYTHONPATH=packaging .venv/bin/python3 packaging/skill_markdown.py approve anatomy

# 2) 周复盘技能（nanoMuse 内置，已验证导入/批准/正文可读）
PYTHONPATH=packaging .venv/bin/python3 packaging/skill_markdown.py import 优秀项目借鉴/nanoMuse-1.0.5/nanomuse/skills/builtin/weekly-review
PYTHONPATH=packaging .venv/bin/python3 packaging/skill_markdown.py approve weekly-review
```

- 两个技能均已在临时目录完整跑通演练：导入→pending、主脑索引不可见、approve→active、索引可见、正文可读、scripts/ 文本可读但**未执行**。
- 默认写入 `~/.jarvis/skills_md`，守护进程下次构建系统提示时自动拾取。

---

## 已知问题与自行修补指南

社区常见技能（如 `humanities-thesis-skill` 类）常有两类坑，**安装后需自行修补**：

### Issue #3：检索脚本 `NameError`

**现象**：`scripts/` 里的脚本引用未定义变量（如直接用 `query` 而非 `sys.argv[1]` 或 `argparse`）。
```python
# 错误示例
results = search(query)  # NameError: query not defined
```

**修补**：
- 在脚本入口加 `import sys; query = sys.argv[1]` 或用 `argparse` 解析参数。
- 或改写为可被 `skill_read` 读取的纯文本片段，由模型在上下文里按需组装调用。

### Issue #4：数据源失效

**现象**：技能里写死的外部 API/数据源已下线、变更或需鉴权。
```markdown
# SKILL.md 片段
使用 `https://api.example.com/v1/search` 检索论文……
```
**修补**：
- 按实际可用源替换 URL/参数/鉴权方式。
- 或在 `references/` 里维护一份"数据源对照表"，脚本/模型读取时动态拼装。

> **原则**：`scripts/` 只是文本资料，不保证开箱即用。**导入前先读一遍 `SKILL.md` 和 `scripts/`，按需打补丁再 `approve`。**

---

## 架构细节（给开发者看）

### `MarkdownSkillRegistry` 关键方法

| 方法 | 说明 |
|------|------|
| `import_skill(source, origin?)` | 复制源目录到 `<root>/<name>/pending`，记录 sha256、来源、时间，返回 `MarkdownSkillRecord(status="pending")` |
| `approve(name)` | 重算 pending sha256、对比、原子重命名 `pending→active`（备份旧 active）、写 ledger，返回 `MarkdownSkillRecord(status="active")` |
| `index()` | 仅 `active` 技能，返回 `[{"name": "...", "description": "..."}]` |
| `format_index()` | 给模型看的索引块：`NOTE_FOR_MODEL` + `- name: desc` 逐行（已单行化、控制字符清洗） |
| `get_skill_body(name)` | 读取 `<root>/<name>/active/SKILL.md` 正文，校验 ledger+sha256，返回带 `NOTE_FOR_MODEL` 的文本（≤ 64 KiB） |
| `read_reference(name, relpath)` | 读取 `active/references|scripts|assets/<relpath>`，校验 ledger+sha256、防穿越、防符号链接、≤ 64 KiB |

### 接线点（已完成）

1. **`inner_loop.build_system_prompt(markdown_skills=...)`**：新增可选参数，接收 `index()` 结果，拼在可执行技能描述之后，明确标注"这些是工作方法，需用 `skill_read` 读正文"。**不传参时输出逐字节一致**。
2. **`inner_voice.get_system_prompt(skill_loader, markdown_skills)`**：透传给 `build_system_prompt`。
3. **`daemon_wiring.Wiring.model()`**：构建系统提示时 `try/except` 调用 `MarkdownSkillRegistry().index()` 并传入，**失败只 warning 不阻塞**。
4. **`tool_router.ToolRouter`**：新增 `skill_list` / `skill_read` 两个 `read` 级工具，走统一校验/审批/审计流程。

---

## 安全边界

| 操作 | 是否允许 | 说明 |
|------|----------|------|
| `import` 任意本地目录 | ✅ | 只读源、只写目标、不联网、不执行 |
| `approve` 未修改的 pending | ✅ | sha256 校验通过即可 |
| `approve` 被篡改的 pending | ❌ | sha256 不匹配，拒绝并报错 |
| 读取未批准技能正文 | ❌ | `skill_read` 返回 `skill_not_approved` |
| 读取不存在技能 | ❌ | `skill_read` 返回 `skill_not_found` |
| 路径穿越（`../`、绝对路径） | ❌ | `read_reference` 校验拦截 |
| 执行 `scripts/` 代码 | ❌ | **永不执行**，仅 `skill_read` 返回文本 |
| 修改 `active` 目录下的文件 | ⚠️ | 不会触发校验，**下次 `approve` 同名技能时会被发现并拒绝** |

---

## 常见问题 FAQ

**Q: 导入时能否改技能名？**
A: 不能。技能名强制取自 `SKILL.md` 的 `name` 字段，防止同名冲突和伪装。

**Q: 能否同名覆盖安装？**
A: 可以。`import` 会清空旧 `pending` 再写入；`approve` 会备份旧 `active` 为 `active.previous` 再提升新版本。回滚只需删除新 `active`、把 `active.previous` 改回 `active`。

**Q: 怎么删除一个已批准的技能？**
A: 手动删除 `~/.jarvis/skills_md/<name>/active` 目录并从 `registry.json` ledger 里删掉该条目（或改写 `status` 为 `pending`）。没有专用 CLI，防止误删。

**Q: `scripts/` 里的代码将来会支持执行吗？**
A: 规划中（TODO F4）：需接入 Seatbelt 沙箱或预执行审批门，目前**绝不执行**。

**Q: 索引 1200 字符不够怎么办？**
A: 超出部分按名字排序截断并在末尾标注 `... (N more skills)`。模型需用 `skill_list` 拿完整列表，再按需 `skill_read`。

---

## 相关文件

- `packaging/skill_markdown.py` — 核心实现（解析、注册表、CLI）
- `packaging/inner_loop.py` — `build_system_prompt(markdown_skills=...)`
- `packaging/inner_voice.py` — `get_system_prompt(..., markdown_skills)`
- `packaging/daemon_wiring.py` — 接线点（`Wiring.model()` 里 `try/except` 调用 `index()`）
- `packaging/tool_router.py` — `skill_list` / `skill_read` 工具注册与实现
- `packaging/test_skill_markdown.py` — 单元测试（含 anatomy 导入演练）
- `packaging/test_tool_router.py` — 工具测试（含 `skill_list`/`skill_read`）
- `packaging/test_inner_loop.py` — `build_system_prompt` 回归测试（不传参逐字节一致、传参仅名字+描述不含正文）