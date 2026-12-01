# 自写技能 Prompt 模板：让 JARVIS 给自己写一个技能

> 改编自 digital-life-core v1.0.1 的 `design/self-made-prompt.md`（MIT，commit d984665），
> 保留原文「① 直接复制 → ② 执行清单 → ③ 参考实现 → ④ 下一批 → ⑤⑥ 续作 →
> ⑦ 核心 Bug → ⑧ 能力/审批 → ⑨ 迁移」的结构，把器官宿主语义换成 JARVIS 的
> `kind=skill.generate` 自写技能流水线。上游原文仍在
> `vendor/digital-life-core/self-made-prompt.md`，不要改它。

JARVIS 的技能不是插件市场里的包，而是它自己写、自己测、自己装的一小段纯函数。
安全边界不靠提示词，靠流水线和沙箱；这份模板只负责让模型写出**一次就能过**的草稿。

---

## ① 直接复制（整段发给 AI）

```text
请用 kind=skill.generate 给 JARVIS 写一个技能。只返回一个 JSON 对象：

{
  "name": "word-stats",
  "version": "1.0.0",
  "description": "统计一段文本的字符数、词数和行数",
  "code": "…skill.py 全文…",
  "tests": "…tests.py 全文…",
  "trigger_patterns": ["统计字数:*", "这段文字多少字:*"],
  "capabilities": []
}

硬规则（违反任何一条都会在静态阶段被拒，不会进入沙箱）：

1. code 顶层必须有 def run(...)。调用方把参数传进来，返回值必须能 JSON 序列化。
2. code 不得 import 任何模块；不得用 eval / exec / compile / __import__ / breakpoint。
3. code 和 tests 都不得出现 /opt/jarvis、/etc/jarvis、/var/lib/jarvis、/etc/systemd、
   /etc/sudoers、/.ssh/、id_rsa、id_ed25519、authorized_keys、registry.db。
4. tests 只能 import unittest 和 skill；必须至少有一个真实断言；不得读技能目录之外的
   文件，不得起进程、联网、动态导入。测试与技能跑在同一个沙箱里。
5. code 与 tests 各自不超过 64KB；name 是 3-48 位小写字母/数字/_/-，以字母开头；
   读文件必须声明 READ_ONLY，且只能读技能自己的目录或沙箱目录；宿主其他路径（/etc、
   /home、/opt/jarvis 等）在测试和 run 里都会被拒绝。
   version 是严格 SemVer；description 1-500 字；trigger_patterns 最多 16 个，
   不要用单独的 "*"。
6. capabilities 默认空数组（等价 READ_ONLY）。用到 context.search / context.outreach
   要声明 NETWORK；context.model_call 要声明 MODEL_CALL；context.emit_event 要声明
   FILE_WRITE；context.log / context.mind_store 是 READ_ONLY。NETWORK / FILE_WRITE /
   PROCESS_EXEC / MODEL_CALL 都算高风险：交 CEO 审批，代码不写死拦截；CEO 还没接入时
   审批钩子 fail-closed 默认拒绝，不要试图绕过。
7. 同一份语义内容连续失败 3 次会冻结；只改注释、空白、格式或换 name 都不能解冻，
   必须实质改代码，或由人 unlock。
8. 先写测试再写实现；测试失败会带着断言原文回到你面前，按失败信息改，不要猜。
```

---

## ② AI 执行清单（给人看的对照版）

| 检查项 | 合格线 | 常见拒绝码 |
|---|---|---|
| 入口 | 模块顶层 `def run(` | `missing_entrypoint` |
| 导入 | code 零 import；tests 只有 unittest/skill | `forbidden_import` |
| 动态执行 | 无 eval/exec/compile/__import__ | `forbidden_call` |
| 核心路径 | 不出现受保护路径/凭证名 | `core_path` / `read_protected_path` |
| 能力声明 | 代码用到的能力都在 capabilities 里 | `capability_mismatch` |
| 测试 | ≥1 个 TestCase 或 test_*，至少一个真实断言 | `no_tests` |
| 体积 | code/tests 各 ≤64KB | `too_large` |
| 标识 | 小写名 + SemVer | `invalid_name` / `invalid_version` |
| 风险 | 高风险交 CEO；未接入默认拒绝 | `approval_denied` |
| 熔断 | 语义内容失败 3 次冻结 | `skill_frozen` |

---

## ③ 参考实现（AI 写偏了可以用这段兜底）

`code`：

```python
"""Word, line and character counts for a short text."""


def run(text):
    value = "" if text is None else str(text)
    lines = value.splitlines()
    words = value.split()
    return {
        "chars": len(value),
        "words": len(words),
        "lines": len(lines),
    }
```

`tests`：

```python
import unittest

import skill


class TestWordStats(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(skill.run(""), {"chars": 0, "words": 0, "lines": 0})

    def test_sentence(self):
        self.assertEqual(
            skill.run("hello world\nsecond line"),
            {"chars": 23, "words": 4, "lines": 2},
        )

    def test_none(self):
        self.assertEqual(skill.run(None)["chars"], 0)
```

为什么这份能过：没有 import、没有路径、纯函数、测试只 import unittest 和 skill、
断言是具体值而不是「跑通就算」。

---

