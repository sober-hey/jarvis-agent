"""REVIEW_11 P1（中）：shadow 镜像单切 on 后被重派并污染去重/兼并。

缺陷：shadow 档的 ``_mirror_internal`` 曾在内部账本建 state=queued、dispatch_ready=0 的
镜像单。切到 on、内部池启动（``recover_tasks`` 的 else 分支）时把所有 queued 单
``dispatch_ready=1``，镜像被重复执行且绕过 CEO；同时污染 ``feature_guard._find_active_fix_task``
与 ``internal_hold._active_topics``（把它当在办单）。

修法：镜像建成即终态 ``cancelled``（``error='shadow_mirror'``），永不落在
queued/waiting_ceo/running；``recover_tasks`` 对 delivery_json.mirror 的 queued 行再跳过一道
（纵深）；``feature_guard`` 冷却把 reason/error=='shadow_mirror' 当非失败。

覆盖：
A) shadow 建 feature_guard 修复单 + spine 单 → 切 on → 启内部 TaskPool（触发 recover_tasks）
   + pump → 镜像 attempts==[]、状态仍 cancelled、CEO（mock）未被调用于镜像；
B) 切 on 后对同 flag 再登记 → 新建真单（未被镜像误命中复用），冷却计数 0；
C) internal_hold.review 同话题兼并不把镜像当在办单（新 waiting_ceo 不被 superseded）；
D) 纵深：直接对一个 mirror==true 的 queued 行跑 recover_tasks → dispatch_ready 仍 0。

负控：① ``_mirror_internal`` 退回 queued → A/B/C 红；
     ② 去掉 ``recover_tasks`` 的 mirror 跳过 → D 红。
"""
from __future__ import annotations

import json

import pytest

import mode_flags
import task_workers as tw

FLAG = "JARVIS_SESSION_ROUTER_MODE"


class _Allowed:
    day = "2026-10-29"

    def allows(self, purpose, priority="normal"):
        return True


class _NoServer:
    def complete_dialogue(self, refs, text):
        raise AssertionError("内部单绝不走 Sir socket 出口")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("JARVIS_TASK_LEDGER_DB", str(tmp_path / "task-ledger.db"))
    monkeypatch.setenv("JARVIS_INTERNAL_LEDGER_DB", str(tmp_path / "internal-ledger.db"))
    monkeypatch.setenv("JARVIS_INTERNAL_WORKERS", "2")
    monkeypatch.delenv("JARVIS_INTERNAL_SPLIT_MODE", raising=False)
    mode_flags._OVERRIDES_CACHE.clear()
    return tmp_path


def _switch(monkeypatch, mode):
    monkeypatch.setenv("JARVIS_INTERNAL_SPLIT_MODE", mode)
    mode_flags._OVERRIDES_CACHE.clear()


def _mirror_rows(internal):
    with internal.connection() as db:
        return db.execute("SELECT * FROM tasks WHERE lane='background'").fetchall()


def _is_mirror(row):
    return bool(json.loads(row["delivery_json"] or "{}").get("mirror"))


# ----------------------------------------------------------------------- A


def test_A_shadow_mirror_never_executed_after_switch_on(env, monkeypatch):
    """shadow 建 feature_guard+spine 单 → 切 on → 启内部池（recover_tasks）+ pump → 镜像不执行。"""
    import feature_guard as fg

    _switch(monkeypatch, "shadow")
    tid_fg = fg._register_fix_task(str(env), FLAG, {"reason": "归属退化", "fix_task": "修路由"})
    assert tid_fg
    tid_spine = tw.submit_internal(str(env), "spine", "spine:A", "跑规则")
    assert tid_spine

    internal = tw.open_internal_ledger(str(env))
    mirrors = [r for r in _mirror_rows(internal) if _is_mirror(r)]
    assert len(mirrors) == 2
    mirror_ids = {r["task_id"] for r in mirrors}
    assert tid_fg not in mirror_ids and tid_spine not in mirror_ids
    # 建成即终态：cancelled + error=shadow_mirror + dispatch_ready=0
    for r in mirrors:
        assert r["state"] == "cancelled"
        assert r["error"] == "shadow_mirror"
        assert int(r["dispatch_ready"]) == 0

    executed = []

    def execute(task, prompt, job, decision):
        executed.append(task.task_id)
        return {"text": "never"}

    # 切 on：内部池 start() 触发 recover_tasks，随后 pump 一轮
    _switch(monkeypatch, "on")
    pool = tw.TaskPool(str(env), internal, server=_NoServer(), executor=execute,
                       gate=lambda _r: _Allowed(), resources=lambda: 9,
                       poll_seconds=0.01, audience="internal")
    pool.start()
    try:
        pool.pump()
    finally:
        pool.stop(2)

    # 镜像：没被执行、没有 attempt、状态仍是 cancelled、dispatch_ready 仍 0
    assert executed == []
    for mid in mirror_ids:
        assert internal.attempts(mid) == []
        assert internal.get(mid).state == "cancelled"
        assert int(internal.get(mid).dispatch_ready) == 0

    # CEO（mock）未被调用于镜像：内部账本里没有 waiting_ceo 会冒到 review
    import internal_hold
    ceo_calls = []

    def judge(task, system, payload, **k):
        ceo_calls.append(payload.get("task_id"))
        return {"decision": "retry", "reason": "x"}

    internal_hold.review(str(env), ledger=internal, judge=judge)
    assert ceo_calls == []


