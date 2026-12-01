#!/usr/bin/env python3
"""密钥闸门：在提交/合并进 main 之前扫描**新增行**里的密钥形状字符串。

设计要点
--------
1. 只输出 `文件:行号: 类型`，**绝不输出命中原文**（避免把密钥打进日志、CI、聊天记录）。
2. `sk-` 规则带左词边界 `(?<![A-Za-z0-9])`：`task-<64位sha256>` 这类任务 ID 里的
   `...ta|sk-<hex>` 不会被误判（2026-10-28 审计踩过的坑：旧正则 `sk-[0-9a-f]{64}`
   把 k0 的 task ID 当成 API key），真密钥仍然命中。
3. 只看新增行（`-U0` 补丁里的 `+` 行）：仓库里既有的上游测试夹具（
   `components/agent_engine/upstream/tests/**` 等 192 处占位符）不会因为“顺手改了同一文件”
   就把合并卡死；一旦有人**新写进**密钥，仍然会拦。
4. 夹具词（test/fake/example/dummy/mock/placeholder/xxx 等）在整行里出现就放行，
   但纯数字/纯十六进制这类无词可判的串不放行——负控要求 `sk-` + 64 个 0 必须被拒。
5. 二进制、>2MB、`.git`、`data/`、`node_modules` 跳过。

用法
----
  check_secrets.py --staged            # 索引里将新增的行（pre-commit / pre-merge-commit 用）
  check_secrets.py --range A..B        # 两个提交之间新增的行
  check_secrets.py --paths f1 f2 ...   # 指定文件全文（人工复查用）
  check_secrets.py --all               # 全仓已跟踪文件全文（定期体检，会有上游夹具噪声）
退出码：有命中 1，无命中 0，用法错误 2。
"""

import re
import subprocess
import sys

SKIP_DIRS = {".git", "data", "node_modules", "__pycache__", ".venv", "venv"}
# 搬入的上游树不参与本仓库的密钥检查：它们是第三方代码（与 ruff 的 extend-exclude 同一份边界），
# 里面的 sk-xxx / AKIAxxx 是上游自带的测试占位符，改它们等于改 vendored 代码，禁止。
# 208 处误报全部落在 components/agent_engine/upstream/ 下，故只跳这一棵子树，不整棵 components。
SKIP_PREFIXES = ("components/agent_engine/upstream/", "vendor/")
SKIP_EXT = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".pdf",
    ".zip",
    ".gz",
    ".tgz",
    ".whl",
    ".so",
    ".pyc",
    ".woff",
    ".woff2",
    ".ttf",
    ".ico",
    ".mp4",
    ".mp3",
    ".sqlite",
)
MAX_BYTES = 2 * 1024 * 1024

PATTERNS = [
    ("api-key-sk", re.compile(rb"(?<![A-Za-z0-9])sk-[A-Za-z0-9_\-]{20,}")),
    (
        "private-key",
        re.compile(
            rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]{0,400}?"
            rb"[A-Za-z0-9+/=]{40,}"
        ),
    ),
    ("aws-access-key", re.compile(rb"(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])")),
    ("aliyun-access-key", re.compile(rb"(?<![A-Za-z0-9])LTAI[0-9A-Za-z]{12,}")),
]

#: Word-bounded on purpose: an unbounded substring match exempted any line that
#: merely *contained* one of these words, so `latest_key = "sk-<real key>"`
#: (the word "test" hides inside "latest") and `# example: "sk-<real key>"`
#: passed the gate. Fixture markers must be whole words.
FIXTURE_WORDS = re.compile(
    rb"\b(?:your[_-]?(?:api|key|token)|example|tests?|fake|dummy|sample|mock|placeholder|"
    rb"redact|changeme|xxxx|deadbeef|not[_-]?real)(?:[_-][a-z0-9]*)?\b",
    re.I,
)


def _is_fixture(value: bytes, window: bytes) -> bool:
    """True only when the fixture marker sits on the value or right next to it."""
    return bool(FIXTURE_WORDS.search(value) or FIXTURE_WORDS.search(window))


VENDOR = "components/agent_engine/upstream/"
HITS = []
OUT = sys.stderr


