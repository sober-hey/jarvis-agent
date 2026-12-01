#!/usr/bin/env python3
"""GLiNER 去留判定：把金标评测（第 3 步）与线上影子汇总（第 4 步）合到一份报告。

只写文件，不改配置、不装/卸任何东西。判定阈值写死在本文件里，改阈值必须改代码
并走评审——不允许在命令行上调，避免"调阈值凑结论"。

判定规则（两条同时满足才保留）：
  1. 中文 F1（主口径：文本位置命中，标签不参与）>= ds-flash 同口径 F1 - 0.05
  2. GLiNER 独有（蒸馏器没抽到）的实体里，正确比例 >= 10%
     - 正确性只能用金标集衡量；线上 ledger 只存 sha256，算不出对错，
       线上数据只提供数量、重叠与标签分布。

用法：
    cd /opt/jarvis-dev
    PYTHONPATH=packaging /opt/jarvis/packaging/runtime/engine-venv/bin/python3 \\
        scripts/gliner_verdict.py --report-dir /var/lib/jarvis/reports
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
import importlib.util  # noqa: E402
import json  # noqa: E402
import sys  # noqa: E402
from datetime import datetime  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402

from site_paths import site_path as _site_path  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "scripts"
PACKAGING = REPO / "packaging"
for entry in (str(SCRIPTS), str(PACKAGING)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

# 固定阈值——判定规则的一部分，不接受命令行覆盖。
F1_TOLERANCE = 0.05
ONLY_CORRECT_FLOOR = 0.10

FIXED_RULE_TEXT = """## 判定规则（写死，不允许调参凑结论）

1. 中文 F1（主口径 = 文本位置命中，标签不参与判定）≥ ds-flash 同口径 F1 − 0.05；
2. GLiNER 独有（蒸馏器没抽到的）实体里，正确比例 ≥ 10%；
3. 两条同时满足才「保留」，任一不满足即「建议卸载」；
4. 任一必需数据缺失（GLiNER 起不来、ds-flash 没有 key、金标读到 0 条）→「数据不足」，
   不判保留、不判卸载，按原样继续观察。

> 线上 ledger 只保存原文 sha256，**线上无法判断 GLiNER 独有的实体是否正确**。
> 因此第 2 条的正确性分母来自金标集，线上汇总只提供数量、重叠与标签分布。
"""

UNINSTALL_TEXT = """## 卸载步骤（可逆；由 Hermes 执行，勿由代理自动执行）

全部步骤按顺序执行，每一步都可回滚。备份目录：`/var/tmp/engine-venv.bak-gliner-1951`
（引擎 venv 装 GLiNER 前的快照，用于对照与回滚）。

1. 停影子：`systemctl stop jarvis-daemon`；删除
   `/etc/systemd/system/jarvis-daemon.service.d/gliner.conf`
   （备份：`cp -a .../gliner.conf /var/tmp/gliner.conf.bak`）；
   `systemctl daemon-reload && systemctl start jarvis-daemon`。
   效果：`JARVIS_GLINER_MODE` 回到默认 off，`shadow_run()` 直接短路，抽取链路不再加载
   GLiNER。回滚：把 `gliner.conf` 拷回去 + `daemon-reload` + 重启守护进程。
2. 卸包（仅在引擎 venv 内）：
   `/opt/jarvis/packaging/runtime/engine-venv/bin/python3 -m pip uninstall -y gliner`
   只为 GLiNER 装、需要对照备份逐个确认后才卸的依赖：
   `onnxruntime`（若 `learned_tokenizer`/`gliner` 之外无人使用）、
   `gliner` 带入的 `torch` 仅当引擎侧其他模型不用 torch 时才卸。
   **先把 `pip freeze > /var/tmp/engine-venv.freeze-before-gliner-removal.txt` 存档，
   再与 `/var/tmp/engine-venv.bak-gliner-1951` 里的 freeze 逐行 diff**，只卸 diff 中
   多出来的、且不被其他包依赖的那几个。回滚：按快照里的 pin 重新 `pip install`。
3. 删模型缓存：`du -sh /var/lib/jarvis/.cache/huggingface/hub/models--urchade--gliner_multi-v2.1`
   确认约 2.2G 后 `rm -rf` 该目录（只删这一个模型目录，不动整个 HF 缓存）。
   回滚：重新 `huggingface-cli download urchade/gliner_multi-v2.1`。
4. 验证：`systemctl status jarvis-daemon` 正常、日志里不再出现 gliner 加载、蒸馏批次
   `learning_ledger` 中 `task=entity_extraction` 停止新增记录；跑一次
   `packaging/test_entity_extractor.py` 确认非 GLiNER 路径全绿。
