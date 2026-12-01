"""`approval_view` 的契约钉子：只读、三源合成、单源失败不塌全局、文本脱敏。

这些测试全部用临时数据根 + 临时 sqlite，不碰生产数据、不发网络请求。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import approval_view


# --------------------------------------------------------------------------- #
# 源 1：tool_policy 的 request JSON
# --------------------------------------------------------------------------- #

def _write_request(root: Path, name: str, record: dict) -> None:
    directory = root / "approvals" / "requests"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.json").write_text(json.dumps(record), encoding="utf-8")


def test_tool_policy_lists_only_pending_and_never_expires(tmp_path):
    _write_request(tmp_path, "a1", {"approval_id": "a1", "state": "pending", "tool": "shell.run",
                                    "target": "rm -rf /tmp/x", "risk": "high", "created_at": 100.0})
    _write_request(tmp_path, "a2", {"approval_id": "a2", "state": "approved", "tool": "shell.run",
                                    "target": "echo hi", "risk": "low", "created_at": 200.0})
    # 过期记录（很久以前）在只读视图里必须原样保留——视图不是过期器
    _write_request(tmp_path, "a3", {"approval_id": "a3", "state": "pending", "tool": "net.fetch",
                                    "target": "https://example.com", "risk": "medium", "created_at": 1.0})

    view = approval_view.approval_view(tmp_path)
    names = [item["id"] for item in view["items"] if item["source"] == "tool_policy"]
    assert names == ["a3", "a1"]  # 只 pending，且按创建时间正序（等得最久的在前）
    assert view["counts"]["tool_policy"] == 2
    # 文件原样未动（只读约束）
    for name in ("a1", "a2", "a3"):
        assert (tmp_path / "approvals" / "requests" / f"{name}.json").exists()


def test_tool_policy_skips_corrupt_records(tmp_path):
    _write_request(tmp_path, "ok", {"approval_id": "ok", "state": "pending", "tool": "t", "created_at": 1.0})
    (tmp_path / "approvals" / "requests" / "broken.json").write_text("{not json", encoding="utf-8")
    view = approval_view.approval_view(tmp_path)
    assert [i["id"] for i in view["items"] if i["source"] == "tool_policy"] == ["ok"]
    # 行为变更（审计 B2 finding 1）：坏记录以前静默跳过、error=None，等于"健康但少报待批"。
    # 一条损坏的待批文件可能藏着待批花钱，必须作为源故障暴露出来。
    assert view["errors"] == {"tool_policy": "unreadable_requests"}


# --------------------------------------------------------------------------- #
# 源 2：花钱账本 sqlite
# --------------------------------------------------------------------------- #

def _make_spend_db(path: Path, rows: list[tuple]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE requests (spend_id TEXT, state TEXT, kind TEXT, payee_display TEXT,"
            " payee_platform TEXT, purpose TEXT, risk TEXT, created_at REAL)"
        )
        connection.executemany("INSERT INTO requests VALUES (?,?,?,?,?,?,?,?)", rows)
        connection.commit()
    finally:
        connection.close()


def test_spend_pending_only(tmp_path):
    db = tmp_path / "spend.sqlite3"
    _make_spend_db(db, [
        ("spd-1", "pending", "manual_pay", "小*店", "alipay", "买水", "low", 10.0),
        ("spd-2", "reserved", "manual_pay", "超市", "alipay", "买菜", "low", 20.0),
        ("spd-3", "pending", "manual_pay", "咖啡", "wechat", "提神", "medium", 30.0),
    ])
    view = approval_view.approval_view(tmp_path, spend_db=db)
    spend = [i for i in view["items"] if i["source"] == "spend"]
    assert [i["id"] for i in spend] == ["spd-1", "spd-3"]
    assert view["errors"].get("spend") is None


def test_spend_missing_db_is_not_an_error(tmp_path):
    view = approval_view.approval_view(tmp_path, spend_db=tmp_path / "nope.sqlite3")
    assert view["counts"]["spend"] == 0
    assert "spend" not in view["errors"]


def test_spend_bad_schema_is_isolated(tmp_path):
    db = tmp_path / "bad.sqlite3"
    connection = sqlite3.connect(db)
    connection.execute("CREATE TABLE other (x TEXT)")
    connection.commit()
    connection.close()
    _write_request(tmp_path, "a1", {"approval_id": "a1", "state": "pending", "tool": "t", "created_at": 5.0})
    view = approval_view.approval_view(tmp_path, spend_db=db)
    # 花钱源不可用不影响工具源
    assert [i["id"] for i in view["items"] if i["source"] == "tool_policy"] == ["a1"]
    assert view["counts"]["spend"] == 0


# --------------------------------------------------------------------------- #
# 源 3：K1 邮件批复 sqlite
# --------------------------------------------------------------------------- #

def _make_k1_db(path: Path, rows: list[tuple]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE k1_approvals (approval_id TEXT, task_kind TEXT, target TEXT,"
            " operation_type TEXT, risk TEXT, status TEXT, created_ms INTEGER)"
        )
        connection.executemany("INSERT INTO k1_approvals VALUES (?,?,?,?,?,?,?)", rows)
        connection.commit()
    finally:
        connection.close()


def test_k1_pending_converts_ms_and_filters_status(tmp_path):
    db = tmp_path / "approvals.sqlite3"
    _make_k1_db(db, [
        ("k1-1", "shell", "deploy", "run", "high", "PENDING", 1_700_000_000_000),
        ("k1-2", "shell", "deploy", "run", "high", "DECIDED", 1_700_000_100_000),
    ])
    view = approval_view.approval_view(tmp_path, k1_db=db)
    k1 = [i for i in view["items"] if i["source"] == "k1"]
    assert [i["id"] for i in k1] == ["k1-1"]
    assert k1[0]["created_at"] < 1e11  # 毫秒已换算成秒
    assert k1[0]["age_s"] is not None


# --------------------------------------------------------------------------- #
# 全局契约
# --------------------------------------------------------------------------- #

def test_view_never_raises_on_unreadable_root(tmp_path):
    # 数据根不存在：三个源都缺，视图仍是合法结构
    view = approval_view.approval_view(tmp_path / "does-not-exist")
    assert view["total"] == 0 and view["items"] == [] and view["read_only"] is True


def test_text_is_redacted_and_clipped(tmp_path):
    _write_request(tmp_path, "sec", {
        "approval_id": "sec", "state": "pending", "tool": "shell.run",
        "target": "curl -H 'Authorization: Bearer sk-abcdefgh12345678' https://x",
        "risk": "high", "created_at": 1.0, "reason": "password=hunter2 " + "长" * 500,
    })
    view = approval_view.approval_view(tmp_path)
    item = next(i for i in view["items"] if i["id"] == "sec")
    blob = json.dumps(item, ensure_ascii=False)
    assert "sk-abcdefgh12345678" not in blob
    assert "hunter2" not in blob
    assert len(item["target"]) <= approval_view.MAX_TEXT
    assert len(item.get("reason", "")) <= approval_view.MAX_TEXT


def test_counts_and_errors_shape(tmp_path):
    _write_request(tmp_path, "a1", {"approval_id": "a1", "state": "pending", "tool": "t", "created_at": 1.0})
    view = approval_view.approval_view(tmp_path)
    assert set(view["counts"]) == {"tool_policy", "spend", "k1"}
    assert isinstance(view["errors"], dict)
    assert view["total"] == sum(view["counts"].values())

# --------------------------------------------------------------------------- #
# r1 复审六条 high 的回归钉子
# --------------------------------------------------------------------------- #

def test_huge_created_at_does_not_break_the_view(tmp_path):
    """超大整数转 float 会抛 OverflowError —— 必须只弄坏那一条，不能中断整视图。"""
    _write_request(tmp_path, "huge", {"approval_id": "huge", "state": "pending", "tool": "t",
                                      "created_at": 10 ** 400})
    _write_request(tmp_path, "ok", {"approval_id": "ok", "state": "pending", "tool": "t", "created_at": 1.0})
    view = approval_view.approval_view(tmp_path)
    assert sorted(i["id"] for i in view["items"] if i["source"] == "tool_policy") == ["huge", "ok"]


def test_counts_are_not_undercounted_by_item_truncation(tmp_path):
    """超过视图条数上限时，counts/total 仍要报真实数量，并给 truncated 标记。"""
    for n in range(approval_view.MAX_ITEMS * 3 + 5):
        _write_request(tmp_path, f"r{n}", {"approval_id": f"r{n}", "state": "pending",
                                           "tool": "t", "created_at": float(n)})
    view = approval_view.approval_view(tmp_path)
    assert view["counts"]["tool_policy"] == approval_view.MAX_ITEMS * 3 + 5
    assert view["total"] == view["counts"]["tool_policy"] == sum(view["counts"].values())
    assert len(view["items"]) == approval_view.MAX_ITEMS * 3
    assert view["truncated"] is True


def test_unreadable_request_file_is_a_source_error(tmp_path, monkeypatch):
    """权限/IO 故障必须体现在 errors 里，不能当坏记录跳过。"""
    _write_request(tmp_path, "ok", {"approval_id": "ok", "state": "pending", "tool": "t", "created_at": 1.0})
    bad = tmp_path / "approvals" / "requests" / "noperm.json"
    bad.write_text("{}", encoding="utf-8")
    bad.chmod(0o000)
    try:
        view = approval_view.approval_view(tmp_path)
    finally:
        bad.chmod(0o600)
    assert view["errors"].get("tool_policy") == "unreadable_requests"
    assert [i["id"] for i in view["items"] if i["source"] == "tool_policy"] == ["ok"]


def test_missing_table_is_a_schema_error(tmp_path):
    """库在但表不在：必须记 schema 错误，而不是「零待批且健康」。"""
    db = tmp_path / "empty.sqlite3"
    connection = sqlite3.connect(db)
    connection.execute("CREATE TABLE unrelated (x TEXT)")
    connection.commit()
    connection.close()
    view = approval_view.approval_view(tmp_path, spend_db=db)
    assert view["errors"].get("spend") == "table_missing"


def test_spend_default_path_follows_watch_env(tmp_path, monkeypatch):
    """默认路径与 watch_gateway 同源：JARVIS_WATCH_STATE_DIR 优先，不做字符串替换猜测。"""
    monkeypatch.setenv("JARVIS_WATCH_STATE_DIR", str(tmp_path / "watchstate"))
    assert approval_view.default_spend_db(tmp_path) == tmp_path / "watchstate" / "spend" / "spend.sqlite3"
    monkeypatch.delenv("JARVIS_WATCH_STATE_DIR")
    assert approval_view.default_spend_db(tmp_path).parent.parent.name in {"jarvis-watch", "watch"}


def test_sqlite_does_not_wait_for_locks(tmp_path):
    """只读视图不能等锁：timeout 必须是 0（碰到排他锁立刻失败并记 error）。"""
    assert approval_view.SQLITE_TIMEOUT == 0.0

# --------------------------------------------------------------------------- #
# r2 复审四条 high 的回归钉子
# --------------------------------------------------------------------------- #

def test_invalid_utf8_request_file_is_a_source_error(tmp_path):
    """非法 UTF-8 是 ValueError 家族，别让它逃出函数、把其它来源也带崩。"""
    _write_request(tmp_path, "ok", {"approval_id": "ok", "state": "pending", "tool": "t", "created_at": 1.0})
    (tmp_path / "approvals" / "requests" / "badbytes.json").write_bytes(b"{\xff\xfe}")
    view = approval_view.approval_view(tmp_path)
    assert view["errors"].get("tool_policy") == "unreadable_requests"
    assert [i["id"] for i in view["items"] if i["source"] == "tool_policy"] == ["ok"]


def test_sqlite_uri_escapes_path(tmp_path):
    """路径含 # / ? 时不能拼字符串（会被当 fragment/查询串）——必须仍打开同一个库。"""
    weird = tmp_path / "we#ird?name.sqlite3"
    _make_spend_db(weird, [("spd-x", "pending", "k", "店", "alipay", "p", "low", 1.0)])
    view = approval_view.approval_view(tmp_path, spend_db=weird)
    assert [i["id"] for i in view["items"] if i["source"] == "spend"] == ["spd-x"]
    assert view["errors"].get("spend") is None
    assert not (tmp_path / "we").exists()  # 没有被误创建成另一个库


