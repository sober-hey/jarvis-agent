#!/usr/bin/env python3
"""JARVIS 技能安装器（Linux）：humanities-thesis / polybrain / anatomy / gitsec。

设计目标
--------
* **可复跑、幂等**：反复执行得到同一份内容与同一个 sha256；重复执行不会留下
  ``active.previous`` 残骸，也不会重复建 venv。
* **失败即停、全有或全无**：先把所有技能导入成 ``pending``，再准备 gitsec venv，
  最后统一 ``approve``。任何一步失败就以非零码退出，此时没有任何技能被激活。
* **只写 --home**：所有产物落在 ``<home>/skills_md`` 与 ``<home>/external-tools``；
  不写 ``/opt/jarvis``、``/var/lib/jarvis``（源码树只读）。
* **先改再导入**：SKILL.md 的部署补充说明在 import 之前打进暂存树，避免 approve
  时 sha256 校验拒绝（旧脚本先 import 再改文件，因此必然失败）。
* **不碰任何凭据**：本脚本不读取、不打印 token；gitsec 的 ``GITHUB_TOKEN`` 只由
  调用者通过环境变量提供，脚本只把变量名写进说明书。

用法
----
    python3 scripts/install_skills_linux.py --home /var/lib/jarvis/.jarvis
    python3 scripts/install_skills_linux.py --home /tmp/h --only humanities,anatomy
    python3 scripts/install_skills_linux.py --home /tmp/h --skip-gitsec-venv

生产执行前请先跑一遍 ``--home /var/tmp/<临时目录>`` 验证。
"""

from __future__ import annotations

# Direct script execution must also find the shared product layout.
import sys as _site_sys
from pathlib import Path as _SitePath

_site_repo = next(
    p for p in _SitePath(__file__).resolve().parents if (p / "packaging/site_paths.py").is_file()
)
_site_sys.path.insert(0, str(_site_repo / "packaging"))
import argparse  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import tempfile  # noqa: E402
from pathlib import Path  # noqa: E402

from site_paths import site_path as _site_path  # noqa: E402

DEFAULT_SRC_ROOT = Path(_site_path("/var/lib/jarvis/skill-src"))
DEFAULT_PIP_INDEX = "https://mirrors.aliyun.com/pypi/simple/"
#: 技能在默认源码根下的目录名（gitsec 是 CLI，其余是 SKILL.md 技能）
SRC_DIRS = {
    "humanities": "humanities-thesis-skill",
    "polybrain": "PolyBrain",
    "gitsec": "gitsec",
}
#: anatomy 随仓库交付，优先用 components 下的正式副本，再退回旧示例目录
ANATOMY_REL = Path("components/agent_engine/upstream/optional-skills/creative/anatomy")
ANATOMY_FALLBACK_REL = Path("优秀项目借鉴/anatomy-1.1.0")
ALL_SKILLS = ("humanities", "polybrain", "anatomy", "gitsec")

NOTE_MARKER = "## JARVIS 部署说明（安装器自动追加，勿手改）"

HUMANITIES_NOTE = f"""

---

{NOTE_MARKER}

- 本技能以「工作方法说明书」装载：JARVIS 读取 SKILL.md 正文作为方法论，**不会自动执行**
  `scripts/` 下的脚本。
- 文献搜索脚本 `scripts/search.py` 保持上游原样，安装器**不修改**它。它自带 argparse
  （`--sources / --limit / --style / --format / --list-sources`），数据源为 cnki、ncpssd、
  google_scholar、wanfang、openalex、semantic_scholar、core、crossref。
- 运行脚本需要额外依赖（**未**随技能安装）：beautifulsoup4、requests、PyMuPDF、
  pdfplumber、python-docx。请装进专用 venv，不要污染 JARVIS 主环境。
- 需要鉴权或容易失效的数据源：CNKI 需要 `CNKI_COOKIE`；Google Scholar 需要 `SERPAPI_KEY`
  否则易被反爬；NCPSSD / 万方可能返回 404 或静默 0 条。**这类情况应改为人工检索**，
  不要把「抓不到」当成「没有文献」。
- 凭据只放环境变量或 `scripts/.env`（上游 `.env.example` 给出变量名）。不要把凭据值写进
  技能正文、日志或 Git 提交。
"""