# ----------------------------------------------------------------------- B


def test_B_same_flag_after_switch_creates_real_task_not_mirror_reuse(env, monkeypatch):
    """切 on 后对同 flag 再登记：新建真单（未命中镜像复用），冷却计数 0。"""
    import feature_guard as fg

    _switch(monkeypatch, "shadow")
    tid_shadow = fg._register_fix_task(str(env), FLAG, {"reason": "r1", "fix_task": "f1"})
    internal = tw.open_internal_ledger(str(env))
    mirror_ids = {r["task_id"] for r in _mirror_rows(internal) if _is_mirror(r)}
    assert mirror_ids

    _switch(monkeypatch, "on")
    tid_on = fg._register_fix_task(str(env), FLAG, {"reason": "r2", "fix_task": "f2"})
    assert tid_on
    # 新建真单：不是镜像、不是 shadow 期旧账本那单
    assert tid_on not in mirror_ids
    assert tid_on != tid_shadow
    row = internal.get(tid_on)
    assert row is not None
    assert row.origin_channel == "internal:feature_guard"
    assert row.state == "waiting_ceo"          # 真单可被 CEO 裁决
    assert int(row.dispatch_ready) == 0
    # 冷却计数 0（镜像 cancelled/shadow_mirror 不算失败）
    failures, until, stopped = fg.fix_cooldown_state(str(env), internal, FLAG)
    assert failures == 0 and stopped is False and until == 0.0


# ----------------------------------------------------------------------- C


def test_C_merge_does_not_treat_mirror_as_active(env, monkeypatch):
    """internal_hold 同话题兼并不把镜像当在办单：新 waiting_ceo 不被 superseded。"""
    import internal_hold

    text = "记忆 卡住 需要处理"
    _switch(monkeypatch, "shadow")
    tw.submit_internal(str(env), "mind", "mind:C", text)     # 旧账本真单 + 内部账本镜像(cancelled)
    internal = tw.open_internal_ledger(str(env))
    mirrors = [r for r in _mirror_rows(internal) if _is_mirror(r)]
    assert len(mirrors) == 1 and mirrors[0]["state"] == "cancelled"
    mirror_id = mirrors[0]["task_id"]

    # 切 on 后建同话题的新 waiting_ceo 真单
    _switch(monkeypatch, "on")
    new_tid = tw.submit_internal(str(env), "mind", "mind:C2", text,
                                 ready=False, initial_state="waiting_ceo")
    assert new_tid != mirror_id

    ceo_calls = []

    def judge(task, system, payload, **k):
        ceo_calls.append(payload.get("task_id"))
        return {"decision": "retry", "reason": "再试"}

    stats = internal_hold.review(str(env), ledger=internal, judge=judge)
    # 新单被送 CEO（retry→queued），没被镜像误判同话题 superseded
    assert ceo_calls == [new_tid]
    assert internal.get(new_tid).state == "queued"
    reasons = [e.payload.get("reason") for e in internal.events(new_tid)
               if e.event == "internal_hold"]
    assert not any(str(r or "").startswith("superseded_by:") for r in reasons)


# ----------------------------------------------------------------------- D


def test_D_recover_tasks_skips_mirror_queued_row(env, monkeypatch):
    """纵深：mirror==true 的 queued 行（真实 create_task 造）经 recover_tasks 仍 dispatch_ready=0。"""
    _switch(monkeypatch, "on")
    internal = tw.open_internal_ledger(str(env))
    # 真实建：以 queued + metadata.mirror 落一张镜像行（dispatch_ready=0，模拟最坏情况）
    mirror_tid = internal.create_task(
        "d:mirror", "镜像", "internal:spine", lane="background",
        metadata={"mirror": True, "mirror_of": "t-x"}, ready=False, initial_state="queued")
    # 对照：普通 queued 行应被 recover 置为可派发
    plain_tid = internal.create_task(
        "d:plain", "普通", "internal:spine", lane="background", ready=False)

    stats = tw.recover_tasks(internal)
    assert int(internal.get(mirror_tid).dispatch_ready) == 0     # 镜像被跳过（仍 0）
    assert int(internal.get(plain_tid).dispatch_ready) == 1      # 普通单被重新置为可派发
    assert stats["requeued"] == 1
