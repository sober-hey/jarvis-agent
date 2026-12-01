"""封存件 affect_genome 的验收测试；不接线、不影响任何生产路径。

覆盖：与 affect_engine.decayed() 的参照答案对拍、慢变量积分与调用频率无关、
上下限钳制、自造变量上限与落盘往返、坏 JSON 容错、起名优先于内置字典、
默认基因组与 JSON 文件逐字段一致、以及"生产代码一处都不许 import"的封存扫描。
"""

from __future__ import annotations

import json
import math
import random
import tempfile
import unittest
from datetime import timedelta, timezone
from pathlib import Path

import affect_engine as affect
from sealed import affect_genome as genome_module
from sealed.affect_genome import (
    BUILTIN_GENOME,
    BUILTIN_NAMES,
    DEFAULT_GENOME_PATH,
    FALLBACK_NAME,
    Genome,
    GenomeError,
    GenomeState,
    Variable,
)

CST = timezone(timedelta(hours=8))
# 2023-11-15 06:13:20 +08:00，落在默认基因组的"安静时段"（23:00-07:00）里。
QUIET_MOMENT = 1_700_000_000.0
REFERENCE_IDS = (
    "valence",
    "arousal",
    "dominance",
    "irritation",
    "amusement",
    "concern",
    "pride",
    "hurt",
    "grudge",
    "known_repetition",
)
REPO_ROOT = Path(__file__).resolve().parent.parent


def private_root() -> tempfile.TemporaryDirectory[str]:
    return tempfile.TemporaryDirectory(prefix="jarvis-affect-genome-")


class ReferenceAnswerTests(unittest.TestCase):
    """迁移不许改变性格：衰减必须与 affect_engine.decayed() 逐位一致。"""

    def test_variable_table_matches_affect_engine_constants(self) -> None:
        genome = Genome.default()
        for key, base in affect.MOOD_BASELINES.items():
            variable = genome.variables[key]
            self.assertEqual(variable.baseline, base, key)
            self.assertEqual(variable.initial, base, key)
            self.assertEqual(variable.half_life_seconds, affect.HALF_LIVES[key], key)
        self.assertEqual(genome.variables["valence"].minimum, -1.0)
        self.assertEqual(genome.variables["valence"].maximum, 1.0)
        for key in REFERENCE_IDS:
            if key == "valence":
                continue
            self.assertEqual(genome.variables[key].minimum, 0.0, key)
            self.assertEqual(genome.variables[key].maximum, 1.0, key)
        self.assertEqual(
            genome.variables["grudge"].half_life_seconds, affect.GRUDGE_HALF_LIFE
        )
        self.assertEqual(genome.variables["known_repetition"].half_life_seconds, 3600.0)

    def test_decay_matches_reference_for_random_states(self) -> None:
        genome = Genome.default()
        rng = random.Random(20261030)
        elapsed_choices = (0.0, 1.0, 37.5, 600.0, 3600.0, 86400.0, 21 * 86400.0)
        worst = 0.0
        for _ in range(400):
            state = affect.AffectState(
                updated_at=0.0,
                trait_at=0.0,
                mood={key: rng.uniform(-1.0, 1.0) for key in affect.MOOD_BASELINES},
                grudge=rng.uniform(0.0, 1.0),
                known_repetition=rng.uniform(0.0, 1.0),
            )
            elapsed = rng.choice(elapsed_choices)
            reference = affect.decayed(state, elapsed)
            values = {
                **state.mood,
                "grudge": state.grudge,
                "known_repetition": state.known_repetition,
            }
            mine = genome.pure_decay(values, elapsed)
            for key in affect.MOOD_BASELINES:
                worst = max(worst, abs(reference.mood[key] - mine[key]))
            worst = max(
                worst,
                abs(reference.grudge - mine["grudge"]),
                abs(reference.known_repetition - mine["known_repetition"]),
            )
        self.assertLess(worst, 1e-9)

    def test_decay_formula_is_closed_form(self) -> None:
        variable = Genome.default().variables["valence"]
        value = 0.8
        half_life = variable.half_life_seconds
        self.assertAlmostEqual(
            variable.decay(value, half_life), variable.baseline + (value - variable.baseline) / 2
        )
        self.assertEqual(variable.decay(value, -5.0), value)