def test_ms_conversion_is_field_based(tmp_path):
    """created_ms=1000 表示纪元后 1 秒，必须按字段名换算，而不是按数值大小猜。"""
    db = tmp_path / "approvals.sqlite3"
    _make_k1_db(db, [("k1-early", "shell", "t", "run", "high", "PENDING", 1000)])
    view = approval_view.approval_view(tmp_path, k1_db=db)
    item = next(i for i in view["items"] if i["source"] == "k1")
    assert item["created_at"] == 1.0


def test_watch_state_unresolved_is_reported_not_guessed(tmp_path, monkeypatch):
    """站点路径解析失败要明确报错，不许退回 data_root/watch 猜一个目录。"""
    monkeypatch.setenv("JARVIS_WATCH_STATE_DIR", "")
    import builtins
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "site_paths":
            raise ImportError("no site_paths")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    view = approval_view.approval_view(tmp_path)
    assert view["errors"].get("spend") == "watch_state_dir_unresolved"
    assert view["counts"]["spend"] == 0

# --------------------------------------------------------------------------- #
# r3 复审四条 high 的回归钉子
# --------------------------------------------------------------------------- #

def test_only_mode_ro_strategy_is_used(tmp_path):
    """统一用 mode=ro：不做 immutable（它会关掉锁与变更检测，一致性承诺证不了）。"""
    db = tmp_path / "w.sqlite3"
    _make_spend_db(db, [])
    connection = approval_view._open_ro(db)
    try:
        assert connection.execute("PRAGMA query_only").fetchone() is not None
        assert connection.execute("SELECT count(*) FROM requests").fetchone()[0] == 0
    finally:
        connection.close()