POLYBRAIN_NOTE = f"""

---

{NOTE_MARKER}

- PolyBrain 的编排依赖 `hermes` CLI 与可切换的多模型路由（研究员 / 构建者 / 审查员子代理）。
- 服务器上的 `hermes` 命令是 `/usr/local/bin/hermes`（JARVIS 内置引擎的包装），模型配置在
  调用者的 `~/.hermes/config.yaml`；PolyBrain 各角色模型在源码 `config.yaml` 里设定。
- 编排要跑 shell 脚本、开子进程、联网，JARVIS 的对话本身不带终端工具：由 K0 或 Hermes
  在终端里执行 `scripts/orchestrate.py`，产物在执行目录的 `.hermes/plans/polybrain/<run-id>/`。
- 上游 SKILL.md 标注 `license: GPL-3.0`。这里只把它当作被读取的文本，不与 JARVIS 代码链接；
  若要改写或再分发其内容，需遵守 GPL-3.0。
"""

NOTES = {"humanities": HUMANITIES_NOTE, "polybrain": POLYBRAIN_NOTE}

GITSEC_SKILL_MD = """---
name: gitsec
description: "用 OWASP gitsec CLI 对 GitHub 组织/仓库做安全检查；工具跑在独立 venv 里，需要调用者自备 GITHUB_TOKEN 环境变量。"
version: 1.1.0
license: MIT
platforms: [linux]
---

# GitSecScan（OWASP gitsec 命令行）

这是一个**工具型技能**：正文只说明怎么调用，真正的扫描器是独立 venv 里的 `gitsec`。

## 工具位置

- 入口：`<HOME>/external-tools/gitsec/run.sh`
- 可执行：`<HOME>/external-tools/gitsec/venv/bin/gitsec`
- 入口返回 127 表示 venv 未安装：用安装器重跑，且**不要**加 `--skip-gitsec-venv`。

## 调用

真正的子命令（以 `run.sh --help` 的当前输出为准，不同版本可能不同）：

- `security-checks` 组织/仓库配置检查（`--org` / `--repo`）
- `scan-secrets` 用 detect-secrets 扫密钥
- `scan-dependencies` 用 deps.dev 扫依赖漏洞
- `audit-all` 三合一，出一份汇总报告
- `validate-config` 校验 `.gitsec.yml` / `.gitsec.json`

本地仓库（不需要 token，因为不访问 GitHub API）：

    <HOME>/external-tools/gitsec/run.sh audit-all --local-repo /path/to/repo --out-folder /tmp/gitsec-out

远端（需要 `GITHUB_TOKEN`）：

    <HOME>/external-tools/gitsec/run.sh scan-secrets --repo owner/repo --format html
    <HOME>/external-tools/gitsec/run.sh security-checks all-org --org myorg

注意：`security-checks` 只对远端仓库可用，`--local-repo` 下会被跳过。

## 鉴权

只从环境变量读 `GITHUB_TOKEN`（只读 PAT 即可）。**不要把 token 写进本文件、命令行历史
或日志**：

    export GITHUB_TOKEN=...    # 由调用者在自己的 shell 里设置

## 注意

- 扫描会访问 GitHub API，匿名调用有速率限制。
- 输出可能包含仓库漏洞细节，请按敏感信息处理。
"""

GITSEC_WRAPPER = """#!/bin/sh
# JARVIS gitsec 调用入口（由 scripts/install_skills_linux.py 生成）
set -eu
HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
BIN="$HERE/venv/bin/gitsec"
if [ ! -x "$BIN" ]; then
  echo "gitsec venv 未安装；请运行 scripts/install_skills_linux.py --home <JARVIS_HOME>（不要加 --skip-gitsec-venv）" >&2
  exit 127
fi
exec "$BIN" "$@"
"""


def _ok(message: str) -> None:
    print(f"[ok] {message}")


def _die(message: str) -> None:
    print(f"[fail] {message}", file=sys.stderr)
    raise SystemExit(1)


def _tail(text: str, limit: int = 1200) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else "..." + text[-limit:]


def _parse_only(raw: str) -> tuple[str, ...]:
    items = tuple(part.strip() for part in raw.split(",") if part.strip())
    if not items:
        _die("--only 不能为空")
    unknown = [item for item in items if item not in ALL_SKILLS]
    if unknown:
        _die(f"--only 里有未知技能：{', '.join(unknown)}（可用：{', '.join(ALL_SKILLS)}）")
    # 去重但保持稳定顺序
    seen: list[str] = []
    for key in items:
        if key not in seen:
            seen.append(key)
    return tuple(seen)