class FrequencyIndependenceTests(unittest.TestCase):
    """慢规则必须按时间积分：每秒读一次与隔一小时读一次结果一致。"""

    def _seeded(self) -> dict[str, float]:
        values = Genome.default().initial_values()
        values["loneliness"] = 95.0
        values["energy"] = 75.0
        return values

    def _run(self, values: dict[str, float], step: float, span: float) -> dict[str, float]:
        genome = Genome.default()
        current = dict(values)
        moment = QUIET_MOMENT
        end = QUIET_MOMENT + span
        while moment < end:
            nxt = min(end, moment + step)
            current = genome.integrate(
                current, start=moment, end=nxt, last_interaction=QUIET_MOMENT, tz=CST
            )
            moment = nxt
        return current

    def test_one_second_and_one_hour_cadence_agree(self) -> None:
        values = self._seeded()
        fine = self._run(values, 1.0, 5400.0)
        coarse = self._run(values, 3600.0, 5400.0)
        for key, value in fine.items():
            self.assertAlmostEqual(value, coarse[key], delta=1e-8, msg=key)

    def test_frequency_independence_holds_across_rule_flips(self) -> None:
        """这段里规则至少翻转 3 次：孤独感跌破 70、安静时段结束、精力回升。"""
        values = self._seeded()
        fine = self._run(values, 1.0, 6 * 3600.0)
        coarse = self._run(values, 1800.0, 6 * 3600.0)
        self.assertGreater(abs(fine["energy"] - 75.0), 1.0)
        for key, value in fine.items():
            self.assertAlmostEqual(value, coarse[key], delta=1e-7, msg=key)

    def test_slow_rule_accumulates_minutes_not_calls(self) -> None:
        genome = Genome.from_dict(
            {
                "variables": [
                    {"id": "drive", "name": "驱动", "baseline": 0.0, "initial": 0.0,
                     "min": 0.0, "max": 100.0, "halfLifeMinutes": 1e12},
                ],
                "rules": [{"id": "always", "target": "drive", "perMinute": 2.0, "when": []}],
            }
        )
        one_shot = genome.integrate({"drive": 0.0}, start=1000.0, end=2800.0)
        stepwise = {"drive": 0.0}
        moment = 1000.0
        while moment < 2800.0:
            stepwise = genome.integrate(stepwise, start=moment, end=moment + 1.0)
            moment += 1.0
        # 30 分钟 × 2.0/分钟 ≈ 60；按分钟积分与按秒读取一致，若按"调用次数"累加则 1800 次会得到 3600。
        self.assertAlmostEqual(one_shot["drive"], 60.0, delta=0.05)
        self.assertAlmostEqual(stepwise["drive"], one_shot["drive"], delta=1e-6)
        one_hour = genome.integrate({"drive": 0.0}, start=1000.0, end=4600.0)
        self.assertEqual(one_hour["drive"], 100.0)  # 60 分钟 × 2.0 = 120，被上限钳到 100。


