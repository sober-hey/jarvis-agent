"""两层长度上限的桥（金字塔 dedup #12 第 2 项）。

**为什么要这个模块**：长度上限现在有两层各自拍数——下层（Hermes 引擎）在 ``tools/budget_config.py``
里定「单次工具结果超多少就落盘、给多大预览、一轮总预算多少」；上层（JARVIS）在 ``context_limits.py``
等处定「进我 prompt 的预算」。两边老死不相往来时会出现「中层丢内容」。

**怎么读下层**：**只解析、不执行**。用 ``ast`` 读上游 ``budget_config.py`` 里的三个常量赋值，
不 import 那个文件——没有 import 就没有 ``sys.path`` 副作用、不会执行别人的包初始化、
也不会被 ``sys.modules`` 里的同名包串味。读不到就用与上游一致的默认值。

用法：
    from hermes_budget_bridge import result_size, turn_budget, preview_size, layer_check
    result_size()   # 下层单次工具结果落盘阈值（字符），默认 100000
    layer_check(16000)  # 校验上层 prompt 预算（字节）与下层阈值（字符）的大小关系；不给预算则 ordered=None
"""
from __future__ import annotations

import ast
import functools
import os

#: 与上游 tools/budget_config.py 的默认值一致（读不到上游时用）。
DEFAULT_RESULT_SIZE_CHARS = 100_000
DEFAULT_TURN_BUDGET_CHARS = 200_000
DEFAULT_PREVIEW_SIZE_CHARS = 1_500

#: 语义名 -> 上游常量名
_UPSTREAM_NAMES = {
    "default_result_size": "DEFAULT_RESULT_SIZE_CHARS",
    "turn_budget": "DEFAULT_TURN_BUDGET_CHARS",
    "preview_size": "DEFAULT_PREVIEW_SIZE_CHARS",
}


def _candidate_paths() -> list[str]:
    here = os.path.dirname(os.path.abspath(__file__))
    roots = [os.environ.get("JARVIS_ENGINE_ROOT", ""),
             os.path.join(os.path.dirname(here), "components", "agent_engine", "upstream")]
    return [os.path.join(root, "tools", "budget_config.py") for root in roots if root]


@functools.lru_cache(maxsize=1)
def _constants() -> dict[str, int]:
    """从上游文件里**静态**读出三个常量；任何解析问题都退回默认值（不抛异常）。"""
    got: dict[str, int] = {}
    for path in _candidate_paths():
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=path)
        except Exception:  # noqa: BLE001 - 读不到/语法不认就当没有
            continue
        for node in tree.body:
            # 上游用的是带注解的赋值（``NAME: int = 100_000``）→ AnnAssign；两种都认
            if isinstance(node, ast.AnnAssign):
                target, value = node.target, node.value
            elif isinstance(node, ast.Assign) and len(node.targets) == 1:
                target, value = node.targets[0], node.value
            else:
                continue
            if not isinstance(target, ast.Name) or not isinstance(value, ast.Constant):
                continue
            if not isinstance(value.value, int) or value.value <= 0:
                continue
            if target.id in _UPSTREAM_NAMES.values():
                got[target.id] = int(value.value)
        if got:
            return got
    return got


def _value(semantic: str, default: int) -> int:
    return int(_constants().get(_UPSTREAM_NAMES[semantic], default))


def result_size() -> int:
    """单次工具结果的落盘阈值（字符；超过它上游把完整内容存盘、只回预览）。"""
    return _value("default_result_size", DEFAULT_RESULT_SIZE_CHARS)


def turn_budget() -> int:
    """一轮对话里所有工具结果加起来的预算（字符）。"""
    return _value("turn_budget", DEFAULT_TURN_BUDGET_CHARS)


def preview_size() -> int:
    """落盘后回给模型的预览长度（字符）。"""
    return _value("preview_size", DEFAULT_PREVIEW_SIZE_CHARS)


#: 上层预算是 UTF-8 字节、下层阈值是字符：按每字符最多 4 字节做最坏折算。
BYTES_PER_CHAR_MAX = 4


def layer_check(prompt_budget: int | None = None) -> dict:
    """校验「上层 prompt 字节预算」与「下层字符阈值」的大小关系。

    - 上界：``prompt_budget``（字节）不得超过 ``result_size``（字符）。N 个字符至少占 N 字节，
      所以字节预算一旦大于字符上限就可能超限——直接比，不乘 4。
    - 下界：``prompt_budget`` 必须 ≥ ``preview_size × 4``，才能保证最坏情况（4 字节/字符）的预览放得下。
    - 预算缺失/为 0 时 ``ordered = None``（拿不到就不能声称对齐）。
    """
    # 只接受**显式**传入的预算：None 表示“调用方没给”，不能自己从别处补一个数再声称对齐（r6 medium）。
    # 需要“按当前 context_limits 算”时用 context_limits.hermes_layer_status()，它显式传 INNER_CONTEXT_BYTE_LIMIT。
    result, preview, turn = result_size(), preview_size(), turn_budget()
    warnings: list[str] = []
    ordered: bool | None
    if not isinstance(prompt_budget, int) or prompt_budget <= 0:
        warnings.append(f"prompt_budget 不可用({prompt_budget})：拿不到上层预算就不能声称对齐")
        ordered = None
    else:
        preview_bytes = preview * BYTES_PER_CHAR_MAX
        if prompt_budget > result:
            warnings.append(f"upper_prompt_budget({prompt_budget}B) > hermes_result_size({result} chars)：中层会被下层截断")
        if prompt_budget < preview_bytes:
            warnings.append(f"upper_prompt_budget({prompt_budget}B) < hermes_preview_size({preview} chars ≈ {preview_bytes}B)：连下层给的预览都放不下")
        ordered = not warnings
    return {"prompt_budget": prompt_budget, "hermes_result_size": result,
            "hermes_turn_budget": turn, "hermes_preview_size": preview,
            "bytes_per_char_max": BYTES_PER_CHAR_MAX,
            "ordered": ordered, "warnings": warnings}

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "hermes_budget_bridge",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