"""


def _load_module(name: str, filename: str) -> Any:
    path = SCRIPTS / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def render(
    date_str: str,
    *,
    eval_result: dict[str, Any] | None,
    ledger_result: dict[str, Any] | None,
    eval_error: str | None = None,
    ledger_error: str | None = None,
) -> str:
    lines = [
        f"# GLiNER 去留判定报告（{date_str}）",
        "",
        "- 对象：GLiNER `0.2.29` + 模型 `urchade/gliner_multi-v2.1`",
        "- 形态：生产守护进程 drop-in `gliner.conf` → `JARVIS_GLINER_MODE=shadow`、"
        "`JARVIS_GLINER_LOCAL_ONLY=1`",
        f"- 生成时间：{datetime.now().astimezone().isoformat(timespec='seconds')}",
        "",
        FIXED_RULE_TEXT,
        "",
        "## 一、金标集结果（离线，可重跑）",
        "",
    ]
    if eval_error:
        lines += [f"- 跳过：评测未完成（{eval_error}）", ""]
    elif eval_result is None:
        lines += ["- 跳过：未提供评测结果", ""]
    else:
        lines.append(eval_result.get("markdown", "").strip())
        lines.append("")
        verdict = eval_result.get("verdict") or {}
        lines += ["## 二、判定结论", ""]
        lines.append(f"- 结论：**{verdict.get('decision', '数据不足')}**")
        if verdict.get("reason"):
            lines.append(f"- 依据：{verdict['reason']}")
        lines.append("")

    lines += ["## 三、线上影子期汇总（learning_ledger，只读）", ""]
    if ledger_error:
        lines += [f"- 跳过：{ledger_error}", ""]
    elif ledger_result is None:
        lines += ["- 跳过：未提供线上汇总", ""]
    else:
        lines.append((ledger_result.get("markdown") or "").strip())
        lines.append("")

    if (eval_result or {}).get("verdict", {}).get("decision") == "建议卸载":
        lines += [UNINSTALL_TEXT, ""]
    else:
        lines += [
            "## 卸载步骤（本日不执行）",
            "",
            "- 本次不满足卸载条件，或数据不足；卸载清单见 "
            "`docs/reports/SELFDEV_gliner_eval.md` 与仓库内同一份文案，随时可执行。",
            "",
        ]
    lines += [
        "## 原始数据",
        "",
        "- 金标集：`tests/data/entity_gold_zh.jsonl`（不含 Sir 的隐私原文）",
        "- 评测脚本：`scripts/entity_eval.py`、`scripts/entity_ledger_report.py`",
        "- 本报告由 `scripts/gliner_verdict.py` 生成，只读数据、只写报告文件",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GLiNER 去留判定报告生成器")
    parser.add_argument("--data-root", type=Path, default=Path(_site_path("/var/lib/jarvis")))
    parser.add_argument(
        "--report-dir", type=Path, default=Path(_site_path("/var/lib/jarvis/reports"))
    )
    parser.add_argument("--gold", type=Path, default=None)
    parser.add_argument("--date", default=None, help="报告日期（默认今天，YYYY-MM-DD）")
    parser.add_argument("--skip-eval", action="store_true", help="只跑线上汇总")
    args = parser.parse_args(argv)

    eval_mod = _load_module("entity_eval_for_verdict", "entity_eval.py")
    # 阈值只允许有一份定义：这里与 entity_eval.judge 用的常量必须一致，
    # 否则判定规则会出现两个版本。
    if (
        F1_TOLERANCE != eval_mod.VERDICT_F1_MARGIN
        or ONLY_CORRECT_FLOOR != eval_mod.VERDICT_ONLY_CORRECT_MIN
    ):
        raise SystemExit("阈值常量与 scripts/entity_eval.py 不一致，拒绝生成报告")
    ledger_mod = _load_module("entity_ledger_report_for_verdict", "entity_ledger_report.py")

    date_str = args.date or datetime.now().astimezone().strftime("%Y-%m-%d")
    gold = args.gold or eval_mod.GOLD_PATH

    eval_result = None
    eval_error = None
    if not args.skip_eval:
        try:
            eval_result = eval_mod.run(
                gold,
                ["gliner", "gliner_zh", "distiller", "dsflash"],
                data_root=args.data_root,
                threshold=0.5,
                with_zh_labels=True,
            )
        except Exception as exc:  # 报告仍要产出，但必须写明原因
            eval_error = f"{type(exc).__name__}: {exc}"

    ledger_result = None
    ledger_error = None
    try:
        ledger_result = ledger_mod.build(args.data_root, since=None, until=None, limit=5000)
    except Exception as exc:
        ledger_error = f"{type(exc).__name__}: {exc}"

    report = render(
        date_str,
        eval_result=eval_result,
        ledger_result=ledger_result,
        eval_error=eval_error,
        ledger_error=ledger_error,
    )
    args.report_dir.mkdir(parents=True, exist_ok=True)
    target = args.report_dir / f"gliner-verdict-{date_str}.md"
    target.write_text(report, encoding="utf-8")
    print(f"报告: {target}")
    if eval_result is not None:
        print(json.dumps(eval_result.get("verdict", {}), ensure_ascii=False))
    if eval_error:
        print(f"评测跳过: {eval_error}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