class ClampTests(unittest.TestCase):
    def test_upper_bound_never_exceeded(self) -> None:
        genome = Genome.from_dict(
            {
                "variables": [
                    {"id": "mood", "name": "心情", "baseline": 0.5, "initial": 0.5,
                     "min": 0.0, "max": 1.0, "halfLifeMinutes": 60000.0},
                ],
                "rules": [{"id": "rise", "target": "mood", "perMinute": 5.0, "when": []}],
            }
        )
        values = genome.integrate({"mood": 0.5}, start=0.0, end=86400.0)
        self.assertEqual(values["mood"], 1.0)

    def test_lower_bound_never_exceeded(self) -> None:
        genome = Genome.from_dict(
            {
                "variables": [
                    {"id": "mood", "name": "心情", "baseline": 0.5, "initial": 0.5,
                     "min": 0.0, "max": 1.0, "halfLifeMinutes": 60000.0},
                ],
                "rules": [{"id": "drop", "target": "mood", "perMinute": -5.0, "when": []}],
            }
        )
        values = genome.integrate({"mood": 0.5}, start=0.0, end=86400.0)
        self.assertEqual(values["mood"], 0.0)

    def test_held_at_bound_stays_put(self) -> None:
        genome = Genome.from_dict(
            {
                "variables": [
                    {"id": "mood", "name": "心情", "baseline": 1.0, "initial": 1.0,
                     "min": 0.0, "max": 1.0, "halfLifeMinutes": 60000.0},
                ],
                "rules": [{"id": "rise", "target": "mood", "perMinute": 5.0, "when": []}],
            }
        )
        values = genome.integrate({"mood": 1.0}, start=0.0, end=7200.0)
        self.assertEqual(values["mood"], 1.0)

    def test_out_of_range_input_is_clipped_before_integration(self) -> None:
        genome = Genome.default()
        values = genome.integrate(
            {"valence": 5.0}, start=0.0, end=0.0, use_rules=False
        )
        self.assertEqual(values["valence"], 1.0)


class CustomVariableTests(unittest.TestCase):
    def test_name_from_author_beats_builtin_dictionary(self) -> None:
        genome = Genome.default()
        variable = genome.add_variable("longing", "牵念")
        self.assertEqual(variable.name, "牵念")
        self.assertNotEqual(variable.name, BUILTIN_NAMES["longing"])

    def test_missing_name_falls_back_to_builtin_dictionary(self) -> None:
        genome = Genome.default()
        self.assertEqual(genome.add_variable("curiosity").name, BUILTIN_NAMES["curiosity"])

    def test_unknown_id_without_name_uses_generic_fallback(self) -> None:
        genome = Genome.default()
        self.assertEqual(genome.add_variable("mystery_thing").name, FALLBACK_NAME)
        self.assertEqual(genome.add_variable().id.count("custom_"), 1)

    def test_cap_is_enforced(self) -> None:
        genome = Genome.from_dict(
            {
                "maxVariables": 2,
                "variables": [
                    {"id": "a", "name": "甲", "baseline": 0.0, "initial": 0.0,
                     "min": 0.0, "max": 1.0, "halfLifeMinutes": 60.0},
                ],
            }
        )
        genome.add_variable("b")
        with self.assertRaises(GenomeError):
            genome.add_variable("c")

    def test_duplicate_id_rejected(self) -> None:
        genome = Genome.default()
        with self.assertRaises(GenomeError):
            genome.add_variable("valence")
        with self.assertRaises(GenomeError):
            genome.add_variable("Bad-Id")