def test_invalid_data_root_returns_structure_instead_of_raising():
    """None / 非法路径对象也不能让视图抛异常。"""
    view = approval_view.approval_view(None)  # type: ignore[arg-type]
    assert view["total"] == 0
    # data_root 坏了只让依赖它的源报错（逐源隔离），不再是整视图提前返回
    # 复审 b2i-3：spend 源不使用 data_root（只用环境变量/站点路径），
    # 所以 data_root 非法时它**不该**跟着报错——只有真正依赖 data_root 的两源报错。
    assert set(view["errors"]) == {"tool_policy", "k1"}

    class BadPath:
        def __fspath__(self):
            raise RuntimeError("nope")

    view2 = approval_view.approval_view(BadPath())  # type: ignore[arg-type]
    assert view2["total"] == 0 and all(v in {"RuntimeError", "TypeError", "ValueError"}
                                       for v in view2["errors"].values())


def test_bad_data_root_does_not_discard_explicit_db_paths(tmp_path):
    """data_root 非法，但调用方显式给了 spend_db/k1_db：这两个源必须照常读出。"""
    spend_db = tmp_path / "spend.sqlite3"
    _make_spend_db(spend_db, [("spd-1", "pending", "k", "店", "alipay", "p", "low", 1.0)])
    k1_db = tmp_path / "approvals.sqlite3"
    _make_k1_db(k1_db, [("k1-1", "shell", "t", "run", "high", "PENDING", 1_700_000_000_000)])

    view = approval_view.approval_view(None, spend_db=spend_db, k1_db=k1_db)  # type: ignore[arg-type]
    assert [i["id"] for i in view["items"] if i["source"] == "spend"] == ["spd-1"]
    assert [i["id"] for i in view["items"] if i["source"] == "k1"] == ["k1-1"]
    assert "tool_policy" in view["errors"] and "spend" not in view["errors"]


