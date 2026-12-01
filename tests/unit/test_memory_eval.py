"""Memory exam (scripts/memory_eval.py) on a fictional corpus with a fake embedder.

Nothing here touches the network or real memory: the corpus, the questions and
the "embedding model" (synonyms share a dimension) are all made up.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import os
import stat
import sys
import tempfile
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("memory_eval", ROOT / "scripts" / "memory_eval.py")
assert spec is not None and spec.loader is not None
memory_eval: Any = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = memory_eval
spec.loader.exec_module(memory_eval)
memory_eval._packaging_on_path()  # pyright: ignore[reportPrivateUsage]
sm: Any = importlib.import_module("semantic_memory")
product_memory: Any = importlib.import_module("product_memory")
inner_loop: Any = importlib.import_module("inner_loop")

CONCEPTS: tuple[tuple[str, ...], ...] = (
    ("猫", "cat", "kitten", "喵星人"),
    ("咖啡", "coffee", "拿铁", "latte"),
    ("天水", "hometown", "老家", "故乡"),
    ("跑步", "running", "jog", "马拉松"),
    ("过敏", "allergy", "allergic"),
)

# Fictional corpus (no real person or data).
FACTS = {
    "cat": "我的猫叫墨墨",
    "coffee": "我每天早上喝一杯拿铁",
    "home": "我老家在天水",
    "run": "我周末喜欢去跑步",
    "allergy": "我对花生过敏",
    "car": "我的车是蓝色的",
}
EVENTS = {
    "vet": "上周带猫去打了疫苗",
    "machine": "咖啡机又坏了，要找人修",
    "marathon": "下个月要跑马拉松",
    "review": "项目评审会改到周三下午",
}
QUESTIONS: list[tuple[str, str, str, list[str], bool]] = [
    ("product", "字面", "拿铁", ["coffee"], True),
    ("product", "字面", "花生过敏", ["allergy"], True),
    ("product", "同义改写", "我养的喵星人叫什么", ["cat"], True),
    ("product", "同义改写", "我的故乡是哪里", ["home"], True),
    ("product", "中英跨语言", "what is my cat's name", ["cat"], True),
    ("product", "中英跨语言", "morning coffee habit", ["coffee"], True),
    ("product", "中英跨语言", "do I have any food allergy", ["allergy"], True),
    ("product", "无答案", "我的护照号码是多少", [], True),
    ("product", "无答案", "favorite movie", [], True),
    ("mind", "字面", "评审会", ["review"], True),
    ("mind", "字面", "马拉松", ["marathon"], True),
    ("mind", "同义改写", "家里的拿铁机器出毛病", ["machine"], True),
    ("mind", "中英跨语言", "vet visit for the kitten", ["vet"], True),
    ("mind", "中英跨语言", "jog race next month", ["marathon"], True),
    ("mind", "无答案", "银行卡密码", [], True),
    ("product", "字面", "蓝色", ["car"], False),  # unconfirmed: excluded by default
]


def concept_vector(text: str) -> list[float]:
    lowered = text.casefold()
    vector = [0.0] * 1024
    for dim, words in enumerate(CONCEPTS):
        if any(word in lowered for word in words):
            vector[dim] = 1.0
    vector[500 + int(hashlib.sha256(lowered.encode()).hexdigest(), 16) % 500] = 0.1
    return vector


class FakeClient:
    def __init__(self, model: str) -> None:
        self._model = model
        self._usage: Any = sm.Usage()
        self.fail = False

    @property
    def model(self) -> str:
        return self._model

    @property
    def usage(self) -> Any:
        return self._usage

    def embed(self, texts: Sequence[str], *, timeout: float) -> list[list[float]]:
        if self.fail:
            raise sm.SemanticError("network")
        self._usage.embed_tokens += sum(len(t) for t in texts)
        return [concept_vector(t) for t in texts]

    def rerank(
        self, query: str, documents: Sequence[str], *, top_n: int, timeout: float
    ) -> list[tuple[int, float]]:
        self._usage.rerank_tokens += len(query) + sum(len(d) for d in documents)
        q = concept_vector(query)
        scores = [sum(a * b for a, b in zip(q, concept_vector(d), strict=True)) for d in documents]
        return sorted(enumerate(scores), key=lambda p: -p[1])[:top_n]


@pytest.fixture
def corpus() -> Iterator[tuple[Path, dict[str, str]]]:
    sm.reset()
    with tempfile.TemporaryDirectory(dir=Path.home()) as name:
        root = Path(name)
        root.chmod(0o700)
        store = product_memory.MemoryStore(root / "memory.db")
        ids = {key: str(store.add(text, "fixture", key)["id"]) for key, text in FACTS.items()}
        mind = inner_loop.MindStore(root)
        for key, text in EVENTS.items():
            entry = mind.ingest("conversation", {"text": text}, source="sir")
            ids[key] = "mind:entries:" + str(entry["id"])
        yield root, ids
    sm.reset()


def write_questions(root: Path, ids: dict[str, str]) -> Path:
    items = [
        {
            "id": f"q{number:02d}",
            "corpus": corpus,
            "type": kind,
            "question": question,
            "expected_ids": [ids[key] for key in expected],
            "confirmed": confirmed,
        }
        for number, (corpus, kind, question, expected, confirmed) in enumerate(QUESTIONS, 1)
    ]
    path = root / "exam.json"
    path.write_text(json.dumps({"format": memory_eval.FORMAT, "items": items}, ensure_ascii=False))
    return path


def test_run_scores_all_strategies_on_fictional_exam(
    corpus: tuple[Path, dict[str, str]], capsys: pytest.CaptureFixture[str]
) -> None:
    root, ids = corpus
    sm.set_client_factory(FakeClient)
    out = root / "result.json"
    code = memory_eval.main(
        [
            "run",
            "--questions",
            str(write_questions(root, ids)),
            "--data-root",
            str(root),
            "--json-out",
            str(out),
        ]
    )
    assert code == 0
    printed = capsys.readouterr().out
    assert "Recall@5" in printed and "hybrid_rerank" in printed
    report = json.loads(out.read_text())
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600
    assert report["questions"] == 15
    assert report["index"]["status"] == "ok" and report["index"]["embedded"] == 10
    s = report["strategies"]
    assert set(s) == {"fts", "semantic", "hybrid", "hybrid_rerank"}
    for metrics in s.values():
        assert {"recall_at_5", "mrr", "no_answer_false_recall"} <= set(metrics)
        assert {"avg_latency_ms", "query_tokens"} <= set(metrics)
        assert metrics["answerable"] == 12 and metrics["no_answer"] == 3
    assert s["fts"]["recall_at_5"] <= 0.5
    assert s["fts"]["query_tokens"] == 0
    assert s["fts"]["recall_by_type"]["字面"] == 1.0
    for name in ("hybrid", "hybrid_rerank"):
        assert s[name]["recall_at_5"] == 1.0
        assert s[name]["mrr"] >= 0.9
        # Vectors add no no-answer hits; lexical "我的" bigram overlap is FTS5's own.
        assert s[name]["no_answer_false_recall"] == s["fts"]["no_answer_false_recall"]
        assert s[name]["query_tokens"] > 0
    assert s["semantic"]["recall_by_type"]["中英跨语言"] == 1.0
    assert s["semantic"]["no_answer_false_recall"] == 0.0
    assert report["per_item"]["q08"]["hybrid"] == report["per_item"]["q08"]["fts"]
    assert report["per_item"]["q05"]["hybrid"][0] == ids["cat"]
    assert "q16" not in report["per_item"]


def test_cloud_failure_marks_semantic_unavailable_but_fts_still_scored(
    corpus: tuple[Path, dict[str, str]], capsys: pytest.CaptureFixture[str]
) -> None:
    root, ids = corpus
    client = FakeClient("text-embedding-v4")
    client.fail = True

    def factory(model: str) -> FakeClient:
        return client

    sm.set_client_factory(factory)
    report = memory_eval.run(
        write_questions(root, ids),
        root,
        strategies=["fts", "hybrid"],
        k=5,
        include_unconfirmed=True,
        model=None,
    )
    assert report["questions"] == 16
    assert report["strategies"]["fts"]["status"] == "ok"
    assert report["strategies"]["hybrid"] == {"status": "unavailable", "code": "network"}
    assert "unavailable" in memory_eval.table(report)


def test_build_writes_private_unconfirmed_templates_without_model_calls(
    corpus: tuple[Path, dict[str, str]],
) -> None:
    root, ids = corpus

    def factory(model: str) -> FakeClient:
        raise AssertionError("build must not call a model")

    sm.set_client_factory(factory)
    out = root / "candidates.json"
    argv = ["build", "--data-root", str(root), "--out", str(out), "--sample", "3"]
    assert memory_eval.main(argv) == 0
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600
    payload = json.loads(out.read_text())
    items = payload["items"]
    assert payload["format"] == memory_eval.FORMAT
    assert {i["type"] for i in items} == set(memory_eval.TYPES)
    assert all(i["confirmed"] is False for i in items)
    literal = [i for i in items if i["type"] == "字面"]
    assert len(literal) == 6 and all(i["question"] for i in literal)
    assert all(i["question"] == "" for i in items if i["type"] != "字面")
    assert {e for i in items for e in i["expected_ids"]} <= set(ids.values())
    assert memory_eval.load_items(out, include_unconfirmed=False) == []
    with pytest.raises(ValueError, match="已存在"):
        memory_eval.build(root, out, 3, 1)
    with pytest.raises(SystemExit):
        memory_eval.main(argv)  # same refusal, but as a clean CLI error, not a traceback
    assert memory_eval.build(root, out, 3, 1, force=True)["items"]  # explicit overwrite


def test_missing_or_wrong_data_root_never_creates_a_database(
    corpus: tuple[Path, dict[str, str]], capsys: pytest.CaptureFixture[str]
) -> None:
    """P2-C: a mistyped --data-root must fail loudly, never grade an empty corpus."""
    root, ids = corpus
    sm.set_client_factory(FakeClient)
    empty = root / "typo"
    empty.mkdir(mode=0o700)
    questions = write_questions(root, ids)
    with pytest.raises(ValueError, match="memory.db"):
        memory_eval.run(
            questions, empty, strategies=["fts"], k=5, include_unconfirmed=True, model=None
        )
    assert list(empty.iterdir()) == []  # nothing was created
    with pytest.raises(ValueError, match="不是已存在的数据目录"):
        memory_eval.build(root / "absent", root / "out.json", 2, 1)
    assert not (root / "absent").exists()
    assert not (root / "out.json").exists()
    # Both subcommands surface it as an argparse error (SystemExit), not a traceback.
    for argv in (
        ["run", "--questions", str(questions), "--data-root", str(empty), "--strategies", "fts"],
        ["build", "--data-root", str(empty), "--out", str(root / "out.json")],
    ):
        with pytest.raises(SystemExit):
            memory_eval.main(argv)
    assert "memory.db" in capsys.readouterr().err
    assert list(empty.iterdir()) == []


def test_json_out_refuses_to_overwrite_without_force(
    corpus: tuple[Path, dict[str, str]], capsys: pytest.CaptureFixture[str]
) -> None:
    """P2-C: a private result file is never silently replaced or clobbered."""
    root, ids = corpus
    sm.set_client_factory(FakeClient)
    questions = write_questions(root, ids)
    out = root / "result.json"
    argv = [
        "run",
        "--questions",
        str(questions),
        "--data-root",
        str(root),
        "--strategies",
        "fts",
        "--json-out",
        str(out),
    ]
    assert memory_eval.main(argv) == 0
    first = out.read_text()
    with pytest.raises(SystemExit):
        memory_eval.main(argv)  # O_EXCL: no traceback, no overwrite
    assert "已存在" in capsys.readouterr().err
    assert out.read_text() == first
    assert memory_eval.main(argv + ["--force"]) == 0  # explicit overwrite allowed
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600
