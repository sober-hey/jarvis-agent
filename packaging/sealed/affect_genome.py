"""封存件：声明式情绪基因组；JARVIS 不使用，留给将来的情感陪伴 AI。

封存件 —— JARVIS 不使用；保留给将来单独开发的情感陪伴 AI。JARVIS 的定位是管家。

本模块没有任何生产调用点，`packaging/test_affect_genome.py` 里的封存扫描会断言
packaging/ 与 src/ 下的非测试 .py 里没有一处 import 或提及 `affect_genome`。
不要给它加开关、不要接线、不要让 daemon/chat/dialogue 引用它。
放在 `packaging/sealed/`（子包）而非 packaging/ 顶层：顶层 `*.py` 会被
`unregistered_modules()` 当成必须登记 wiring 契约的产品模块；封存件不是产品组件。

设计要点（借鉴 mashangshui/digital-life-core 的思路，未搬代码，MIT）：

1. 声明式基因组：变量不写死在代码里，而是一份 JSON（默认
   `packaging/sealed/affect-genome.json`）。每个变量有 id、中文名、baseline（回归目标）、
   initial、min、max、halfLifeMinutes，以及 rules。加一个变量只改 JSON。
2. 慢变量规则：规则不是事件驱动的，而是"条件成立期间按分钟生效"。两次读取之间
   按时间精确积分（指数衰减 + 常数速率的解析解），并解析地求出规则条件翻转、
   上下限钳制的时刻，逐段推进。因此结果与读取频率无关：每秒读一次与隔一小时
   读一次，走到同一时刻的数值一致（浮点误差量级 1e-12）。
3. 睡眠恢复：安静时段（本地时钟窗口）与长时间无交互按规则缓慢恢复；这些标签在
   读取时按当下时钟现算，不落盘——落盘的标签在没人写文件时会停在旧值。
4. 自造变量：运行时可以新增变量（有上限），随状态落盘；名字优先用起名者给的，
   没有才回退到内置中文字典；旧存档读回时补中文名。
5. 参照答案：`Genome.default()` 用基因组描述了 `affect_engine.py` 的 10 个情绪/
   记忆维度的基线与半衰期，`pure_decay()` 与 `affect_engine.decayed()` 数值一致
   （测试用随机多组输入比对，误差 < 1e-9）。

已知边界（诚实记录，不是卖点）：
- 自指规则（规则推动它自己条件里的那个变量）会在阈值附近抖动；本模块在条件阈值
  ±1e-9（`TIE_EPS`）内按该变量当前速率的方向微推后重算速率，实测 5400 秒一次性
  积分与逐秒积分差异约 1e-10 量级；但病态基因组（阈值密集、速率极大）仍可能与
  读取频率有微小差异。
- 长半衰期（半衰期远大于积分步长）曾因 `rate/k` 巨大数相消导致小步长漂移；现已
  改为 `expm1` 稳定解析式，测试里用半衰期 1e12 分钟的变量覆盖。
- 时钟窗口按 `datetime.replace()` 计算下一次边界，跨夏令时的本地时区需要再验。
- 亚秒级读取间隔（如 0.1 秒一次）叠加真实纪元时间戳（1.7e9 秒，double 的 ULP 约
  3.8e-7 秒）时，`end - start` 的同量级相减会累积 ~1e-5 的数值偏差；这是浮点时间
  分辨率的固有限制，与规则积分无关（同一扫描起点取 0 时偏差 5e-11）。秒级以上间隔不受影响。
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

__all__ = [
    "BUILTIN_GENOME",
    "BUILTIN_NAMES",
    "DEFAULT_GENOME_PATH",
    "MAX_VARIABLES",
    "SEALED_NOTICE",
    "Condition",
    "Genome",
    "GenomeError",
    "GenomeIntegrationError",
    "GenomeState",
    "Rule",
    "Snapshot",
    "Variable",
]

SCHEMA = "jarvis.affect-genome/1"
SEALED_NOTICE = (
    "封存件，JARVIS 不使用；保留给将来单独开发的情感陪伴 AI。JARVIS 的定位是管家。"
)
DEFAULT_GENOME_PATH = Path(__file__).with_name("affect-genome.json")
STATE_FILE = "affect-genome-state.json"
MAX_VARIABLES = 32
LN2 = math.log(2.0)
# 解析积分的最小推进量：只在病态（自指）基因组上起作用，见模块 docstring。
PROGRESS_FLOOR = 1e-6
MAX_SEGMENTS = 512
TIE_EPS = 1e-9
_ID_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,31}")

# 旧存档没有中文名时的回退字典。起名者给了名字就用起名者的，字典只做兜底。
BUILTIN_NAMES: dict[str, str] = {
    "energy": "精力",
    "loneliness": "孤独感",
    "attachment": "依恋",
    "trust": "信任",
    "boredom": "无聊",
    "curiosity": "好奇",
    "calm": "平静",
    "sadness": "低落",
    "gratitude": "感激",
    "longing": "想念",
}
FALLBACK_NAME = "自造变量"


class GenomeError(ValueError):
    """基因组或状态文件本身不合法（用户/调用方错误）。"""


class GenomeIntegrationError(GenomeError):
    """积分无法推进（病态规则），不静默给出错误数值。"""


def _finite(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise GenomeError(f"{label} 必须是数字")
    number = float(value)
    if not math.isfinite(number):
        raise GenomeError(f"{label} 必须是有限数字")
    return number


@dataclass(frozen=True)
class Variable:
    """一个情绪变量：回归目标、初值、上下限、偏离基线后衰减一半的分钟数。"""

    id: str
    name: str
    baseline: float
    initial: float
    minimum: float
    maximum: float
    half_life_minutes: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "baseline": self.baseline,
            "initial": self.initial,
            "min": self.minimum,
            "max": self.maximum,
            "halfLifeMinutes": self.half_life_minutes,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Variable:
        if not isinstance(raw, Mapping):
            raise GenomeError("变量必须是对象")
        identifier = raw.get("id")
        if not isinstance(identifier, str) or not _ID_PATTERN.fullmatch(identifier):
            raise GenomeError(f"变量 id 不合法：{identifier!r}")
        name = raw.get("name", "")
        if not isinstance(name, str) or not name.strip():
            raise GenomeError(f"变量 {identifier} 缺少中文名")
        baseline = _finite(raw.get("baseline"), f"{identifier}.baseline")
        minimum = _finite(raw.get("min"), f"{identifier}.min")
        maximum = _finite(raw.get("max"), f"{identifier}.max")
        if minimum >= maximum:
            raise GenomeError(f"变量 {identifier} 的 min 必须小于 max")
        if not minimum <= baseline <= maximum:
            raise GenomeError(f"变量 {identifier} 的 baseline 必须落在 [min, max]")
        initial_raw = raw.get("initial", baseline)
        initial = _finite(initial_raw, f"{identifier}.initial")
        if not minimum <= initial <= maximum:
            raise GenomeError(f"变量 {identifier} 的 initial 必须落在 [min, max]")
        half_raw = raw.get("halfLifeMinutes", raw.get("half_life_minutes"))
        half_life: float | None
        if half_raw is None:
            half_life = None
        else:
            half_life = _finite(half_raw, f"{identifier}.halfLifeMinutes")
            if half_life <= 0:
                raise GenomeError(f"变量 {identifier} 的 halfLifeMinutes 必须为正")
        return cls(identifier, name.strip(), baseline, initial, minimum, maximum, half_life)

    @property
    def half_life_seconds(self) -> float | None:
        return None if self.half_life_minutes is None else self.half_life_minutes * 60.0

    def clip(self, value: float) -> float:
        return max(self.minimum, min(self.maximum, value))

    def decay(self, value: float, elapsed_seconds: float) -> float:
        """偏离基线按半衰期回归。**不钳制**——与 affect_engine.decayed() 逐位对拍，

        钳制只发生在积分推进里（`integrate`）。
        """
        half_life = self.half_life_seconds
        if half_life is None or elapsed_seconds <= 0:
            return value
        k = LN2 / half_life
        return self.baseline + (value - self.baseline) * math.exp(-k * elapsed_seconds)


ClockParts = tuple[int, int]


def _parse_clock(text: object, label: str) -> ClockParts:
    if not isinstance(text, str) or not re.fullmatch(r"\d{1,2}:\d{2}", text):
        raise GenomeError(f"{label} 必须是 HH:MM")
    hour_text, minute_text = text.split(":")
    hour, minute = int(hour_text), int(minute_text)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise GenomeError(f"{label} 超出 00:00-23:59")
    return hour, minute


@dataclass(frozen=True)
class Condition:
    """一个规则条件：变量阈值 / 本地时钟窗口 / 无交互时长。"""

    kind: str
    var: str = ""
    op: str = ""
    value: float = 0.0
    start: ClockParts = (0, 0)
    end: ClockParts = (0, 0)
    minutes: float = 0.0
    label: str = "安静时段"

    def to_dict(self) -> dict[str, Any]:
        if self.kind == "variable":
            return {"var": self.var, "op": self.op, "value": self.value}
        if self.kind == "clock":
            return {
                "clock": "window",
                "start": f"{self.start[0]:02d}:{self.start[1]:02d}",
                "end": f"{self.end[0]:02d}:{self.end[1]:02d}",
                "label": self.label,
            }
        if self.kind == "idle":
            return {"idleMinutes": self.minutes}
        raise GenomeError(f"未知条件类型：{self.kind}")

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Condition:
        if not isinstance(raw, Mapping):
            raise GenomeError("条件必须是对象")
        if "var" in raw:
            operator = raw.get("op")
            if operator not in (">=", ">", "<=", "<"):
                raise GenomeError(f"条件运算符不支持：{operator!r}")
            identifier = raw.get("var")
            if not isinstance(identifier, str):
                raise GenomeError("条件缺少变量 id")
            return cls(
                "variable",
                var=identifier,
                op=str(operator),
                value=_finite(raw.get("value"), f"{identifier} 的条件阈值"),
            )
        if "clock" in raw:
            label = raw.get("label", "安静时段")
            if not isinstance(label, str) or not label.strip():
                raise GenomeError("时钟窗口的 label 必须是非空字符串")
            return cls(
                "clock",
                start=_parse_clock(raw.get("start"), "时钟窗口 start"),
                end=_parse_clock(raw.get("end"), "时钟窗口 end"),
                label=label.strip(),
            )
        if "idleMinutes" in raw or "idle_minutes" in raw:
            minutes = _finite(
                raw.get("idleMinutes", raw.get("idle_minutes")), "空闲阈值 idleMinutes"
            )
            if minutes < 0:
                raise GenomeError("idleMinutes 不能为负")
            return cls("idle", minutes=minutes)
        raise GenomeError(f"无法识别的条件：{sorted(raw)}")


@dataclass(frozen=True)
class Rule:
    """条件成立期间，目标变量每分钟变化 per_minute。"""

    id: str
    target: str
    per_minute: float
    when: tuple[Condition, ...] = ()
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "target": self.target,
            "perMinute": self.per_minute,
            "when": [condition.to_dict() for condition in self.when],
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Rule:
        if not isinstance(raw, Mapping):
            raise GenomeError("规则必须是对象")
        identifier = raw.get("id")
        if not isinstance(identifier, str) or not _ID_PATTERN.fullmatch(identifier):
            raise GenomeError(f"规则 id 不合法：{identifier!r}")
        target = raw.get("target")
        if not isinstance(target, str):
            raise GenomeError(f"规则 {identifier} 缺少 target")
        per_minute = _finite(
            raw.get("perMinute", raw.get("per_minute")), f"{identifier}.perMinute"
        )
        when_raw = raw.get("when", [])
        if not isinstance(when_raw, (list, tuple)):
            raise GenomeError(f"规则 {identifier} 的 when 必须是列表")
        note = raw.get("note", "")
        return cls(
            identifier,
            target,
            per_minute,
            tuple(Condition.from_dict(item) for item in when_raw),
            note if isinstance(note, str) else "",
        )


def _holds(
    condition: Condition,
    values: Mapping[str, float],
    at: float,
    last_interaction: float | None,
    tz: tzinfo | None,
) -> bool:
    if condition.kind == "variable":
        current = values.get(condition.var)
        if current is None:
            return False
        if condition.op == ">=":
            return current >= condition.value
        if condition.op == ">":
            return current > condition.value
        if condition.op == "<=":
            return current <= condition.value
        return current < condition.value
    if condition.kind == "clock":
        return _in_window(_minute_of_day(datetime.fromtimestamp(at, tz)), condition)
    if condition.kind == "idle":
        if last_interaction is None:
            return False
        return at - last_interaction >= condition.minutes * 60.0
    return False


def _minute_of_day(moment: datetime) -> float:
    return moment.hour * 60 + moment.minute + moment.second / 60.0 + moment.microsecond / 6e7


def _in_window(minute_of_day: float, condition: Condition) -> bool:
    start = condition.start[0] * 60 + condition.start[1]
    end = condition.end[0] * 60 + condition.end[1]
    if start == end:
        return False
    if start < end:
        return start <= minute_of_day < end
    return minute_of_day >= start or minute_of_day < end


def _next_window_boundary(condition: Condition, at: float, tz: tzinfo | None) -> float | None:
    moment = datetime.fromtimestamp(at, tz)
    best: float | None = None
    for hour, minute in (condition.start, condition.end):
        candidate = moment.replace(hour=hour, minute=minute, second=0, microsecond=0)
        while candidate.timestamp() <= at + 1e-9:
            candidate += timedelta(days=1)
        stamp = candidate.timestamp()
        best = stamp if best is None else min(best, stamp)
    return best


class _Trajectory:
    """单段解析解：dy/dt = -k(y - base) + rate，可含上下限。"""

    __slots__ = ("start", "base", "rate", "k", "held", "asymptote", "_b")

    def __init__(self, start: float, variable: Variable, rate: float) -> None:
        self.start = start
        self.base = variable.baseline
        self.rate = rate
        half_life = variable.half_life_seconds
        self.k = 0.0 if half_life is None else LN2 / half_life
        self.held = False
        if self.k > 0:
            asymptote = self.base + rate / self.k
            self._b = start - asymptote
            direction = self._derive(0.0)
        else:
            asymptote = start
            self._b = 0.0
            direction = rate
        # 已经贴在上/下限且速率继续往外推：整段保持不变，避免无意义的分段。
        if (start <= variable.minimum and direction < 0) or (
            start >= variable.maximum and direction > 0
        ):
            self.held = True
        self.asymptote = asymptote

    def _derive(self, t: float) -> float:
        if self.k <= 0:
            return self.rate
        # y'(t) = (rate - k·(start-base))·e^{-k t}；不要用 rate/k 那种大数相减。
        return (self.rate - self.k * (self.start - self.base)) * math.exp(-self.k * t)

    def at(self, t: float) -> float:
        if self.held:
            return self.start
        if self.k <= 0:
            return self.start + self.rate * t
        # 稳定写法：base + (start-base)e^{-kt} + rate·(1-e^{-kt})/k。
        # 最后一项用 -expm1 计算，长半衰期时也不会因 rate/k 巨大而丢精度。
        decay = math.exp(-self.k * t)
        drift = self.rate * (-math.expm1(-self.k * t)) / self.k
        return self.base + (self.start - self.base) * decay + drift

    def crossing(self, threshold: float) -> float | None:
        """返回 t>0 使 at(t)==threshold；轨迹单调，最多一个解。"""
        if self.held:
            return None
        if self.k <= 0:
            if self.rate == 0:
                return None
            t = (threshold - self.start) / self.rate
            return t if t > 0 else None
        # 解 (start-base)u + (rate/k)(1-u) = threshold-base，u=e^{-kt}；
        # 分子分母同乘 k 后避免 asymptote 的巨大数相消。
        denominator = self.k * (self.start - self.base) - self.rate
        if denominator == 0:
            return None
        u = (self.k * (threshold - self.base) - self.rate) / denominator
        if not 0 < u < 1:
            return None
        t = -math.log(u) / self.k
        return t if t > 0 else None


@dataclass(frozen=True)
class Snapshot:
    """读取结果：数值 + 当下时钟算出的标签（标签不落盘）。"""

    values: dict[str, float]
    labels: dict[str, Any]
    generated_at: float
    saved_at: float


class Genome:
    """一份基因组：变量表 + 慢变量规则。"""

    def __init__(
        self,
        variables: Mapping[str, Variable],
        rules: tuple[Rule, ...] = (),
        *,
        max_variables: int = MAX_VARIABLES,
    ) -> None:
        self.variables: dict[str, Variable] = dict(variables)
        self.rules: tuple[Rule, ...] = tuple(rules)
        self.max_variables = max_variables
        self._validate()

    # ---- 构造 -------------------------------------------------------------

    @classmethod
    def default(cls) -> Genome:
        return cls.from_dict(BUILTIN_GENOME)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Genome:
        if not isinstance(raw, Mapping):
            raise GenomeError("基因组必须是 JSON 对象")
        schema = raw.get("schema", SCHEMA)
        if schema != SCHEMA:
            raise GenomeError(f"未知基因组 schema：{schema!r}")
        items = raw.get("variables")
        if not isinstance(items, (list, tuple)) or not items:
            raise GenomeError("基因组必须包含非空的 variables 列表")
        variables: dict[str, Variable] = {}
        for item in items:
            variable = Variable.from_dict(item)
            if variable.id in variables:
                raise GenomeError(f"变量 id 重复：{variable.id}")
            variables[variable.id] = variable
        rules_raw = raw.get("rules", [])
        if not isinstance(rules_raw, (list, tuple)):
            raise GenomeError("rules 必须是列表")
        max_variables = raw.get("maxVariables", raw.get("max_variables", MAX_VARIABLES))
        limit = int(_finite(max_variables, "maxVariables"))
        if limit < 1:
            raise GenomeError("maxVariables 必须为正")
        return cls(variables, tuple(Rule.from_dict(item) for item in rules_raw), max_variables=limit)

    @classmethod
    def from_json_text(cls, text: str) -> Genome:
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as error:
            raise GenomeError(f"基因组 JSON 解析失败：{error}") from error
        return cls.from_dict(raw)

    @classmethod
    def from_json_file(cls, path: Path | None = None) -> Genome:
        target = Path(path) if path is not None else DEFAULT_GENOME_PATH
        return cls.from_json_text(target.read_text(encoding="utf-8"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "sealed": True,
            "note": SEALED_NOTICE,
            "maxVariables": self.max_variables,
            "variables": [variable.to_dict() for variable in self.variables.values()],
            "rules": [rule.to_dict() for rule in self.rules],
        }

    def to_json_text(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n"

    def _validate(self) -> None:
        if not self.variables:
            raise GenomeError("基因组至少需要一个变量")
        if len(self.variables) > self.max_variables:
            raise GenomeError("变量数超过 maxVariables")
        for rule in self.rules:
            if rule.target not in self.variables:
                raise GenomeError(f"规则 {rule.id} 的 target 不在变量表里：{rule.target}")
            for condition in rule.when:
                if condition.kind == "variable" and condition.var not in self.variables:
                    raise GenomeError(f"规则 {rule.id} 的条件引用了未知变量：{condition.var}")

    # ---- 变量 -------------------------------------------------------------

    def names(self) -> dict[str, str]:
        return {identifier: variable.name for identifier, variable in self.variables.items()}

    def initial_values(self) -> dict[str, float]:
        return {identifier: variable.initial for identifier, variable in self.variables.items()}

    def add_variable(
        self,
        identifier: str | None = None,
        name: str | None = None,
        *,
        baseline: float = 0.0,
        initial: float | None = None,
        minimum: float = 0.0,
        maximum: float = 1.0,
        half_life_minutes: float | None = 240.0,
    ) -> Variable:
        """新增变量。名字优先用起名者给的，没有才回退到内置中文字典。"""
        if len(self.variables) >= self.max_variables:
            raise GenomeError(f"变量已达上限 {self.max_variables}")
        candidate = identifier.strip() if isinstance(identifier, str) else ""
        if not candidate:
            index = 1
            while f"custom_{index}" in self.variables:
                index += 1
            candidate = f"custom_{index}"
        if not _ID_PATTERN.fullmatch(candidate):
            raise GenomeError(f"变量 id 不合法：{candidate!r}")
        if candidate in self.variables:
            raise GenomeError(f"变量已存在：{candidate}")
        chosen = name.strip() if isinstance(name, str) and name.strip() else ""
        if not chosen:
            chosen = BUILTIN_NAMES.get(candidate, FALLBACK_NAME)
        elif len(chosen) > 24:
            raise GenomeError("变量中文名过长")
        variable = Variable.from_dict(
            {
                "id": candidate,
                "name": chosen,
                "baseline": baseline,
                "initial": baseline if initial is None else initial,
                "min": minimum,
                "max": maximum,
                "halfLifeMinutes": half_life_minutes,
            }
        )
        self.variables[variable.id] = variable
        return variable

    # ---- 数值 -------------------------------------------------------------

    def pure_decay(
        self, values: Mapping[str, float], elapsed_seconds: float
    ) -> dict[str, float]:
        """只做指数回归，不跑规则；用于与 affect_engine.decayed() 对拍。"""
        elapsed = max(0.0, float(elapsed_seconds))
        return {
            identifier: variable.decay(float(values.get(identifier, variable.initial)), elapsed)
            for identifier, variable in self.variables.items()
        }

    def integrate(
        self,
        values: Mapping[str, float],
        *,
        start: float,
        end: float,
        last_interaction: float | None = None,
        tz: tzinfo | None = None,
        use_rules: bool = True,
    ) -> dict[str, float]:
        """把状态从 start 精确推进到 end（可跨越规则翻转与上下限）。"""
        if end < start:
            raise GenomeError("end 不能早于 start")
        current = {
            identifier: variable.clip(float(values.get(identifier, variable.initial)))
            for identifier, variable in self.variables.items()
        }
        if not use_rules or end == start:
            return {
                identifier: variable.clip(current[identifier])
                for identifier, variable in self.variables.items()
            }
        thresholds = self._thresholds()
        windows = self._clock_windows()
        idle_marks = sorted(
            condition.minutes * 60.0
            for rule in self.rules
            for condition in rule.when
            if condition.kind == "idle"
        )
        moment = start
        segments = 0
        while end - moment > 0:
            segments += 1
            if segments > MAX_SEGMENTS:
                raise GenomeIntegrationError("积分分段过多：规则可能在阈值处自激")
            rates = self._rates(current, moment, last_interaction, tz)
            trajectories = {
                identifier: _Trajectory(current[identifier], variable, rates.get(identifier, 0.0))
                for identifier, variable in self.variables.items()
            }
            budget = end - moment
            step = budget
            for identifier, trajectory in trajectories.items():
                for threshold in thresholds.get(identifier, ()):
                    crossing = trajectory.crossing(threshold)
                    if crossing is not None and 1e-12 < crossing <= budget:
                        step = min(step, crossing)
            for window in windows:
                boundary = _next_window_boundary(window, moment, tz)
                if boundary is not None:
                    ahead = boundary - moment
                    if ahead > 1e-12:
                        step = min(step, ahead)
            if last_interaction is not None:
                for mark in idle_marks:
                    boundary = last_interaction + mark
                    ahead = boundary - moment
                    if ahead > 1e-12:
                        step = min(step, ahead)
            if step < PROGRESS_FLOOR:
                step = min(budget, PROGRESS_FLOOR)
            moment += step
            for identifier, trajectory in trajectories.items():
                variable = self.variables[identifier]
                current[identifier] = variable.clip(trajectory.at(step))
        return current

    def labels(
        self,
        *,
        at: float,
        last_interaction: float | None = None,
        tz: tzinfo | None = None,
    ) -> dict[str, Any]:
        """读取时按当下时钟现算的标签；不落盘。"""
        windows: dict[str, bool] = {}
        for condition in self._clock_windows():
            windows[condition.label] = _in_window(
                _minute_of_day(datetime.fromtimestamp(at, tz)), condition
            )
        idle_minutes = (
            0.0 if last_interaction is None else max(0.0, at - last_interaction) / 60.0
        )
        idle_marks = [condition.minutes for condition in self._idle_conditions()]
        quiet = any(windows.values())
        if idle_marks and idle_minutes >= max(idle_marks):
            quiet = True
        return {
            "windows": windows,
            "idle_minutes": round(idle_minutes, 3),
            "quiet": quiet,
            "clock": datetime.fromtimestamp(at, tz).strftime("%Y-%m-%d %H:%M"),
        }

    # ---- 内部 -------------------------------------------------------------

    def _thresholds(self) -> dict[str, set[float]]:
        thresholds: dict[str, set[float]] = {}
        for identifier, variable in self.variables.items():
            thresholds[identifier] = {variable.minimum, variable.maximum}
        for rule in self.rules:
            for condition in rule.when:
                if condition.kind == "variable" and condition.var in self.variables:
                    thresholds[condition.var].add(condition.value)
        return thresholds

    def _clock_windows(self) -> tuple[Condition, ...]:
        return tuple(
            condition
            for rule in self.rules
            for condition in rule.when
            if condition.kind == "clock"
        )

    def _idle_conditions(self) -> tuple[Condition, ...]:
        return tuple(
            condition
            for rule in self.rules
            for condition in rule.when
            if condition.kind == "idle"
        )

    def _rates(
        self,
        values: Mapping[str, float],
        at: float,
        last_interaction: float | None,
        tz: tzinfo | None,
    ) -> dict[str, float]:
        rates = self._rates_raw(values, at, last_interaction, tz)
        tied = self._tied(values)
        if not tied:
            return rates
        # 变量恰好压在条件阈值上：按当前运动方向取"刚跨过去"的那一侧，
        # 否则 `>=` 在相等时仍算成立，整段会用旧速率推进，结果与读取频率有关。
        nudged = dict(values)
        for identifier in tied:
            rate = rates.get(identifier, 0.0)
            if rate:
                nudged[identifier] = values[identifier] + math.copysign(TIE_EPS, rate)
        return self._rates_raw(nudged, at, last_interaction, tz)

    def _tied(self, values: Mapping[str, float]) -> set[str]:
        condition_thresholds = self._condition_thresholds()
        return {
            identifier
            for identifier, value in values.items()
            if any(
                abs(value - threshold) <= TIE_EPS
                for threshold in condition_thresholds.get(identifier, ())
            )
        }

    def _condition_thresholds(self) -> dict[str, tuple[float, ...]]:
        collected: dict[str, set[float]] = {}
        for rule in self.rules:
            for condition in rule.when:
                if condition.kind == "variable" and condition.var in self.variables:
                    collected.setdefault(condition.var, set()).add(condition.value)
        return {identifier: tuple(items) for identifier, items in collected.items()}

    def _rates_raw(
        self,
        values: Mapping[str, float],
        at: float,
        last_interaction: float | None,
        tz: tzinfo | None,
    ) -> dict[str, float]:
        rates: dict[str, float] = {}
        for rule in self.rules:
            if all(_holds(c, values, at, last_interaction, tz) for c in rule.when):
                rates[rule.target] = rates.get(rule.target, 0.0) + rule.per_minute / 60.0
        return rates


def _write_private(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    if temporary.exists() or temporary.is_symlink():
        temporary.unlink()
    handle = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    os.replace(temporary, path)


class GenomeState:
    """把一份基因组 + 数值落在一个私有目录里；读取不落盘，推进才落盘。"""

    def __init__(
        self,
        root: Path,
        genome: Genome | None = None,
        *,
        clock: Callable[[], float] = time.time,
        tz: tzinfo | None = None,
    ) -> None:
        data_root = Path(root)
        if not data_root.is_absolute() or ".." in data_root.parts:
            raise GenomeError("必须是绝对、无 .. 的私有目录")
        if any(path.is_symlink() for path in (data_root, *data_root.parents)):
            raise GenomeError("拒绝符号链接目录")
        info = data_root.stat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700
        ):
            raise GenomeError("必须是本人拥有、权限 0700 的目录")
        self.root = data_root
        self.path = data_root / STATE_FILE
        self.clock = clock
        self.tz = tz
        self.genome = genome or Genome.default()
        self._builtin_ids: frozenset[str] = frozenset(self.genome.variables)
        self.load_warning: str | None = None
        self.last_interaction: float | None = None
        self.saved_at = self._now()
        self._values = self.genome.initial_values()
        self._load()

    def _now(self) -> float:
        now = self.clock()
        if not math.isfinite(now) or now < 0:
            raise GenomeError("时钟必须是有限的 UTC 秒")
        return now

    # ---- 读 ---------------------------------------------------------------

    def read(self, now: float | None = None) -> Snapshot:
        """按时间把数值推进到 now 再返回，但**不落盘**。"""
        moment = self._now() if now is None else float(now)
        values = self.genome.integrate(
            self._values,
            start=self.saved_at,
            end=max(self.saved_at, moment),
            last_interaction=self.last_interaction,
            tz=self.tz,
        )
        return Snapshot(
            values,
            self.genome.labels(at=moment, last_interaction=self.last_interaction, tz=self.tz),
            moment,
            self.saved_at,
        )

    # ---- 写 ---------------------------------------------------------------

    def advance(self, now: float | None = None, *, interacted: bool = False) -> Snapshot:
        """推进到 now 并落盘；interacted=True 时重置无交互计时。"""
        moment = self._now() if now is None else float(now)
        snapshot = self.read(moment)
        self._values = dict(snapshot.values)
        self.saved_at = max(self.saved_at, moment)
        if interacted:
            self.last_interaction = moment
        self._save()
        return Snapshot(snapshot.values, snapshot.labels, moment, self.saved_at)

    def add_variable(
        self, identifier: str | None = None, name: str | None = None, **kwargs: Any
    ) -> Variable:
        variable = self.genome.add_variable(identifier, name, **kwargs)
        self._values.setdefault(variable.id, variable.initial)
        self._save()
        return variable

    # ---- 落盘 -------------------------------------------------------------

    def _save(self) -> None:
        payload = {
            "schema": SCHEMA,
            "sealed": True,
            "saved_at": self.saved_at,
            "last_interaction": self.last_interaction,
            "values": self._values,
            "custom": {
                identifier: variable.to_dict()
                for identifier, variable in self.genome.variables.items()
                if identifier not in self._builtin_ids
            },
        }
        _write_private(self.path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

    def _load(self) -> None:
        """坏 JSON / 缺字段不让整个状态读不进来：退到初值并记一条警告。"""
        if not self.path.exists():
            return
        if self.path.is_symlink():
            self.load_warning = "状态文件是符号链接，已忽略"
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise GenomeError("状态文件顶层不是对象")
        except (OSError, ValueError) as error:
            self.load_warning = f"状态文件无法读取，已回退初值：{error}"
            return
        custom = raw.get("custom")
        if isinstance(custom, dict):
            for identifier, definition in custom.items():
                if identifier in self.genome.variables or not isinstance(definition, dict):
                    continue
                if len(self.genome.variables) >= self.genome.max_variables:
                    self.load_warning = "自造变量超过上限，多余的已跳过"
                    break
                restored = dict(definition)
                restored["id"] = identifier
                # 旧存档没有中文名：补内置字典，字典没有才用兜底名。
                if not isinstance(restored.get("name"), str) or not restored["name"].strip():
                    restored["name"] = BUILTIN_NAMES.get(identifier, FALLBACK_NAME)
                try:
                    self.genome.variables[identifier] = Variable.from_dict(restored)
                except GenomeError:
                    self.load_warning = f"自造变量 {identifier} 定义损坏，已跳过"
        saved_at = raw.get("saved_at")
        if isinstance(saved_at, (int, float)) and not isinstance(saved_at, bool):
            if math.isfinite(float(saved_at)) and float(saved_at) >= 0:
                self.saved_at = float(saved_at)
        last = raw.get("last_interaction")
        if isinstance(last, (int, float)) and not isinstance(last, bool):
            if math.isfinite(float(last)) and float(last) >= 0:
                self.last_interaction = float(last)
        values = raw.get("values")
        if isinstance(values, dict):
            for identifier, variable in self.genome.variables.items():
                candidate = values.get(identifier)
                if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
                    if math.isfinite(float(candidate)):
                        self._values[identifier] = variable.clip(float(candidate))
        self._values = {key: value for key, value in self._values.items() if key in self.genome.variables}


# 内置默认基因组。必须与 packaging/sealed/affect-genome.json 逐字段一致（测试断言）。
# 前 10 个变量是 affect_engine.py 的参照答案：基线/上下限/半衰期逐项对齐。
BUILTIN_GENOME: dict[str, Any] = {
    "schema": SCHEMA,
    "sealed": True,
    "note": SEALED_NOTICE,
    "maxVariables": MAX_VARIABLES,
    "variables": [
        {
            "id": "valence",
            "name": "情绪效价",
            "baseline": 0.1,
            "initial": 0.1,
            "min": -1.0,
            "max": 1.0,
            "halfLifeMinutes": 180.0,
        },
        {
            "id": "arousal",
            "name": "唤醒度",
            "baseline": 0.2,
            "initial": 0.2,
            "min": 0.0,
            "max": 1.0,
            "halfLifeMinutes": 30.0,
        },
        {
            "id": "dominance",
            "name": "掌控感",
            "baseline": 0.6,
            "initial": 0.6,
            "min": 0.0,
            "max": 1.0,
            "halfLifeMinutes": 240.0,
        },
        {
            "id": "irritation",
            "name": "恼火",
            "baseline": 0.0,
            "initial": 0.0,
            "min": 0.0,
            "max": 1.0,
            "halfLifeMinutes": 240.0,
        },
        {
            "id": "amusement",
            "name": "被逗乐",
            "baseline": 0.0,
            "initial": 0.0,
            "min": 0.0,
            "max": 1.0,
            "halfLifeMinutes": 30.0,
        },
        {
            "id": "concern",
            "name": "关切",
            "baseline": 0.0,
            "initial": 0.0,
            "min": 0.0,
            "max": 1.0,
            "halfLifeMinutes": 120.0,
        },
        {
            "id": "pride",
            "name": "得意",
            "baseline": 0.0,
            "initial": 0.0,
            "min": 0.0,
            "max": 1.0,
            "halfLifeMinutes": 180.0,
        },
        {
            "id": "hurt",
            "name": "受伤",
            "baseline": 0.0,
            "initial": 0.0,
            "min": 0.0,
            "max": 1.0,
            "halfLifeMinutes": 480.0,
        },
        {
            "id": "grudge",
            "name": "积怨",
            "baseline": 0.0,
            "initial": 0.0,
            "min": 0.0,
            "max": 1.0,
            "halfLifeMinutes": 30240.0,
        },
        {
            "id": "known_repetition",
            "name": "重复提问记忆",
            "baseline": 0.0,
            "initial": 0.0,
            "min": 0.0,
            "max": 1.0,
            "halfLifeMinutes": 60.0,
        },
        {
            "id": "energy",
            "name": "精力",
            "baseline": 70.0,
            "initial": 70.0,
            "min": 0.0,
            "max": 100.0,
            "halfLifeMinutes": 720.0,
        },
        {
            "id": "loneliness",
            "name": "孤独感",
            "baseline": 20.0,
            "initial": 20.0,
            "min": 0.0,
            "max": 100.0,
            "halfLifeMinutes": 240.0,
        },
        {
            "id": "attachment",
            "name": "依恋",
            "baseline": 40.0,
            "initial": 40.0,
            "min": 0.0,
            "max": 100.0,
            "halfLifeMinutes": 4320.0,
        },
    ],
    "rules": [
        {
            "id": "lonely_drain_energy",
            "target": "energy",
            "perMinute": -1.5,
            "when": [{"var": "loneliness", "op": ">=", "value": 70.0}],
            "note": "孤独感高企时精力每分钟掉 1.5，直到下限。",
        },
        {
            "id": "rested_grow_attachment",
            "target": "attachment",
            "perMinute": 0.8,
            "when": [
                {"var": "energy", "op": ">=", "value": 70.0},
                {"var": "grudge", "op": "<=", "value": 0.05},
            ],
            "note": "精力足且没有未解心结时，依恋每分钟 +0.8，直到上限。",
        },
        {
            "id": "quiet_hours_rest",
            "target": "energy",
            "perMinute": 0.8,
            "when": [
                {
                    "clock": "window",
                    "start": "23:00",
                    "end": "07:00",
                    "label": "安静时段",
                }
            ],
            "note": "睡眠时段按分钟缓慢恢复精力。",
        },
        {
            "id": "quiet_hours_calm_loneliness",
            "target": "loneliness",
            "perMinute": -0.6,
            "when": [
                {
                    "clock": "window",
                    "start": "23:00",
                    "end": "07:00",
                    "label": "安静时段",
                }
            ],
            "note": "睡眠时段孤独感缓慢回落。",
        },
        {
            "id": "idle_loneliness_creep",
            "target": "loneliness",
            "perMinute": 0.4,
            "when": [{"idleMinutes": 90.0}],
            "note": "超过 90 分钟没有交互，孤独感慢慢上来。",
        },
    ],
}