class SnapshotTests(unittest.TestCase):
    def test_custom_variable_survives_reload(self) -> None:
        with private_root() as folder:
            root = Path(folder).resolve()
            first = GenomeState(root, clock=lambda: QUIET_MOMENT, tz=CST)
            created = first.add_variable(
                "longing", "牵念", baseline=10.0, initial=30.0,
                minimum=0.0, maximum=100.0, half_life_minutes=1e12,
            )
            self.assertEqual(created.name, "牵念")
            first.advance(QUIET_MOMENT + 60.0)
            second = GenomeState(root, clock=lambda: QUIET_MOMENT + 60.0, tz=CST)
            self.assertIn("longing", second.genome.variables)
            self.assertEqual(second.genome.variables["longing"].name, "牵念")
            self.assertAlmostEqual(second.read().values["longing"], 30.0, places=6)

    def test_old_save_without_chinese_name_is_backfilled(self) -> None:
        with private_root() as folder:
            root = Path(folder).resolve()
            payload = {
                "schema": genome_module.SCHEMA,
                "saved_at": QUIET_MOMENT,
                "last_interaction": None,
                "values": {"longing": 12.0},
                "custom": {
                    "longing": {
                        "id": "longing",
                        "baseline": 0.0,
                        "initial": 12.0,
                        "min": 0.0,
                        "max": 100.0,
                        "halfLifeMinutes": 120.0,
                    },
                    "mystery": {
                        "id": "mystery",
                        "baseline": 0.0,
                        "initial": 0.0,
                        "min": 0.0,
                        "max": 100.0,
                        "halfLifeMinutes": 120.0,
                    },
                },
            }
            (root / genome_module.STATE_FILE).write_text(
                json.dumps(payload), encoding="utf-8"
            )
            state = GenomeState(root, clock=lambda: QUIET_MOMENT, tz=CST)
            self.assertEqual(state.genome.variables["longing"].name, BUILTIN_NAMES["longing"])
            self.assertEqual(state.genome.variables["mystery"].name, FALLBACK_NAME)

    def test_broken_json_falls_back_to_initial_values(self) -> None:
        with private_root() as folder:
            root = Path(folder).resolve()
            (root / genome_module.STATE_FILE).write_text("{not json at all", encoding="utf-8")
            state = GenomeState(root, clock=lambda: QUIET_MOMENT, tz=CST)
            self.assertIsNotNone(state.load_warning)
            self.assertEqual(state.read().values, state.genome.initial_values())
            # 坏文件之后仍能正常落盘
            state.advance(QUIET_MOMENT + 30.0)
            reloaded = GenomeState(root, clock=lambda: QUIET_MOMENT + 30.0, tz=CST)
            self.assertIsNone(reloaded.load_warning)

    def test_partial_state_file_keeps_readable_values(self) -> None:
        with private_root() as folder:
            root = Path(folder).resolve()
            (root / genome_module.STATE_FILE).write_text(
                json.dumps({"saved_at": QUIET_MOMENT, "values": {"valence": 0.4, "nope": 9}}),
                encoding="utf-8",
            )
            state = GenomeState(root, clock=lambda: QUIET_MOMENT, tz=CST)
            self.assertAlmostEqual(state.read().values["valence"], 0.4, places=9)
            self.assertNotIn("nope", state.read().values)

    def test_labels_are_computed_at_read_and_never_persisted(self) -> None:
        with private_root() as folder:
            root = Path(folder).resolve()
            state = GenomeState(root, clock=lambda: QUIET_MOMENT, tz=CST)
            snapshot = state.advance(QUIET_MOMENT, interacted=True)
            self.assertTrue(snapshot.labels["quiet"])
            self.assertTrue(snapshot.labels["windows"]["安静时段"])
            stored = json.loads((root / genome_module.STATE_FILE).read_text(encoding="utf-8"))
            self.assertNotIn("labels", stored)
            self.assertNotIn("quiet", json.dumps(stored, ensure_ascii=False))
            daytime = QUIET_MOMENT + 6 * 3600.0  # 12:13 +08:00
            self.assertFalse(state.read(daytime).labels["windows"]["安静时段"])

    def test_read_does_not_write_state_file(self) -> None:
        with private_root() as folder:
            root = Path(folder).resolve()
            state = GenomeState(root, clock=lambda: QUIET_MOMENT, tz=CST)
            state.read(QUIET_MOMENT + 900.0)
            self.assertFalse((root / genome_module.STATE_FILE).exists())

    def test_state_root_must_be_private(self) -> None:
        with private_root() as folder:
            root = Path(folder).resolve()
            root.chmod(0o755)
            try:
                with self.assertRaises(GenomeError):
                    GenomeState(root, clock=lambda: QUIET_MOMENT, tz=CST)
            finally:
                root.chmod(0o700)


class GenomeFileTests(unittest.TestCase):
    def test_builtin_genome_matches_json_file_field_by_field(self) -> None:
        on_disk = json.loads(DEFAULT_GENOME_PATH.read_text(encoding="utf-8"))
        self.assertTrue(DEFAULT_GENOME_PATH.exists())
        self.assertEqual(on_disk, BUILTIN_GENOME)
        self.assertEqual(Genome.from_json_file().to_dict(), Genome.default().to_dict())

    def test_json_file_is_canonical_serialization(self) -> None:
        self.assertEqual(
            DEFAULT_GENOME_PATH.read_text(encoding="utf-8"), Genome.default().to_json_text()
        )

    def test_reference_variables_present_in_file(self) -> None:
        genome = Genome.from_json_file()
        for key in REFERENCE_IDS:
            self.assertIn(key, genome.variables)
        self.assertGreaterEqual(len(genome.rules), 3)