def test_deeply_nested_json_is_skipped_not_fatal(tmp_path):
    """深度嵌套的合法 JSON 会抛 RecursionError —— 只跳过那一条，其余照常列出。"""
    _write_request(tmp_path, "ok", {"approval_id": "ok", "state": "pending", "tool": "t", "created_at": 1.0})
    deep = "[" * 20000 + "]" * 20000
    (tmp_path / "approvals" / "requests" / "deep.json").write_text(deep, encoding="utf-8")
    view = approval_view.approval_view(tmp_path)
    assert [i["id"] for i in view["items"] if i["source"] == "tool_policy"] == ["ok"]
    # 同上：嵌套过深的记录无法判定是否待批 → 必须记源错误，而不是当作没这回事。
    assert view["errors"].get("tool_policy") == "unreadable_requests"


def test_default_spend_db_doc_matches_behaviour(tmp_path, monkeypatch):
    """文档说「不退回 data_root/watch 猜目录」，实现必须一致：解析失败就报 WatchStateUnresolved。"""
    import inspect

    doc = inspect.getdoc(approval_view.default_spend_db) or ""
    assert "不会" in doc and "data_root" in doc
    monkeypatch.setenv("JARVIS_WATCH_STATE_DIR", str(tmp_path / "ws"))
    assert approval_view.default_spend_db(tmp_path) == tmp_path / "ws" / "spend" / "spend.sqlite3"