def git(*args, **kw):
    p = subprocess.Popen(["git"] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, err = p.communicate()
    if p.returncode != 0 and not kw.get("allow_fail"):
        raise SystemExit(
            f"SECRET-GATE: git {' '.join(args)} 失败: "
            f"{err.decode('utf-8', 'replace').strip()[:300]}"
        )
    return p.returncode, out, err


def tracked_files():
    _, out, _ = git("ls-files", "-z")
    return [f for f in out.decode("utf-8", "replace").split("\0") if f]


def changed(mode, args):
    if mode == "staged":
        cmd = ("diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z")
    elif mode == "range":
        cmd = ("diff", "--name-only", "--diff-filter=ACMR", "-z", args[0])
    elif mode == "paths":
        return list(args)
    elif mode == "all":
        return tracked_files()
    else:
        raise SystemExit(2)
    _, out, _ = git(*cmd)
    return [f for f in out.decode("utf-8", "replace").split("\0") if f]


def added_lines(path, mode, args):
    """补丁里 `+` 行在**新文件**里的行号；None 表示“整文件都要看”。"""
    if mode == "staged":
        rng = ["--cached"]
    elif mode == "range":
        rng = [args[0]]
    else:
        return None
    rc, out, _ = git(
        "diff", "-U0", "--no-color", "--no-ext-diff", *rng, "--", path, allow_fail=True
    )
    if rc != 0:
        return None
    lines = set()
    cur = None
    for raw in out.split(b"\n"):
        if raw.startswith(b"@@"):
            m = re.match(rb"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", raw)
            if m:
                cur = int(m.group(1))
        elif cur is not None and raw.startswith(b"+") and not raw.startswith(b"+++"):
            lines.add(cur)
            cur += 1
    return lines


def blob(path, mode):
    if mode in ("staged", "range"):
        rc, out, _ = git("show", ":" + path, allow_fail=True)
        if rc == 0:
            return out
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def skip(path):
    if any(p in SKIP_DIRS for p in path.split("/")):
        return True
    if path.startswith(SKIP_PREFIXES):
        return True
    return path.lower().endswith(SKIP_EXT)


def scan(path, data, only):
    if len(data) > MAX_BYTES or data[:8192].find(b"\0") >= 0:
        return
    for kind, pat in PATTERNS:
        for m in pat.finditer(data):
            line_of = data.count(b"\n", 0, m.start()) + 1
            if only is not None and line_of not in only:
                continue
            ls = data.rfind(b"\n", 0, m.start()) + 1
            le = data.find(b"\n", m.end())
            line = data[ls : le if le > 0 else min(len(data), m.end() + 80)]
            relative = m.start() - ls
            window = line[max(0, relative - 48) : relative + (m.end() - m.start()) + 16]
            if _is_fixture(m.group(0), window):
                continue
            HITS.append((path, line_of, kind))


def main(argv):
    if not argv:
        print(__doc__, file=OUT)
        return 2
    mode = argv[0].lstrip("-")
    if mode not in ("staged", "range", "paths", "all"):
        print(f"SECRET-GATE: 未知参数 {argv[0]}", file=OUT)
        return 2
    args = argv[1:]
    files = changed(mode, args)
    if not files:
        return 0
    for path in files:
        if skip(path):
            continue
        data = blob(path, mode)
        if data is None:
            continue
        scan(path, data, added_lines(path, mode, args))
    if not HITS:
        return 0
    print(f"SECRET-GATE: 拒绝——新增内容里有 {len(HITS)} 处密钥形状的字符串：", file=OUT)
    for path, line_no, kind in HITS:
        print(f"SECRET-GATE: {path}:{line_no}: {kind}", file=OUT)
    print(
        "SECRET-GATE: 删掉密钥，改用环境变量或 /etc/jarvis 下的配置文件后重试。"
        " 本闸门只报位置，不回显内容。",
        file=OUT,
    )
    if all(p.startswith(VENDOR) for p, _, _ in HITS):
        print(
            f"SECRET-GATE: 以上全在 {VENDOR}（上游公开代码的测试夹具/文档示例）。"
            " 确认无误后可用 git commit --no-verify 显式跳过，别把闸门关掉。",
            file=OUT,
        )
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