## ④ 下一批可以让它自己长的技能（进阶提示）

按「小、纯、可测」排序，先只读，再谈高风险：

| 技能 | run 做什么 | capabilities |
|---|---|---|
| `text-stats` | 词频、最长行、平均句长 | 空 |
| `date-math` | 两个 ISO 日期的天数差、工作日数 | 空 |
| `unit-convert` | 长度/重量/温度换算，输入单位白名单 | 空 |
| `csv-peek` | 解析调用方传入的 CSV 文本，返回列名与前 N 行 | 空 |
| `json-shape` | 校验 JSON 文本的字段类型与必填项 | 空 |
| `text-dedupe` | 按相似度去重一组短句（纯 Python） | 空 |

不要一上来写「自动发邮件」「抓网页」「改系统配置」：那些是 NETWORK / PROCESS_EXEC，
会进 CEO 审批；CEO 没接入前默认拒绝，写了也装不上。

---

## ⑤ 第二次自我进化：`text-stats`（纯只读续作）

给她的提示词（直接复制）：

```text
在 word-stats 基础上写 text-stats 1.0.0：输入一段文本，返回
{"top_words": [["词", 次数], ...]（最多 5 个，按次数降序、同次数按字典序）、
 "longest_line": 最长一行原文、 "avg_words_per_line": 保留两位小数}。
要求：不 import；空文本返回空列表、空串和 0.0；大小写不敏感；标点按空格处理。
tests 覆盖空文本、单行、多行、重复词、大小写混合、并列次数排序。
```

验收点：`top_words` 的并列排序必须稳定（次数降序 + 词字典序），否则测试会红；
这是模型最容易写错的地方。

---

## ⑥ 第三次自我进化：组合只读技能

```text
写 report-digest 1.0.0：输入 {"title": str, "body": str, "tags": [str]}，
返回 {"title": 去首尾空白后的标题, "char_count": 正文字符数,
      "top_tags": 去重后按字典序的前 3 个标签, "empty": 正文是否为空}。
不 import；缺字段用空值兜底；输入不是 dict 时返回 {"error": "invalid_input"}。
tests 覆盖正常、缺字段、空正文、重复标签、非 dict 输入。
```

组合技能仍然只读；如果它需要调用另一个技能，不要 import，改成把逻辑复制进
`run`（技能之间没有 import 通道）。

---

## ⑦ 发现核心 Bug 时：写检测技能，不要改源码

JARVIS 的自写技能**不能**修改 `/opt/jarvis` 源码、`/etc/jarvis`、systemd 或注册表。
如果你在核心逻辑里发现 Bug：

1. 先写一个只读技能复现它：输入最小样本，返回 `{"reproduced": true/false, "evidence": ...}`；
2. 把技能回执、复现输入和证据交给 CEO/Sir，说明影响面；
3. 不要写「补丁技能」去 monkey-patch 核心——技能没有 import 通道，也没有改核心的权限；
   声称能改核心的草稿会被 `core_path` 拒绝。

上游原文的 `patch:runtime` 能力是 digital-life 器官宿主的概念；JARVIS 当前没有这个
能力，不要照搬一个不存在的 capability。

---

## ⑧ 你自己选风险级别：能力与 CEO 审批

| capabilities | 风险 | 谁能批 |
|---|---|---|
| `[]` / `["READ_ONLY"]` | low | 测试通过即自动安装 |
| `FILE_WRITE` | high | CEO 审批钩子 |
| `NETWORK` | high | CEO 审批钩子 |
| `PROCESS_EXEC` | high | CEO 审批钩子 |
| `MODEL_CALL` | high | CEO 审批钩子 |

规则以代码为准：高风险技能也由 CEO 决定，代码不写死拦截；审批钩子保持，
CEO 未接入前 `DenyAllApprover` 默认拒绝（因为还没有 CEO）。模型不要在草稿里
写「已获批准」之类的话——审批结果只来自 `approve()`。

---

## ⑨ 版本迁移：升级，不要覆盖别人的技能

- 同一 name 的新版本必须严格大于旧版本（SemVer）；旧版本目录保留，可回滚。
- 自写技能只能升级 `SELF_WRITTEN` 标签的版本；同名非自写技能会被 `name_taken` 拒绝。
- 每个技能最多 16 个版本、全局最多 32 个自写技能；到顶先清理再写。
- 运行时连续失败 3 次会隔离当前版本并回滚到上一版；没有上一版就下线。
- 迁移旧技能时，把旧逻辑复制进新 `run`，不要依赖旧版内部函数。

---

## 附：和上游原文的对应关系

| 上游 | 这里 |
|---|---|
| `OrganCircuitBreaker`（阈值 3、冻结、解锁、持久化） | `vendor/digital-life-core/organ_guard.py`，`self_skill` 直接使用 |
| `assertWritableTarget` / `safeOrganFileName` / `coreFingerprint` | 同上，逐段对译并对拍 |
| `explainCompileError` / `humanizeCompileError` / `needsTransform` | `vendor/digital-life-core/compile_guidance.py` |
| `design/self-made-prompt.md` ①-⑨ | 本文件 |
| `patch:runtime` 补丁器官 | JARVIS 不提供；改为只读复现 + 上报 CEO |
