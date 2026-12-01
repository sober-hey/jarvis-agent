"""`jarvis why` reads the spine DB under an explicit root."""

from __future__ import annotations

from pathlib import Path

import spine_cli

from jarvis.spine import Rule, RuleSet, Store, decide


def make_run(root: Path) -> int:
    path = root / "state" / "spine" / "spine.db"
    path.parent.mkdir(parents=True)
    store = Store(path)
    rule = Rule(
        name="watch",
        when_source="github",
        when_types=("repo.updated",),
        backend="task",
        to="worker",
        cwd="/tmp",
        access="read",
        prompt="do",
    )
    facts, value = decide(
        store.view,
        {
            "type": "event",
            "event": {"source": "github", "key": "k", "type": "repo.updated", "subject": "a/b"},
        },
        "2026-11-14T12:00:00+08:00",
        RuleSet(version=1, rules=(rule,)),
    )
    store.commit(lambda _view: facts, at="2026-11-14T12:00:00+08:00")
    run_id = int(value["runs"][0])
    store.close()
    return run_id


def test_why_cli(tmp_path: Path, capsys) -> None:
    run_id = make_run(tmp_path)
    assert spine_cli.main(["--root", str(tmp_path), str(run_id)]) == 0
    assert f"第 {run_id} 轮" in capsys.readouterr().out


def test_card_list_and_answer(tmp_path: Path, capsys) -> None:
    run_id = make_run(tmp_path)
    store = Store(tmp_path / "state" / "spine" / "spine.db")
    try:
        from spine_cards import CardService

        card = CardService(store).open_for_run(
            run_id,
            {"title": "要不要继续？", "text": "K0 成功", "options": ["继续", "暂停"]},
            now="2026-11-14T12:00:00+08:00",
        )
    finally:
        store.close()
    assert spine_cli.card_main(["list", "--root", str(tmp_path)]) == 0
    assert f"#{card['id']}" in capsys.readouterr().out
    assert spine_cli.card_main(["answer", str(card["id"]), "继续", "--root", str(tmp_path)]) == 0
    assert "answered" in capsys.readouterr().out or "runs" in capsys.readouterr().out


def test_missing_ledger(tmp_path: Path, capsys) -> None:
    assert spine_cli.main(["--root", str(tmp_path), "1"]) == 2
    assert "找不到控制面账本" in capsys.readouterr().err