# --------------------------------------------------------------------------- #
# r4 复审两条 high 的回归钉子
# --------------------------------------------------------------------------- #

def test_unreadable_requests_dir_is_a_source_error(tmp_path):
    """目录存在但不可读：Path.glob 会吞 PermissionError，必须用 scandir 探测并记源故障。"""
    directory = tmp_path / "approvals" / "requests"
    directory.mkdir(parents=True)
    (directory / "a1.json").write_text('{"approval_id":"a1","state":"pending","tool":"t","created_at":1.0}',
                                       encoding="utf-8")
    directory.chmod(0o000)
    try:
        view = approval_view.approval_view(tmp_path)
    finally:
        directory.chmod(0o700)
    assert view["errors"].get("tool_policy") == "unreadable_requests"


def test_epoch_zero_created_at_still_has_age(tmp_path):
    """created_at=0.0 是合法的 epoch 零点，不能因为假值判断被当成缺失。"""
    _write_request(tmp_path, "zero", {"approval_id": "zero", "state": "pending", "tool": "t", "created_at": 0})
    view = approval_view.approval_view(tmp_path)
    item = next(i for i in view["items"] if i["id"] == "zero")
    assert item["created_at"] == 0.0
    assert item["age_s"] is not None and item["age_s"] > 0

# --------------------------------------------------------------------------- #
# r5 复审 high：非有限时间戳
# --------------------------------------------------------------------------- #

def test_non_finite_timestamps_are_rejected(tmp_path):
    """NaN / ±Infinity 能过 float()，但会污染排序键且 json.dumps 会输出非法 JSON —— 一律当缺失。"""
    for name, value in (("nan", "NaN"), ("inf", "Infinity"), ("ninf", "-Infinity")):
        (tmp_path / "approvals" / "requests").mkdir(parents=True, exist_ok=True)
        (tmp_path / "approvals" / "requests" / f"{name}.json").write_text(
            json.dumps({"approval_id": name, "state": "pending", "tool": "t"}) .replace(
                '"tool": "t"', f'"tool": "t", "created_at": {value}'),
            encoding="utf-8")
    view = approval_view.approval_view(tmp_path)
    blob = json.dumps(view)
    assert "NaN" not in blob and "Infinity" not in blob
    for item in view["items"]:
        assert item["created_at"] is None and item["age_s"] is None

def test_spend_db_env_override_matches_watch_gateway(tmp_path, monkeypatch):
    """watch_gateway 允许 JARVIS_WATCH_SPEND_DB 直接覆盖库路径——默认路径必须同源。"""
    monkeypatch.setenv("JARVIS_WATCH_SPEND_DB", str(tmp_path / "elsewhere" / "spend.sqlite3"))
    assert approval_view.default_spend_db(tmp_path) == tmp_path / "elsewhere" / "spend.sqlite3"

# --------------------------------------------------------------------------- #
# r8 WAL 自适应策略
# --------------------------------------------------------------------------- #