def _parse_sources(raw: list[str] | None) -> dict[str, Path]:
    out: dict[str, Path] = {}
    for item in raw or []:
        if "=" not in item:
            _die(f"--source 需要 key=path 形式：{item!r}")
        key, _, value = item.partition("=")
        key = key.strip()
        if key not in ALL_SKILLS:
            _die(f"--source 里的未知技能：{key!r}")
        out[key] = Path(value.strip()).expanduser()
    return out


def resolve_sources(args: argparse.Namespace) -> dict[str, Path]:
    overrides = _parse_sources(args.source)
    resolved: dict[str, Path] = {}
    for key in args.only:
        if key in overrides:
            path = overrides[key]
        elif key == "anatomy":
            path = args.repo / ANATOMY_REL
            fallback = args.repo / ANATOMY_FALLBACK_REL
            if not path.is_dir() and fallback.is_dir():
                path = fallback
        else:
            path = args.src_root / SRC_DIRS[key]
        if key == "gitsec":
            if not (path / "gitsec").is_dir() and not (path / "pyproject.toml").is_file():
                _die(f"gitsec 源码目录不完整：{path}")
        elif not (path / "SKILL.md").is_file():
            _die(f"{key} 源码缺少 SKILL.md：{path}")
        resolved[key] = path.resolve()
    return resolved


def stage_tree(source: Path, dest: Path) -> None:
    """把 source 复制成暂存树，规则与 skill_markdown._copy_tree 一致。

    跳过点号开头的条目（``.git`` / ``.env`` 等），并拒绝符号链接，避免把凭据或
    仓库元数据带进技能装载目录。
    """
    if source.is_symlink() or not source.is_dir():
        _die(f"源码必须是真实目录（不能是符号链接）：{source}")
    dest.mkdir(parents=True)
    copied = 0
    for current, dirnames, filenames in os.walk(source, followlinks=False):
        current_path = Path(current)
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            file_path = current_path / fname
            if file_path.is_symlink():
                _die(f"源码树里有符号链接，拒绝安装：{file_path}")
            target = dest / file_path.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(file_path.read_bytes())
            copied += 1
    if copied == 0:
        _die(f"源码目录里没有可复制的文件：{source}")


def patch_polybrain(staging: Path, repo: Path) -> list[str]:
    """在暂存树上打 PolyBrain 补丁（上游代码不改，安装期套用）。

    补丁清单与 sha256 由 ``packaging/polybrain_patch/PATCHES.json`` 定义，
    upstream/patched 任一 sha256 不匹配即抛 ``PatchError``（失败即停），
    避免"补丁静默没打上"却照样激活。
    """
    patch_root = repo / "packaging"
    if not (patch_root / "polybrain_patch" / "PATCHES.json").is_file():
        _die(f"找不到 PolyBrain 补丁清单：{patch_root / 'polybrain_patch' / 'PATCHES.json'}")
    sys.path.insert(0, str(patch_root))
    try:
        from polybrain_patch.apply import PatchError, apply_to  # noqa: PLC0415
    except Exception as exc:  # pragma: no cover
        _die(f"导入 PolyBrain 补丁器失败：{type(exc).__name__}: {exc}")
    try:
        summary = apply_to(staging)
    except PatchError as exc:
        _die(f"PolyBrain 补丁失败：{exc}")
    applied = summary.get("applied") or []
    unchanged = summary.get("unchanged") or []
    if not applied and not unchanged:
        _die("PolyBrain 补丁清单为空，拒绝激活未打补丁的技能")
    lines = [f"{item['path']}({item['action']})" for item in applied]
    lines += [f"{path}(unchanged)" for path in unchanged]
    return lines


def append_note(skill_md: Path, note: str) -> None:
    """在 import 之前把部署说明追加到暂存树里的 SKILL.md。"""
    text = skill_md.read_text(encoding="utf-8")
    if NOTE_MARKER in text:
        return
    skill_md.write_text(text.rstrip("\n") + "\n" + note, encoding="utf-8")


