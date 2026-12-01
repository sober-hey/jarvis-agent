"""审批视图的钱花投影（S2）：待批的花钱请求必须让 Sir 一眼看清「给谁、多少钱、干什么、还剩多久」。

为什么要动：S1 的通用读取器按列名猜，而花钱账本的列叫 ``payee_name`` / ``amount_cents`` / ``currency``，
结果待批项在视图里 **target 为空、金额完全没有** —— 对「要不要批这笔钱」这个决定毫无用处。
本文件把投影固定下来，并把「不能露的字段」也钉死。

表结构直接取 ``spend_ledger._SCHEMA``（不是手抄一份）：账本改列时这里会立刻红，不会静默退化。
"""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import approval_view as av
import redact_util
import spend_ledger


def _db(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    for statement in spend_ledger._SCHEMA:
        connection.execute(statement)
    connection.commit()
    return connection


def _insert(connection: sqlite3.Connection, **overrides) -> None:
    now = datetime.now(timezone.utc)
    row = {
        "spend_id": "sp-1",
        "state": "pending",
        "revision": 1,
        "amount_cents": 2850,
        "currency": "CNY",
        "payee_name": "小王小店",
        "payee_platform": "alipay",
        "payee_account_hint": "6222****8888",
        "purpose": "买水",
        "purpose_sha256": "0" * 64,
        "alternatives_json": "[]",
        "budget_month": "2026-11",
        "execution_key": "ek-1",
        "created_by": "jarvis",
        "created_at": now.isoformat(),
        "expires_at": (now + timedelta(hours=24)).isoformat(),
    }
    row.update(overrides)
    columns = ", ".join(row)
    marks = ", ".join("?" * len(row))
    connection.execute(f"INSERT INTO requests ({columns}) VALUES ({marks})", tuple(row.values()))
    connection.commit()


def test_pending_spend_shows_amount_payee_and_expiry(tmp_path):
    db = tmp_path / "spend.sqlite3"
    connection = _db(db)
    _insert(connection)
    connection.close()

    result = av.spend_pending(db)
    assert result["error"] is None
    assert len(result["items"]) == 1
    item = result["items"][0]
    assert item["source"] == "spend"
    assert item["amount"] == {"cents": 2850, "currency": "CNY"}
    assert item["amount_text"] == "28.50 CNY"
    assert item["target"].startswith("小王*店"), item["target"]
    assert item["target"].endswith("@ alipay")
    assert item["purpose"] == "买水"
    assert item["budget_month"] == "2026-11"
    assert isinstance(item["age_s"], float) and item["age_s"] >= 0
    assert item["expires_in_s"] > 86000  # 24h 量级


def test_account_hint_and_full_payee_name_never_leak(tmp_path):
    """视图里绝不能出现账号提示或收款方全名（只出脱敏名）。"""
    db = tmp_path / "spend.sqlite3"
    connection = _db(db)
    _insert(connection)
    connection.close()

    blob = repr(av.spend_pending(db))
    assert "6222" not in blob
    assert "8888" not in blob
    assert "小王小店" not in blob


def test_only_pending_state_is_projected(tmp_path):
    db = tmp_path / "spend.sqlite3"
    connection = _db(db)
    _insert(connection)
    _insert(connection, spend_id="sp-2", state="charged", execution_key="ek-2")
    _insert(connection, spend_id="sp-3", state="pay_pending", execution_key="ek-3")
    connection.close()

    items = av.spend_pending(db)["items"]
    assert [i["id"] for i in items] == ["sp-1"]


def test_bad_timestamps_do_not_break_the_source(tmp_path):
    """坏时间戳只让这条记录缺时间字段，不能让整源报错（与 S1 的「视图永不抛」一致）。"""
    db = tmp_path / "spend.sqlite3"
    connection = _db(db)
    _insert(connection, created_at="not-a-time", expires_at="")
    connection.close()

    result = av.spend_pending(db)
    assert result["error"] is None
    item = result["items"][0]
    assert item["amount_text"] == "28.50 CNY"
    assert item.get("expires_in_s") is None


def test_epoch_seconds_treats_numbers_as_seconds():
    """数字一律按秒解释；单位由列名（``*_ms``）决定，绝不按数量级猜（红队 r1 high）。"""
    assert av._epoch_seconds(1700000000) == 1700000000
    assert av._epoch_seconds(86400000) == 86400000  # 1970-01-02，不能当成 1972 年
    for bad in (None, "", " ", "abc", float("nan"), float("inf"), float("-inf"), True, {}, [],
                10 ** 400):   # 超大整数：float() 抛 OverflowError，必须收敛成 None（红队 r3）
        assert av._epoch_seconds(bad) is None, bad


def test_projector_failure_never_falls_back_to_raw_payee(tmp_path, monkeypatch):
    """投影抛错时 target 必须被清空，绝不能退回通用读取器拼的原始收款方全名（红队 r1 high）。"""
    db = tmp_path / "spend.sqlite3"
    connection = _db(db)
    _insert(connection)
    connection.close()

    def boom(_record):
        raise RuntimeError("projection failed")

    monkeypatch.setattr(av, "_spend_projection", boom)
    result = av.spend_pending(db)
    assert result["error"] is None
    item = result["items"][0]
    assert item["target"] == "", item["target"]
    assert item["fields_incomplete"] is True
    assert "小王小店" not in repr(result)


def test_generic_view_still_works_for_other_sources(tmp_path):
    """projector 只挂在花钱源上：K1/tool_policy 的既有形态不受影响。"""
    db = tmp_path / "k1.sqlite3"
    connection = sqlite3.connect(db)
    connection.execute("CREATE TABLE k1_approvals (approval_id TEXT, status TEXT, task_kind TEXT, "
                       "target TEXT, risk TEXT, created_ms INTEGER)")
    connection.execute("INSERT INTO k1_approvals VALUES ('a1','PENDING','mail','x@y.z','high',?)",
                       (int(time.time() * 1000),))
    connection.commit()
    connection.close()

    items = av.k1_pending(db)["items"]
    assert items and items[0]["source"] == "k1" and items[0]["target"] == "x@y.z"
    assert "amount" not in items[0]


@pytest.mark.parametrize("name,expected", [
    ("", "*"), ("王", "*"), ("小王", "小*"), ("小王小", "小**"), ("小王小店", "小王*店"),
])
def test_masking_rule_is_single_sourced(name, expected):
    """脱敏规则只有一处定义：账本与视图都必须给出同一形态。"""
    assert redact_util.mask_payee_name(name) == expected
    assert spend_ledger._masked_payee_name(name) == expected


@pytest.mark.parametrize("cents,expected", [
    (0, "0.00 CNY"), (1, "0.01 CNY"), (2850, "28.50 CNY"), (-1, "-0.01 CNY"),
    (9007199254740990, "90071992547409.90 CNY"),   # 红队 r2：浮点会显示成 .91
])
def test_amount_text_uses_integer_math(cents, expected):
    assert av._amount_text(cents, "CNY") == expected


def test_amount_text_without_currency():
    assert av._amount_text(2850, "") == "28.50"
    assert av._amount_text(None, "CNY") == ""


def test_huge_int_timestamp_keeps_other_fields(tmp_path):
    """超大时间戳只让时间字段为空，金额/收款方等投影必须还在（红队 r3 medium）。"""
    db = tmp_path / "spend.sqlite3"
    connection = _db(db)
    _insert(connection, created_at="9" * 400)
    connection.close()

    result = av.spend_pending(db)
    item = result["items"][0]
    assert item["amount_text"] == "28.50 CNY"
    assert item["target"].startswith("小王*店")
    assert item.get("age_s") is None
