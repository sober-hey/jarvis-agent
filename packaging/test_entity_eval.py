"""Tests for scripts/entity_eval.py and scripts/entity_ledger_report.py.

Covers: gold-set integrity, strict/lenient matching, metric edge cases,
"unavailable -> skipped, never 0" semantics, verdict boundary maths, and the
read-only ledger aggregation. Real GLiNER/model calls are never made here.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"


def _load(module_name: str, filename: str) -> Any:
    path = SCRIPTS / filename
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


EVAL = _load("entity_eval_under_test", "entity_eval.py")
LEDGER = _load("entity_ledger_report_under_test", "entity_ledger_report.py")
VERDICT = _load("gliner_verdict_under_test", "gliner_verdict.py")


def _private_tmpdir() -> tempfile.TemporaryDirectory[str]:
    tmp: tempfile.TemporaryDirectory[str] = tempfile.TemporaryDirectory(
        prefix="entity-eval-test-"
    )
    Path(tmp.name).chmod(0o700)
    return tmp


def _gold_row(rid: str, text: str, *entities: tuple[str, str]) -> dict[str, Any]:
    return {
        "id": rid,
        "text": text,
        "entities": [{"text": value, "label": label} for value, label in entities],
        "tags": [],
    }


# ---------------------------------------------------------------------------
# Gold set
# ---------------------------------------------------------------------------


class GoldSetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.rows = EVAL.load_gold(EVAL.GOLD_PATH)

    def test_at_least_80_sentences(self) -> None:
        self.assertGreaterEqual(len(self.rows), 80)

    def test_ids_unique(self) -> None:
        ids = [row["id"] for row in self.rows]
        self.assertEqual(len(ids), len(set(ids)))

    def test_validate_gold_clean(self) -> None:
        self.assertEqual(EVAL.validate_gold(self.rows), [])

    def test_label_coverage(self) -> None:
        counts: dict[str, int] = {}
        for row in self.rows:
            for entity in row["entities"]:
                counts[entity["label"]] = counts.get(entity["label"], 0) + 1
        minimum = {
            "person": 10,
            "title": 30,
            "location": 50,
            "org": 25,
            "time": 60,
            "event": 25,
        }
        for label, floor in minimum.items():
            with self.subTest(label=label):
                self.assertGreaterEqual(counts.get(label, 0), floor)

    def test_tags_coverage(self) -> None:
        tags: dict[str, int] = {}
        for row in self.rows:
            for tag in row.get("tags", []):
                tags[tag] = tags.get(tag, 0) + 1
        self.assertGreaterEqual(tags.get("dialect", 0), 8)
        self.assertGreaterEqual(tags.get("trap", 0), 3)

    def test_required_surface_forms_present(self) -> None:
        corpus = "\n".join(row["text"] for row in self.rows)
        for needle in (
            "天水",
            "秦州区",
            "兰州",
            "阿克苏拜城县",
            "王老师",
            "我妈",
            "单位",
            "学校",
            "周三",
            "下个月",
            "明年三月",
            "考试",
            "入职",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, corpus)

    def test_gold_labels_are_canonical(self) -> None:
        seen = {e["label"] for row in self.rows for e in row["entities"]}
        self.assertTrue(seen <= set(EVAL.LABELS), f"非规范标签: {sorted(seen - set(EVAL.LABELS))}")

    def test_validator_catches_broken_rows(self) -> None:
        broken = [
            _gold_row("x1", "测试者住在天水", ("测试者", "person")),
            _gold_row("x1", "兰州下雨了", ("兰州", "location")),
            _gold_row("x2", "没有这个实体", ("不存在", "person")),
            _gold_row("x3", "王老师的车", ("王老师", "teacher")),
            _gold_row("x4", "甘肃天水秦州区", ("甘肃天水", "location"), ("天水秦州", "location")),
        ]
        problems = EVAL.validate_gold(broken)
        joined = "\n".join(problems)
        self.assertIn("id 重复", joined)
        self.assertIn("不在原文中", joined)
        self.assertIn("非法标签", joined)
        self.assertIn("实体重叠", joined)


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------


class MatchingTests(unittest.TestCase):
    def _score(self, gold: list[dict[str, Any]], preds: list[list[dict[str, Any]]], *, lenient: bool):
        return EVAL.score(gold, preds, lenient=lenient)["raw"]

    def test_exact_match_full_score(self) -> None:
        gold = [_gold_row("t1", "测试者在天水", ("测试者", "person"))]
        preds = [[{"text": "测试者", "label": "person"}]]
        raw = self._score(gold, preds, lenient=False)
        self.assertEqual((raw["tp"], raw["fp"], raw["fn"]), (1, 0, 0))

    def test_over_long_span_fails_strict_but_passes_lenient(self) -> None:
        gold = [_gold_row("t1", "测试者住在甘肃天水", ("测试者", "person"))]
        preds = [[{"text": "测试者住在甘肃天水", "label": "person"}]]
        strict = self._score(gold, preds, lenient=False)
        self.assertEqual((strict["tp"], strict["fp"], strict["fn"]), (0, 1, 1))
        lenient = self._score(gold, preds, lenient=True)
        self.assertEqual((lenient["tp"], lenient["fp"], lenient["fn"]), (1, 0, 0))

    def test_label_mismatch_is_fp_and_fn(self) -> None:
        gold = [_gold_row("t1", "王老师来了", ("王老师", "title"))]
        preds = [[{"text": "王老师", "label": "person"}]]
        result = EVAL.score(gold, preds, lenient=False)
        self.assertEqual(result["raw"]["tp"], 0)
        self.assertEqual(result["raw"]["fp"], 1)
        self.assertEqual(result["raw"]["fn"], 1)
        # 没有预测出 title：title 的精确率分母为 0 -> None，召回为 0
        self.assertIsNone(result["labels"]["title"]["precision"])
        self.assertEqual(result["labels"]["title"]["recall"], 0.0)
        self.assertEqual(result["labels"]["person"]["raw"]["fp"], 1)

    def test_duplicate_predictions_count_once_as_tp(self) -> None:
        gold = [_gold_row("t1", "去兰州", ("兰州", "location"))]
        preds = [
            [
                {"text": "兰州", "label": "location"},
                {"text": "兰州", "label": "location"},
            ]
        ]
        raw = self._score(gold, preds, lenient=False)
        self.assertEqual(raw["tp"], 1)
        self.assertEqual(raw["fp"], 1)

    def test_position_policy_ignores_label(self) -> None:
        gold = [_gold_row("t1", "王老师来了", ("王老师", "title"))]
        preds = [[{"text": "王老师", "label": "person"}]]
        pos = EVAL.score(gold, preds, label_policy="position")["raw"]
        self.assertEqual((pos["tp"], pos["fp"], pos["fn"]), (1, 0, 0))
        strict = EVAL.score(gold, preds)["raw"]
        self.assertEqual((strict["tp"], strict["fp"], strict["fn"]), (0, 1, 1))

    def test_position_policy_counts_unlabeled_prediction(self) -> None:
        gold = [_gold_row("t1", "去兰州", ("兰州", "location"))]
        preds = [[{"text": "兰州", "label": None}]]
        pos = EVAL.score(gold, preds, label_policy="position")["raw"]
        self.assertEqual((pos["tp"], pos["fp"], pos["fn"]), (1, 0, 0))
        strict = EVAL.score(gold, preds)["raw"]
        self.assertEqual((strict["tp"], strict["fp"], strict["fn"]), (0, 1, 1))

    def test_unknown_label_policy_raises(self) -> None:
        gold = [_gold_row("t1", "去兰州", ("兰州", "location"))]
        with self.assertRaises(ValueError):
            EVAL.score(gold, [[]], label_policy="loose")

    def test_blank_prediction_is_ignored(self) -> None:
        gold = [_gold_row("t1", "去兰州", ("兰州", "location"))]
        preds = [[{"text": "  ", "label": "location"}]]
        raw = self._score(gold, preds, lenient=False)
        self.assertEqual((raw["tp"], raw["fp"], raw["fn"]), (0, 0, 1))


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


class MetricsTests(unittest.TestCase):
    def test_zero_denominators_are_none_not_zero(self) -> None:
        out = EVAL.metrics(0, 0, 0)
        self.assertIsNone(out["precision"])
        self.assertIsNone(out["recall"])
        self.assertIsNone(out["f1"])

    def test_no_true_positives(self) -> None:
        out = EVAL.metrics(0, 3, 0)
        self.assertEqual(out["precision"], 0.0)
        self.assertIsNone(out["recall"])
        self.assertIsNone(out["f1"])

    def test_half(self) -> None:
        out = EVAL.metrics(1, 1, 1)
        self.assertAlmostEqual(out["precision"] or 0.0, 0.5)
        self.assertAlmostEqual(out["recall"] or 0.0, 0.5)
        self.assertAlmostEqual(out["f1"] or 0.0, 0.5)


# ---------------------------------------------------------------------------
# Unavailable -> skipped (never 0)
# ---------------------------------------------------------------------------


class SpanStatsTests(unittest.TestCase):
    """跨度长度诊断：整句聚成一个跨度是中文抽取的主要失效模式。"""

    def test_long_clause_spans_are_flagged(self) -> None:
        preds = [
            [{"text": "周四下午我陪测试者去市医院做体检", "label": "time"}],
            [{"text": "兰州", "label": "location"}],
            [{"text": "测试者住在甘肃天水", "label": "person"}],
        ]
        stats = EVAL.span_stats(preds)
        self.assertEqual(stats["count"], 3)
        # 只有 15 字符那句算「过长」，8 字符整句同样是失效模式但落在阈值上
        self.assertEqual(stats["long_share"], round(1 / 3, 4))
        self.assertEqual(stats["max"], 15)
        self.assertEqual(stats["median"], 8)

    def test_empty_predictions_have_no_lengths(self) -> None:
        stats = EVAL.span_stats([[], []])
        self.assertEqual(stats["count"], 0)
        self.assertIsNone(stats["median"])
        self.assertIsNone(stats["long_share"])

    def test_blank_text_does_not_count(self) -> None:
        stats = EVAL.span_stats([[{"text": "   ", "label": "person"}]])
        self.assertEqual(stats["count"], 0)

    def test_mean_span_of_gold(self) -> None:
        gold = [{"entities": [{"text": "测试者", "label": "person"}, {"text": "兰州", "label": "location"}]}]
        self.assertEqual(EVAL._mean_span(gold), 2.0)
        self.assertIsNone(EVAL._mean_span([{"entities": []}]))


class UnavailableTests(unittest.TestCase):
    def test_gliner_missing_is_skipped_not_zero(self) -> None:
        def boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
            raise EVAL.Unavailable("GLiNER 未安装")

        with mock.patch.object(EVAL, "predictor_gliner", boom):
            result = EVAL.run(
                EVAL.GOLD_PATH,
                ["gliner"],
                data_root=None,
                threshold=0.5,
                with_zh_labels=False,
            )
        self.assertEqual(result["predictors"]["gliner"]["status"], "skipped")
        self.assertEqual(result["verdict"]["decision"], "数据不足")
        self.assertIn("跳过（GLiNER 未安装）", result["markdown"])
        rows = [
            line for line in result["markdown"].splitlines() if line.startswith("| gliner |")
        ]
        self.assertTrue(rows, "报告缺少 GLiNER 行")
        self.assertNotIn("0.000", rows[0])

    def test_unexpected_error_is_also_skipped(self) -> None:
        tmp = _private_tmpdir()
        self.addCleanup(tmp.cleanup)

        def boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("模型路由不可用")

        with mock.patch.object(EVAL, "predictor_dsflash", boom):
            result = EVAL.run(
                EVAL.GOLD_PATH,
                ["dsflash"],
                data_root=Path(tmp.name),
                threshold=0.5,
                with_zh_labels=False,
            )
        self.assertEqual(result["predictors"]["dsflash"]["status"], "skipped")
        self.assertIn("模型路由不可用", result["markdown"])

    def test_missing_data_root_skips_model_predictors(self) -> None:
        result = EVAL.run(
            EVAL.GOLD_PATH,
            ["distiller", "dsflash"],
            data_root=None,
            threshold=0.5,
            with_zh_labels=False,
        )
        for name in ("distiller", "dsflash"):
            with self.subTest(name=name):
                self.assertEqual(result["predictors"][name]["status"], "skipped")
                self.assertIn("--data-root", result["predictors"][name]["reason"])

    def test_zero_predictors_is_an_error(self) -> None:
        with self.assertRaises(SystemExit):
            EVAL.run(
                EVAL.GOLD_PATH, [], data_root=None, threshold=0.5, with_zh_labels=False
            )


# ---------------------------------------------------------------------------
# Verdict rules (fixed thresholds)
# ---------------------------------------------------------------------------


class VerdictTests(unittest.TestCase):
    def test_keep_when_within_tolerance_and_only_share_ok(self) -> None:
        verdict = EVAL.judge(0.60, 0.64, {"rate": 0.10, "correct": 5, "only": 50})
        self.assertEqual(verdict["decision"], "保留")

    def test_boundary_exactly_zero_point_zero_five_keeps(self) -> None:
        verdict = EVAL.judge(0.55, 0.60, {"rate": 0.10, "correct": 1, "only": 10})
        self.assertEqual(verdict["decision"], "保留")

    def test_below_tolerance_uninstalls(self) -> None:
        verdict = EVAL.judge(0.5499, 0.60, {"rate": 0.60, "correct": 30, "only": 50})
        self.assertEqual(verdict["decision"], "建议卸载")

    def test_only_share_below_ten_percent_uninstalls(self) -> None:
        verdict = EVAL.judge(0.70, 0.60, {"rate": 0.099, "correct": 99, "only": 1000})
        self.assertEqual(verdict["decision"], "建议卸载")

    def test_missing_only_stats_uninstalls(self) -> None:
        verdict = EVAL.judge(0.70, 0.60, None)
        self.assertEqual(verdict["decision"], "建议卸载")
        self.assertIn("10%", verdict["reason"])

    def test_missing_dsflash_f1_is_insufficient_data(self) -> None:
        verdict = EVAL.judge(0.70, None, None)
        self.assertEqual(verdict["decision"], "数据不足")

    def test_only_correct_rate(self) -> None:
        gold = [
            _gold_row("t1", "测试者去兰州", ("测试者", "person"), ("兰州", "location")),
        ]
        contender = [
            [
                {"text": "测试者", "label": "person"},
                {"text": "兰州", "label": "location"},
                {"text": "瞎编", "label": "person"},
            ]
        ]
        baseline = [[{"text": "测试者", "label": "person"}]]
        stats = EVAL.only_correct_rate(gold, contender, baseline)
        self.assertEqual(stats["only"], 2)
        self.assertEqual(stats["correct"], 1)
        self.assertAlmostEqual(stats["rate"] or 0.0, 0.5)

    def test_only_correct_rate_without_only_entities(self) -> None:
        gold = [_gold_row("t1", "测试者", ("测试者", "person"))]
        contender = [[{"text": "测试者", "label": "person"}]]
        baseline = [[{"text": "测试者", "label": "person"}]]
        stats = EVAL.only_correct_rate(gold, contender, baseline)
        self.assertEqual(stats["only"], 0)
        self.assertIsNone(stats["rate"])


# ---------------------------------------------------------------------------
# Label mapping
# ---------------------------------------------------------------------------


class LabelMappingTests(unittest.TestCase):
    def test_english_labels_map_to_canonical(self) -> None:
        self.assertEqual(EVAL.GLINER_LABEL_MAP["person"], ("person", "title"))
        self.assertEqual(EVAL.GLINER_LABEL_MAP["date"], ("time",))
        self.assertEqual(EVAL.GLINER_LABEL_MAP["organization"], ("org",))
        self.assertEqual(EVAL.GLINER_LABEL_MAP["project"], ())

    def test_unmapped_label_has_no_canonical(self) -> None:
        self.assertNotIn("disease", EVAL.GLINER_LABEL_MAP)

    def test_zh_labels_map_to_canonical(self) -> None:
        self.assertEqual(set(EVAL.GLINER_ZH_LABELS.values()), set(EVAL.LABELS))


# ---------------------------------------------------------------------------
# Ledger report
# ---------------------------------------------------------------------------


def _record(
    counts: dict[str, int],
    *,
    created: str = "2026-10-28T09:00:00+00:00",
    available: bool = True,
    hist: dict[str, int] | None = None,
) -> dict[str, Any]:
    features: dict[str, Any] = {"gliner_available": available, **counts}
    if hist is not None:
        features["gliner_label_histogram"] = hist
    return {"created_at": created, "task": "entity_extraction", "features": features}


class LedgerAggregateTests(unittest.TestCase):
    def test_totals_ratios_and_days(self) -> None:
        records = [
            _record(
                {
                    "current_count": 4,
                    "gliner_count": 2,
                    "overlap_count": 1,
                    "gliner_only_count": 1,
                    "current_only_count": 3,
                },
                hist={"person": 2},
            ),
            _record(
                {
                    "current_count": 2,
                    "gliner_count": 2,
                    "overlap_count": 2,
                    "gliner_only_count": 0,
                    "current_only_count": 0,
                },
                created="2026-10-29T10:00:00+00:00",
                hist={"person": 1, "location": 1},
            ),
            _record({}, available=False, created=""),
            _record(
                {
                    "current_count": 0,
                    "gliner_count": 0,
                    "overlap_count": 0,
                    "gliner_only_count": 0,
                    "current_only_count": 0,
                },
                created="2026-10-29T11:00:00+00:00",
            ),
        ]
        out = LEDGER.aggregate(records, since=None, until=None)["summary"]
        self.assertEqual(out["batches"], 4)
        self.assertEqual(out["gliner_available_batches"], 3)
        self.assertEqual(out["gliner_unavailable_batches"], 1)
        self.assertEqual(out["batches_without_any_entity"], 1)
        self.assertEqual(out["totals"]["current_count"], 6)
        self.assertEqual(out["totals"]["gliner_count"], 4)
        self.assertEqual(out["totals"]["overlap_count"], 3)
        self.assertEqual(out["ratios"]["overlap_of_gliner"], 0.75)
        self.assertEqual(out["ratios"]["overlap_of_current"], 0.5)
        self.assertEqual(out["label_histogram"], {"person": 3, "location": 1})
        self.assertEqual(out["per_day"]["2026-10-28"]["batches"], 1)
        self.assertEqual(out["per_day"]["2026-10-29"]["batches"], 2)
        self.assertEqual(out["per_day"]["未知"]["batches"], 1)

    def test_window_filter(self) -> None:
        records = [
            _record({"current_count": 1}, created="2026-10-01T00:00:00+00:00"),
            _record({"current_count": 2}, created="2026-10-15T00:00:00+00:00"),
        ]
        out = LEDGER.aggregate(records, since="2026-10-10", until="2026-10-20")["summary"]
        self.assertEqual(out["batches"], 1)
        self.assertEqual(out["totals"]["current_count"], 2)

    def test_missing_root_is_skipped(self) -> None:
        result = LEDGER.build(None, since=None, until=None, limit=10)
        self.assertEqual(result["status"], "skipped")
        self.assertIn("跳过", result["markdown"])

    def test_missing_db_is_skipped_with_reason(self) -> None:
        tmp = _private_tmpdir()
        self.addCleanup(tmp.cleanup)
        result = LEDGER.build(Path(tmp.name), since=None, until=None, limit=10)
        self.assertEqual(result["status"], "skipped")
        self.assertIn("不存在", result["reason"])

    def test_reads_real_ledger_records(self) -> None:
        import learning_ledger

        tmp = _private_tmpdir()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        with mock.patch.dict(os.environ, {"JARVIS_LEARNING_MODE": "shadow"}):
            for counts in (
                {
                    "current_count": 3,
                    "gliner_count": 2,
                    "overlap_count": 1,
                    "gliner_only_count": 1,
                    "current_only_count": 2,
                },
                {
                    "current_count": 1,
                    "gliner_count": 1,
                    "overlap_count": 1,
                    "gliner_only_count": 0,
                    "current_only_count": 0,
                },
            ):
                learning_ledger.record_judgment(
                    root,
                    task="entity_extraction",
                    label="compared",
                    features={"gliner_available": True, **counts},
                    source="shadow",
                    input_text="fixture text",
                )
        result = LEDGER.build(root, since=None, until=None, limit=100)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["summary"]["batches"], 2)
        self.assertEqual(result["summary"]["totals"]["overlap_count"], 2)
        self.assertIn("线上无法判断", result["markdown"])

    def test_root_may_read_ledger_owned_by_other_uid(self) -> None:
        import stat as stat_mod

        import learning_ledger

        tmp = _private_tmpdir()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        with mock.patch.dict(os.environ, {"JARVIS_LEARNING_MODE": "shadow"}):
            learning_ledger.record_judgment(
                root,
                task="entity_extraction",
                label="compared",
                features={"gliner_available": True},
                source="shadow",
                input_text="x",
            )
        fake = mock.Mock()
        fake.st_mode = stat_mod.S_IFREG | 0o600
        fake.st_uid = 4242
        fake.st_nlink = 1
        with mock.patch.object(Path, "lstat", return_value=fake):
            with mock.patch.object(os, "geteuid", return_value=0):
                problem, _ = LEDGER.probe_ledger(root)
        self.assertIsNone(problem)

    def test_non_root_cannot_read_foreign_ledger(self) -> None:
        import stat as stat_mod

        tmp = _private_tmpdir()
        self.addCleanup(tmp.cleanup)
        fake = mock.Mock()
        fake.st_mode = stat_mod.S_IFREG | 0o600
        fake.st_uid = 4242
        fake.st_nlink = 1
        with mock.patch.object(Path, "lstat", return_value=fake):
            with mock.patch.object(os, "geteuid", return_value=992):
                with mock.patch.object(os, "getuid", return_value=992):
                    problem, _ = LEDGER.probe_ledger(Path(tmp.name))
        self.assertIsNotNone(problem)
        self.assertIn("uid", problem or "")

    def test_markdown_states_correctness_limit(self) -> None:
        records = [_record({"current_count": 1, "gliner_count": 1})]
        result = {
            "status": "ok",
            "data_root": "/tmp/x",
            "summary": LEDGER.aggregate(records, since=None, until=None)["summary"],
        }
        markdown = LEDGER.render_markdown(result)
        self.assertIn("线上无法判断", markdown)
        self.assertNotIn("/var/lib/jarvis", markdown)


# ---------------------------------------------------------------------------
# Verdict report assembly
# ---------------------------------------------------------------------------


class VerdictReportTests(unittest.TestCase):
    def _eval_result(self, decision: str, reason: str = "两条门槛都过") -> dict[str, Any]:
        return {
            "markdown": "## 金标表\n\n| gliner | ok |",
            "verdict": {"decision": decision, "reason": reason},
            "predictors": {},
        }

    def _ledger_result(self) -> dict[str, Any]:
        return {"status": "ok", "markdown": "## 线上影子期汇总\n\n- 批次：3"}

    def test_thresholds_match_eval_script(self) -> None:
        self.assertEqual(VERDICT.F1_TOLERANCE, EVAL.VERDICT_F1_MARGIN)
        self.assertEqual(VERDICT.ONLY_CORRECT_FLOOR, EVAL.VERDICT_ONLY_CORRECT_MIN)

    def test_fixed_rules_are_spelled_out(self) -> None:
        text = VERDICT.render(
            "2026-11-03",
            eval_result=self._eval_result("保留"),
            ledger_result=self._ledger_result(),
        )
        self.assertIn("0.05", text)
        self.assertIn("10%", text)
        self.assertIn("两条同时满足", text)
        self.assertIn("数据不足", text)

    def test_keep_decision_omits_uninstall_steps(self) -> None:
        text = VERDICT.render(
            "2026-11-03",
            eval_result=self._eval_result("保留"),
            ledger_result=self._ledger_result(),
        )
        self.assertNotIn("pip uninstall", text)
        self.assertIn("本次不满足卸载条件", text)

    def test_uninstall_decision_embeds_reversible_steps(self) -> None:
        text = VERDICT.render(
            "2026-11-03",
            eval_result=self._eval_result("建议卸载", "F1 低于 ds-flash-0.05"),
            ledger_result=self._ledger_result(),
        )
        self.assertIn("gliner.conf", text)
        self.assertIn("pip uninstall -y gliner", text)
        self.assertIn("/var/tmp/engine-venv.bak-gliner-1951", text)
        self.assertIn("models--urchade--gliner_multi-v2.1", text)
        self.assertIn("回滚", text)
        self.assertIn("F1 低于 ds-flash-0.05", text)

    def test_span_diagnostics_pass_through_from_eval_markdown(self) -> None:
        result = self._eval_result("建议卸载")
        result["markdown"] = "## 跨度长度诊断\n\n| gliner | 69 | 11 | 0.78 |"
        text = VERDICT.render(
            "2026-11-03",
            eval_result=result,
            ledger_result=self._ledger_result(),
        )
        self.assertIn("跨度长度诊断", text)
        self.assertIn("| gliner | 69 | 11 | 0.78 |", text)

    def test_eval_error_is_reported_as_skipped(self) -> None:
        text = VERDICT.render(
            "2026-11-03",
            eval_result=None,
            ledger_result=self._ledger_result(),
            eval_error="Unavailable: GLiNER 未安装",
        )
        self.assertIn("跳过：评测未完成", text)
        self.assertNotIn("pip uninstall", text)

    def test_missing_ledger_is_reported_as_skipped(self) -> None:
        text = VERDICT.render(
            "2026-11-03",
            eval_result=self._eval_result("数据不足"),
            ledger_result=None,
            ledger_error="ledger 库文件不存在",
        )
        self.assertIn("跳过：ledger 库文件不存在", text)


# ---------------------------------------------------------------------------
# GLiNER 单次加载复用
# ---------------------------------------------------------------------------


class _FakeModel:
    def __init__(self, owner: _FakeExtractor) -> None:
        self.owner = owner

    def predict_entities(self, text: str, labels: list[str], threshold: float) -> list[dict[str, Any]]:
        self.owner.seen.append((text, tuple(labels), threshold))
        return [{"text": text[:6], "label": labels[0], "score": 0.9}]


class _FakeExtractor:
    instances: list[_FakeExtractor] = []
    load_calls = 0

    def __init__(self, threshold: float = 0.3, labels: Any = None) -> None:
        type(self).instances.append(self)
        self.threshold = threshold
        self.labels = tuple(labels) if labels else ("person", "location")
        self._model = _FakeModel(self)
        self.seen: list[tuple[str, tuple[str, ...], float]] = []

    def _load(self) -> bool:
        type(self).load_calls += 1
        return True

    def extract(self, text: str) -> list[dict[str, Any]]:
        return [{"text": text[:6], "label": self.labels[0], "score": 0.9}]


class _FakeEntityExtractor:
    _DEFAULT_LABELS = ("person", "organization", "location", "date", "event")
    GlinerExtractor = _FakeExtractor


class GlinerReuseTests(unittest.TestCase):
    def setUp(self) -> None:
        _FakeExtractor.instances = []
        _FakeExtractor.load_calls = 0
        EVAL._GLINER_CACHE.clear()
        self._modules = mock.patch.dict(sys.modules, {"entity_extractor": _FakeEntityExtractor})
        self._modules.start()
        self.addCleanup(self._modules.stop)
        self.addCleanup(EVAL._GLINER_CACHE.clear)
        self.gold = [_gold_row("s1", "测试者周三去兰州参加考试", ("测试者", "person"))]

    def test_both_label_sets_share_one_model_load(self) -> None:
        first = EVAL.predictor_gliner(self.gold, threshold=0.3, zh_labels=False)
        second = EVAL.predictor_gliner(self.gold, threshold=0.3, zh_labels=True)

        self.assertEqual(_FakeExtractor.load_calls, 1)
        self.assertEqual(len(_FakeExtractor.instances), 1)
        self.assertFalse(first["model_reused"])
        self.assertTrue(second["model_reused"])
        self.assertEqual(second["load_seconds"], 0.0)
        self.assertIsNotNone(first["load_seconds"])

    def test_second_label_set_reuses_loaded_model(self) -> None:
        EVAL.predictor_gliner(self.gold, threshold=0.3, zh_labels=False)
        EVAL.predictor_gliner(self.gold, threshold=0.3, zh_labels=True)
        extractor = _FakeExtractor.instances[0]
        # 两轮都落在同一个模型对象上；标签是推理入参，第二次不需要重新加载
        self.assertEqual(len(extractor.seen), 2)
        self.assertEqual(extractor.seen[0][1], _FakeEntityExtractor._DEFAULT_LABELS)
        self.assertEqual(extractor.seen[1][1], tuple(EVAL.GLINER_ZH_LABELS))
        self.assertEqual(extractor.seen[1][2], 0.3)

    def test_long_text_truncated_before_zh_prediction(self) -> None:
        long_gold = [_gold_row("s2", "甲" * (EVAL.GLINER_MAX_INPUT_CHARS + 50), ("甲", "person"))]
        EVAL.predictor_gliner(long_gold, threshold=0.3, zh_labels=True)
        seen_text = _FakeExtractor.instances[0].seen[0][0]
        self.assertEqual(len(seen_text), EVAL.GLINER_MAX_INPUT_CHARS)

    def test_zh_mapping_produces_canonical_labels(self) -> None:
        result = EVAL.predictor_gliner(self.gold, threshold=0.3, zh_labels=True)
        self.assertEqual(result["preds"][0][0]["label"], "person")
        self.assertEqual(result["preds"][0][0]["raw_label"], "人名")


if __name__ == "__main__":
    unittest.main()