def stage_gitsec(home: Path, root: Path) -> Path:
    """生成 gitsec 的 SKILL.md 暂存树（CLI 本身不在这里）。"""
    staging = root / "gitsec"
    staging.mkdir(parents=True)
    (staging / "SKILL.md").write_text(
        GITSEC_SKILL_MD.replace("<HOME>", str(home)), encoding="utf-8"
    )
    return staging


def write_gitsec_wrapper(home: Path) -> Path:
    tools = home / "external-tools" / "gitsec"
    tools.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(tools, 0o700)
    wrapper = tools / "run.sh"
    wrapper.write_text(GITSEC_WRAPPER, encoding="utf-8")
    os.chmod(wrapper, 0o755)
    return wrapper


def _source_version(source: Path) -> str | None:
    version_py = source / "gitsec" / "version.py"
    if not version_py.is_file():
        return None
    match = re.search(
        r"""__version__\s*=\s*["']([^"']+)["']""", version_py.read_text(encoding="utf-8")
    )
    return match.group(1) if match else None


def install_gitsec_venv(
    home: Path, source: Path, *, python: str, pip_index: str, force: bool
) -> None:
    tools = home / "external-tools" / "gitsec"
    venv = tools / "venv"
    binary = venv / "bin" / "gitsec"

    if binary.exists() and not force:
        probe = subprocess.run([str(binary), "--version"], capture_output=True, text=True)
        if probe.returncode == 0:
            _ok(f"gitsec venv 已存在，跳过安装：{(probe.stdout or probe.stderr).strip()}")
            return
        _ok("gitsec venv 存在但无法运行，重建")

    if venv.exists():
        shutil.rmtree(venv)

    created = subprocess.run([python, "-m", "venv", str(venv)], capture_output=True, text=True)
    if created.returncode != 0:
        _die(f"创建 gitsec venv 失败（{python} -m venv）：{_tail(created.stderr)}")

    pip = venv / "bin" / "pip"
    installed = subprocess.run(
        [
            str(pip),
            "install",
            "-q",
            "--disable-pip-version-check",
            "--no-input",
            "-i",
            pip_index,
            str(source),
        ],
        capture_output=True,
        text=True,
    )
    if installed.returncode != 0:
        _die(f"gitsec pip install 失败：{_tail(installed.stderr)}")

    probe = subprocess.run([str(binary), "--version"], capture_output=True, text=True)
    if probe.returncode != 0:
        _die(f"gitsec 安装后无法运行：{_tail(probe.stderr)}")

    expected = _source_version(source)
    reported = (probe.stdout or probe.stderr).strip()
    if expected and expected not in reported:
        print(
            f"[warn] gitsec 版本与源码不一致：源码 {expected}，运行输出 {reported!r}",
            file=sys.stderr,
        )
    _ok(f"gitsec 已安装：{reported}")


