"""迁移脚本 scripts/migrate_internal_split.py 的契约测试（P4 S4.5）。

覆盖：复制计数、旧账本状态、绝不删行、幂等、备份、running 跳过、outreach 历史不动、
以及 P0 三道拦截的第二道防线（内部单误写进 Sir 账本也到不了 Sir）。
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import sqlite3
import sys

import pytest

import task_workers as tw


def _load_migrate():
    # scripts/ 里有一个 jarvis.py，插到 sys.path 前面会遮蔽真正的 jarvis 包
    # （packaging/spine_cards 等 import jarvis.spine 会 ModuleNotFoundError）。
    # 所以只追加到末尾，让 packaging 始终优先。
    scripts = pathlib.Path(__file__).resolve().parent.parent / "scripts"
    if str(scripts) not in sys.path:
        sys.path.append(str(scripts))
    import migrate_internal_split  # noqa: PLC0415

    return migrate_internal_split


@pytest.fixture()
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_TASK_LEDGER_DB", str(tmp_path / "task-ledger.db"))
    monkeypatch.setenv("JARVIS_INTERNAL_LEDGER_DB", str(tmp_path / "internal-ledger.db"))
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    (tmp_path / "engine-home").mkdir(mode=0o700)
    return tmp_path


def seed(ledger, channel, state, *, msg_id, attempt=False, effect=False) -> str:
    tid = tw.submit(ledger, msg_id, f"任务 {msg_id}", channel)
    if state == "running":
        ledger.start_attempt(tid, f"a-{msg_id}")
    else:
        with ledger.transaction() as db:
            db.execute("UPDATE tasks SET state=? WHERE task_id=?", (state, tid))
    if attempt:
        with ledger.transaction() as db:
            db.execute("INSERT INTO task_attempts(attempt_id,task_id,revision,state,dispatched_at)"
                       " VALUES(?,?,1,'completed',?)", (f"done-{msg_id}", tid, 1.0))
    if effect:
        with ledger.transaction() as db:
            db.execute("INSERT INTO task_effects(effect_key,task_id,revision,kind,irrecoverable,"
                       "state,at) VALUES(?,?,1,'web_post',1,'committed',?)",
                       (f"k-{msg_id}", tid, 1.0))
    return tid


def rows(path, table) -> int:
    with sqlite3.connect(path) as db:
        return db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _seed_all(root):
    old = tw.open_ledger(str(root))
    internal = "internal:spine"
    tids = {
        "waiting_sir": seed(old, internal, "waiting_sir", msg_id="i:ws"),
        "waiting_ceo": seed(old, internal, "waiting_ceo", msg_id="i:wc"),
        "queued": seed(old, internal, "queued", msg_id="i:q"),
        "done": seed(old, internal, "done", msg_id="i:d", attempt=True, effect=True),
        "running": seed(old, internal, "running", msg_id="i:r"),
        "sir": seed(old, "web", "queued", msg_id="web:1"),
    }
    # done 单多一条 revision
    with old.transaction() as db:
        db.execute("INSERT INTO task_revisions VALUES(?,?,?,?,?,?)",
                   (tids["done"], 2, "i:d:2", "再补一句", "revision", 2.0))
        db.execute("UPDATE tasks SET revision=2 WHERE task_id=?", (tids["done"],))
    return old, tids


def test_copy_counts(root):
    _m = _load_migrate()
    old, tids = _seed_all(root)
    report = _m.migrate(root, apply=True)
    counts = report["counts"]
    assert counts["internal_tasks"] == 5
    assert counts["copied_tasks"] == 4
    assert counts["skipped_running"] == 1
    assert counts["copied_rows"]["tasks"] == 4
    assert counts["copied_rows"]["task_revisions"] == 4 + 1     # 每条 submit 自带 revision=1
    assert counts["copied_rows"]["task_attempts"] == 1          # 只有 done 单那条；running 的整条跳过
    new = tw.open_internal_ledger(str(root))
    with new.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 4
        assert db.execute("SELECT 1 FROM tasks WHERE task_id=?",
                          (tids["sir"],)).fetchone() is None   # Sir 单不在新库


def test_old_states_after_apply(root):
    _m = _load_migrate()
    old, tids = _seed_all(root)
    _m.migrate(root, apply=True)
    for key in ("waiting_sir", "waiting_ceo", "queued"):
        row = old.get(tids[key])
        assert row.state == "cancelled", key
        assert row.error == "migrated_to_internal", key
    assert old.get(tids["done"]).state == "done"                # 终态不动
    assert old.get(tids["running"]).state == "running"           # running 不动
    assert old.get(tids["sir"]).state == "queued"                # Sir 单不动


def test_no_row_deleted(root):
    _m = _load_migrate()
    old, tids = _seed_all(root)
    before = {t: rows(root / "task-ledger.db", t)
              for t in ("tasks", "task_revisions", "task_attempts", "task_effects")}
    events_before = rows(root / "task-ledger.db", "task_events")
    _m.migrate(root, apply=True)
    for t, n in before.items():
        assert rows(root / "task-ledger.db", t) == n, t          # 一行没少
    assert rows(root / "task-ledger.db", "task_events") > events_before


def test_idempotent_second_run(root):
    _m = _load_migrate()
    old, tids = _seed_all(root)
    first = _m.migrate(root, apply=True)
    second = _m.migrate(root, apply=True)
    assert second["counts"]["copied_tasks"] == 0
    assert second["counts"]["events_appended"] == 0
    assert second["counts"]["cancelled"] == 0
    with sqlite3.connect(root / "task-ledger.db") as db:
        stayed = db.execute(
            "SELECT COUNT(*) FROM task_events WHERE event='migrated_to_internal'").fetchone()[0]
    assert stayed == first["counts"]["copied_tasks"]


def test_backup_created(root):
    _m = _load_migrate()
    _seed_all(root)
    report = _m.migrate(root, apply=True)
    bdir = pathlib.Path(report["backup_dir"])
    assert report["backup_dir"] and bdir.is_dir()
    assert (bdir / "task-ledger.db").is_file()
    assert (bdir / "task-ledger.db").stat().st_size > 0


def test_running_is_skipped(root):
    _m = _load_migrate()
    old = tw.open_ledger(str(root))
    tid = seed(old, "internal:spine", "running", msg_id="i:only-running")
    report = _m.migrate(root, apply=True)
    assert report["ok"] is False
    assert report["counts"]["skipped_running"] == 1
    assert report["skipped"][0]["reason"] == "state_running_requires_pool_stop"
    new = tw.open_internal_ledger(str(root))
    with new.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    assert old.get(tid).state == "running"
    with sqlite3.connect(root / "task-ledger.db") as db:
        assert db.execute("SELECT COUNT(*) FROM task_events WHERE event='migrated_to_internal'"
                          ).fetchone()[0] == 0


def test_dry_run_writes_nothing(root):
    _m = _load_migrate()
    old, _tids = _seed_all(root)
    before = hashlib.sha256((root / "task-ledger.db").read_bytes()).hexdigest()
    report = _m.migrate(root, apply=False)
    assert report["mode"] == "dry-run"
    assert report["counts"]["internal_tasks"] == 5
    assert report["counts"]["copied_tasks"] == 4        # 预估
    assert not (root / "internal-ledger.db").exists()   # 不建库
    assert hashlib.sha256((root / "task-ledger.db").read_bytes()).hexdigest() == before


def test_outreach_history_untouched(root):
    _m = _load_migrate()
    import outreach

    out = outreach.Outreach(root)
    out.enqueue("历史内部推送", reason="health_alert", urgency="normal",
                dedupe_key="hist:1", channel="auto")
    path = pathlib.Path(getattr(out, "db_path", root / "outreach.db"))
    before_rows = rows(path, "messages")
    before_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    _seed_all(root)
    _m.migrate(root, apply=True)
    assert rows(path, "messages") == before_rows
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before_hash


def test_internal_in_sir_ledger_never_reaches_sir(root):
    """第二道防线：即便内部单被误写进 Sir 账本，也到不了 Sir（S4.3）。"""
    import channel_policy

    ledger = tw.open_ledger(str(root))
    tid = tw.submit(ledger, "guard:1", "内部活", "internal:spine")
    with ledger.transaction() as db:
        db.execute("UPDATE tasks SET state='waiting_sir', error='simulated_misroute' "
                   "WHERE task_id=?", (tid,))
    assert tw.notify_paused_tasks(
        ledger, root, environ={"JARVIS_SIR_EMAIL": "sir@example.invalid"}) == []
    assert not list((root / "outbox").glob("*.eml")) if (root / "outbox").exists() else True
    assert channel_policy.visible_to_sir(ledger.get(tid)) is False
    import chat_launcher
    assert chat_launcher.read_timeline(root) == []