class BadGenomeTests(unittest.TestCase):
    def test_invalid_json_raises_without_partial_state(self) -> None:
        with self.assertRaises(GenomeError):
            Genome.from_json_text("{")
        with self.assertRaises(GenomeError):
            Genome.from_dict({"variables": []})

    def test_rule_target_must_exist(self) -> None:
        with self.assertRaises(GenomeError):
            Genome.from_dict(
                {
                    "variables": [
                        {"id": "a", "name": "甲", "baseline": 0.0, "initial": 0.0,
                         "min": 0.0, "max": 1.0, "halfLifeMinutes": 60.0},
                    ],
                    "rules": [{"id": "ghost", "target": "b", "perMinute": 1.0, "when": []}],
                }
            )

    def test_baseline_outside_bounds_rejected(self) -> None:
        with self.assertRaises(GenomeError):
            Variable.from_dict(
                {"id": "a", "name": "甲", "baseline": 5.0, "initial": 0.0,
                 "min": 0.0, "max": 1.0, "halfLifeMinutes": 60.0}
            )


class SealTests(unittest.TestCase):
    """封存：生产代码一处都不许 import 它。"""

    SEALED_DIR = Path(genome_module.__file__).resolve().parent
    # 只豁免"它自己"、"它所在子包的 __init__"和"它的测试"这三个文件；
    # 其余非测试 .py 按文本扫描，连"提及"都不许，比只查 import 更严。
    EXEMPT_FILES = {
        Path(genome_module.__file__).resolve(),
        (SEALED_DIR / "__init__.py").resolve(),
        Path(__file__).resolve(),
    }

    def _production_files(self) -> list[Path]:
        found: list[Path] = []
        for directory in ("packaging", "src"):
            base = REPO_ROOT / directory
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*.py")):
                parts = path.parts
                if "__pycache__" in parts or ".venv" in parts:
                    continue
                if path.resolve() in self.EXEMPT_FILES:
                    continue
                if path.name.startswith("test_") or path.name.endswith("_test.py"):
                    continue
                if "tests" in path.parts:
                    continue
                found.append(path)
        return found

    def test_scan_actually_covers_the_tree(self) -> None:
        files = self._production_files()
        self.assertGreater(len(files), 50)
        self.assertIn(REPO_ROOT / "packaging" / "affect_engine.py", files)
        self.assertNotIn(REPO_ROOT / "packaging" / "affect_genome.py", files)
        # 封存件在子包里（packaging/sealed/），顶层没有同名产品模块。
        self.assertNotIn(Path(genome_module.__file__).resolve(), files)

    def test_sealed_package_holds_only_the_module(self) -> None:
        # 豁免范围固定：子包里只有 __init__.py 与封存模块本身，新增文件会立刻让测试变红。
        self.assertEqual(self.SEALED_DIR.name, "sealed")
        self.assertEqual(self.SEALED_DIR.parent.name, "packaging")
        self.assertEqual(
            sorted(p.name for p in self.SEALED_DIR.glob("*.py")),
            ["__init__.py", "affect_genome.py"],
        )

    def test_no_production_file_imports_the_sealed_module(self) -> None:
        offenders = [
            str(path.relative_to(REPO_ROOT))
            for path in self._production_files()
            if "affect_genome" in path.read_text(encoding="utf-8", errors="replace")
        ]
        self.assertEqual(offenders, [])

    def test_module_declares_itself_sealed(self) -> None:
        self.assertIn("封存件", genome_module.__doc__ or "")
        self.assertIn("JARVIS 的定位是管家", genome_module.__doc__ or "")
        self.assertEqual(BUILTIN_GENOME["sealed"], True)


if __name__ == "__main__":
    unittest.main()