def _load_registry_class(packaging: Path):
    if not (packaging / "skill_markdown.py").is_file():
        _die(f"找不到 {packaging / 'skill_markdown.py'}")
    sys.path.insert(0, str(packaging))
    try:
        from skill_markdown import MarkdownSkillRegistry  # noqa: PLC0415
    except Exception as exc:  # pragma: no cover - 环境损坏时才会有
        _die(f"导入 skill_markdown 失败：{type(exc).__name__}: {exc}")
    return MarkdownSkillRegistry


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="JARVIS 技能安装器（Linux，幂等，失败即停）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--home",
        required=True,
        help="JARVIS_HOME，技能装到 <home>/skills_md，gitsec 装到 <home>/external-tools",
    )
    parser.add_argument(
        "--src-root",
        default=str(DEFAULT_SRC_ROOT),
        help=f"SKILL.md 技能与 gitsec 的源码根（默认 {DEFAULT_SRC_ROOT}）",
    )
    parser.add_argument(
        "--repo",
        default=str(Path(__file__).resolve().parent.parent),
        help="JARVIS 仓库根，用于找 packaging/ 与 anatomy（默认脚本上一级）",
    )
    parser.add_argument(
        "--only",
        default=",".join(ALL_SKILLS),
        help=f"要安装的技能，逗号分隔（默认全部：{','.join(ALL_SKILLS)}）",
    )
    parser.add_argument(
        "--source",
        action="append",
        metavar="KEY=PATH",
        help="覆盖某个技能的源码路径，可重复（例如 --source anatomy=/path/to/anatomy）",
    )
    parser.add_argument(
        "--python",
        default=_site_path("/usr/bin/python3.11")
        if Path(_site_path("/usr/bin/python3.11")).exists()
        else sys.executable,
        help="创建 gitsec venv 用的解释器（默认 /usr/bin/python3.11）",
    )
    parser.add_argument(
        "--pip-index",
        default=DEFAULT_PIP_INDEX,
        help=f"pip 镜像（默认 {DEFAULT_PIP_INDEX}）",
    )
    parser.add_argument(
        "--skip-gitsec-venv",
        action="store_true",
        help="只登记 gitsec 说明书技能，不建 venv（离线/测试用；run.sh 会返回 127）",
    )
    parser.add_argument(
        "--force-gitsec-reinstall",
        action="store_true",
        help="即使 venv 已存在也重建",
    )
    parser.add_argument("--json", action="store_true", help="结束时输出 JSON 摘要")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.only = _parse_only(args.only)
    args.repo = Path(args.repo).expanduser().resolve()
    args.src_root = Path(args.src_root).expanduser().resolve()

    home = Path(args.home).expanduser().resolve()
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not home.is_dir():
        _die(f"--home 不是目录：{home}")

    registry_class = _load_registry_class(args.repo / "packaging")
    registry = registry_class(home / "skills_md")
    sources = resolve_sources(args)

    print(f"[..] home={home}")
    print(f"[..] repo={args.repo}")
    print(f"[..] skills={','.join(args.only)}")

    staging_root = Path(tempfile.mkdtemp(prefix="jarvis-skills-stage-"))
    records: dict[str, object] = {}
    try:
        # 阶段 A：全部导入为 pending（此时任何技能都不可见）
        for key in args.only:
            if key == "gitsec":
                staging = stage_gitsec(home, staging_root)
                origin = f"generated:gitsec:{home}"
            else:
                staging = staging_root / key
                stage_tree(sources[key], staging)
                note = NOTES.get(key)
                if note:
                    append_note(staging / "SKILL.md", note)
                if key == "polybrain":
                    applied = patch_polybrain(staging, args.repo)
                    _ok(f"patch polybrain: {' '.join(applied)}")
                origin = str(sources[key])
            record = registry.import_skill(staging, origin=origin)
            _ok(
                f"import {key}: name={record.name} sha256={record.sha256[:12]} status={record.status}"
            )
            records[key] = record

        # 阶段 B：gitsec 工具本体（失败则不激活任何技能）
        if "gitsec" in args.only:
            wrapper = write_gitsec_wrapper(home)
            if args.skip_gitsec_venv:
                print(
                    "[warn] --skip-gitsec-venv：未建 gitsec venv，run.sh 在补齐前返回 127",
                    file=sys.stderr,
                )
                _ok(f"gitsec wrapper: {wrapper}（venv 缺失）")
            else:
                install_gitsec_venv(
                    home,
                    sources["gitsec"],
                    python=args.python,
                    pip_index=args.pip_index,
                    force=args.force_gitsec_reinstall,
                )

        # 阶段 C：统一激活
        for key in args.only:
            record = registry.approve(records[key].name)
            _ok(f"approve {record.name}: status={record.status} sha256={record.sha256[:12]}")
    except SystemExit:
        raise
    except Exception as exc:  # 任何异常都转成可读的失败，退出码非零
        _die(f"安装中止：{type(exc).__name__}: {exc}")
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)

    # 收尾：自检 + 摘要
    summary = []
    for record in sorted(registry.list_skills(), key=lambda item: (item.name, item.status)):
        body = registry.get_skill_body(record.name) if record.status == "active" else ""
        if record.status == "active" and not body.strip():
            _die(f"{record.name} 已激活但正文为空")
        summary.append(
            {
                "name": record.name,
                "status": record.status,
                "sha256": record.sha256,
                "source": record.source,
                "body_bytes": len(body.encode("utf-8")),
            }
        )
    index = [entry["name"] for entry in registry.index()]
    _ok(f"index={index}")
    for item in summary:
        print(
            f"     {item['name']:22s} {item['status']:8s} "
            f"{item['sha256'][:12]}  body={item['body_bytes']}B  {item['source']}"
        )

    if args.json:
        print(
            json.dumps(
                {
                    "home": str(home),
                    "skills_md": str(home / "skills_md"),
                    "index": index,
                    "skills": summary,
                    "gitsec_venv": str(home / "external-tools" / "gitsec" / "venv"),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