def test_wal_db_is_read_with_plain_ro_and_warns(tmp_path):
    """有 -wal 的库：用纯 mode=ro 能读到未 checkpoint 的待批行，并在 warnings 里声明可能触碰 -shm。"""
    db = tmp_path / "live.sqlite3"
    writer = sqlite3.connect(db)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("CREATE TABLE requests (spend_id TEXT, state TEXT, created_at REAL)")
    writer.execute("INSERT INTO requests VALUES ('spd-wal','pending',1.0)")
    writer.commit()  # 连接保持打开：-wal 在盘上，行还没 checkpoint
    try:
        assert (tmp_path / "live.sqlite3-wal").exists()
        view = approval_view.approval_view(tmp_path, spend_db=db)
        assert [i["id"] for i in view["items"] if i["source"] == "spend"] == ["spd-wal"]
        assert view["warnings"].get("spend") == "wal_shm_may_be_touched"
    finally:
        writer.close()


def test_non_wal_db_has_no_warning(tmp_path):
    """普通 delete 模式库：没有 -wal，因此不产生 warning，并能读到行。"""
    db = tmp_path / "plain.sqlite3"
    _make_spend_db(db, [("spd-plain", "pending", "k", "店", "alipay", "p", "low", 1.0)])
    assert not (tmp_path / "plain.sqlite3-wal").exists()
    view = approval_view.approval_view(tmp_path, spend_db=db)
    assert [i["id"] for i in view["items"] if i["source"] == "spend"] == ["spd-plain"]
    assert "spend" not in view["warnings"]

# --------------------------------------------------------------------------- #
# r12 四条 medium 的回归钉子
# --------------------------------------------------------------------------- #

def test_symlinked_db_still_detects_real_wal(tmp_path):
    """db_path 是符号链接时，WAL 检测必须看**真实**库旁边（否则会漏发副作用 warning）。"""
    real = tmp_path / "real"
    real.mkdir()
    db = real / "live.sqlite3"
    writer = sqlite3.connect(db)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("CREATE TABLE requests (spend_id TEXT, state TEXT, created_at REAL)")
    writer.execute("INSERT INTO requests VALUES ('spd-link','pending',1.0)")
    writer.commit()
    link = tmp_path / "link.sqlite3"
    link.symlink_to(db)
    try:
        assert not (tmp_path / "link.sqlite3-wal").exists()  # 链接旁没有 -wal
        view = approval_view.approval_view(tmp_path, spend_db=link)
        assert [i["id"] for i in view["items"] if i["source"] == "spend"] == ["spd-link"]
        assert view["warnings"].get("spend") == "wal_shm_may_be_touched"
    finally:
        writer.close()


def test_open_failure_keeps_wal_warning(tmp_path, monkeypatch):
    """打开失败也要保留副作用 warning：失败不能证明此前没碰过辅助文件。"""
    db = tmp_path / "x.sqlite3"
    _make_spend_db(db, [])
    (tmp_path / "x.sqlite3-wal").write_bytes(b"")  # 制造「有 -wal」的事实
    import sqlite3 as _sqlite3

    def boom(*_a, **_k):
        raise _sqlite3.OperationalError("cannot open")

    monkeypatch.setattr(approval_view, "_open_ro", boom)
    view = approval_view.approval_view(tmp_path, spend_db=db)
    assert view["errors"].get("spend") == "OperationalError"
    assert view["warnings"].get("spend") == "wal_shm_may_be_touched"


def test_bad_data_root_with_env_spend_db_still_reads(tmp_path, monkeypatch):
    """data_root 坏了但有 JARVIS_WATCH_SPEND_DB：spend 源不该被连累。"""
    db = tmp_path / "spend.sqlite3"
    _make_spend_db(db, [("spd-env", "pending", "k", "店", "alipay", "p", "low", 1.0)])
    monkeypatch.setenv("JARVIS_WATCH_SPEND_DB", str(db))
    view = approval_view.approval_view(None)  # type: ignore[arg-type]
    assert [i["id"] for i in view["items"] if i["source"] == "spend"] == ["spd-env"]


def test_top_docstring_does_not_overclaim():
    """顶部文档不许再写「不写、不加锁」这种绝对承诺；必须写明 WAL 的 -shm 副作用。"""
    doc = approval_view.__doc__ or ""
    assert "不加锁" not in doc
    assert "wal_shm_may_be_touched" in doc

