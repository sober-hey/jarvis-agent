"""Company ledger: schema, read API, policy fallback, retry boundary."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import types
from pathlib import Path

import pytest

import company_ledger as cl


def ledger(tmp_path: Path) -> cl.CompanyLedger:
    return cl.CompanyLedger(tmp_path / "company.db")


def test_create_step_review_and_read_api(tmp_path):
    db = ledger(tmp_path)
    text = "帮我把三份公告整理成对照表"
    task_id = db.create_task("web", text, verdict='{"route":"ceo"}', summary="公告对照表")
    db.set_status(task_id, "planning")
    db.set_plan(task_id, {"steps": [{"role": "执行部", "goal": "查公告"}]})
    db.set_status(task_id, "running")
    step_id = db.start_step(task_id, "执行部", "deepseek-v4-pro", "medium", True)
    db.finish_step(step_id, "ok", cost_cny=0.25, output_summary="三份公告已归档")
    db.add_review(task_id, step_id, 1, "deepseek-v4-pro", "pass", [{"note": "ok"}])
    db.decide("ceo", "accepted", {"task_id": task_id})
    db.record_result(task_id, "Sir，对照表已完成。")
    db.set_status(task_id, "done")

    detail = db.task_detail(task_id)
    assert detail is not None
    assert detail["task"]["status"] == "done"
    assert detail["task"]["cost_cny"] == pytest.approx(0.25)
    assert detail["task"]["sir_text_hash"] == hashlib.sha256(text.encode()).hexdigest()
    assert detail["steps"][0]["moa"] == 1
    assert detail["steps"][0]["status"] == "ok"
    assert detail["reviews"][0]["findings"] == [{"note": "ok"}]
    assert detail["decisions"][0]["detail"] == {"task_id": task_id}

    rows = db.list_tasks()
    assert [row["id"] for row in rows] == [task_id]
    assert db.list_tasks(status="triage") == []

    # 原话不落库：库里不应出现请求原文。
    raw = (tmp_path / "company.db").read_bytes()
    assert text.encode("utf-8") not in raw
    with sqlite3.connect(tmp_path / "company.db") as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


def test_claim_email_target_and_undelivered(tmp_path):
    db = ledger(tmp_path)
    task_id = db.create_task("email", "整理合同", summary="整理合同")
    assert db.claim(task_id) is True
    assert db.claim(task_id) is False
    db.decide("secretary", "email_target", {
        "task_id": task_id, "subject": "合同", "message_id": "<m1@x>", "references": ""})
    assert db.email_target(task_id)["subject"] == "合同"
    db.record_result(task_id, "Sir，合同整理完了。")
    db.set_status(task_id, "failed")
    assert [row["id"] for row in db.undelivered_email()] == [task_id]
    reserved = db.reserve_once(task_id, "email_sent", {"channel": "email"})
    assert reserved
    assert db.undelivered_email() == []
    assert db.reserve_once(task_id, "email_sent") is None


def test_policy_defaults_merge_and_malformed_file(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_COMPANY_MODE", "on")
    defaults = cl.load_policy(tmp_path)
    assert defaults["roles"]["secretary"]["model_id"] == "deepseek-flash"
    assert defaults["roles"]["secretary"]["effort"] == "low"
    for role, entry in defaults["roles"].items():
        if role not in {"secretary", "redteam", "ceo"}:   # CEO 由所有者钉死，恒有值
            assert entry["model_id"] == "", role
            assert entry["fallback_model_id"] is None, role
    assert defaults["redteam"]["model_id"] == cl.DEFAULT_REDTEAM_MODEL
    assert defaults["redteam"]["fallback_model_id"] is None
    assert defaults["moa"]["presets"] == []
    assert cl.max_rounds(defaults) == 2

    folder = tmp_path / "company"
    folder.mkdir()
    path = folder / "policy.json"
    path.write_text(json.dumps({
        "roles": {"secretary": {"model_id": "cheap-secretary"}},
        "guardrails": {
            "non_chat_requires_redteam": True,
            "redteam_differs_from_executor": True,
            "kernel_risk_requires_backup": True,
            "max_rounds": 3,
        },
    }), encoding="utf-8")
    # 强校验要求只有属主可读写；0644 会被 company_policy 拒收（本轮 high 的判定口径）。
    path.chmod(0o600)
    policy = cl.load_policy(tmp_path)
    assert policy["roles"]["secretary"]["model_id"] == "cheap-secretary"
    # 没写的强度由强校验读取器归一化补（它给 secretary 岗位的默认就是 medium）：
    # 旧的「low」只在文件被拒、宽松合并默认值时出现过 —— 那不是可信路径。
    assert policy["roles"]["secretary"]["effort"] == "medium"
    assert policy["roles"]["ceo"]["model_id"] == "claude-fable-5-2"
    # ``guardrails.max_rounds`` 现在是强校验 schema 的一部分：校验通过就生效（ri4
    # medium：旧实现把它当未知字段丢掉，Sir 配的 3 会悄悄退回 2）。
    assert cl.max_rounds(policy) == 3

    path.write_text("{not json", encoding="utf-8")
    path.chmod(0o600)
    broken, refusal = cl.load_policy_checked(tmp_path)
    assert refusal == "unreadable"
    assert broken == cl.default_policy()


def test_checked_loader_propagates_explicit_company_mode_without_rewriting(tmp_path, monkeypatch):
    import company_policy as cp

    raw = cp._policy_for_mode(None, True)
    folder = tmp_path / "company"
    folder.mkdir()
    path = folder / "policy.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    path.chmod(0o600)
    before = path.read_bytes()
    monkeypatch.setenv("JARVIS_COMPANY_MODE", "off")

    loaded = cp.load(tmp_path, company_mode=True)
    checked, refusal = cl.load_policy_checked(tmp_path, company_mode=True)

    assert refusal == ""
    assert loaded.fallbacks == ()
    assert loaded["roles"]["ceo"]["model_id"] == "claude-fable-5-2"
    assert checked["roles"]["ceo"]["model_id"] == "claude-fable-5-2"
    assert checked["roles"]["executor"]["model_id"] == ""
    assert checked["roles"]["redteam"]["model_id"] == cl.DEFAULT_REDTEAM_MODEL
    assert path.read_bytes() == before


def test_checked_loader_refuses_role_fallbacks_in_explicit_company_mode(tmp_path, monkeypatch):
    import company_policy as cp

    raw = cp._policy_for_mode(None, True)
    raw["roles"]["ceo"] = None
    folder = tmp_path / "company"
    folder.mkdir()
    path = folder / "policy.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setenv("JARVIS_COMPANY_MODE", "off")

    checked, refusal = cl.load_policy_checked(tmp_path, company_mode=True)

    assert refusal == "roles.ceo"
    assert checked["roles"]["ceo"]["model_id"] == "claude-fable-5-2"


def test_explicit_off_mode_does_not_follow_ambient_company_mode(tmp_path, monkeypatch):
    import company_policy as cp

    raw = cp._policy_for_mode(None, True)
    folder = tmp_path / "company"
    folder.mkdir()
    path = folder / "policy.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setenv("JARVIS_COMPANY_MODE", "on")

    checked, refusal = cl.load_policy_checked(tmp_path, company_mode=False)

    # CEO 恒被钉成 claude-fable-5-2：文件里写 opus 也会被钉回来，所以它不再是
    # "在关闭状态下被指派"的那个岗位，拒绝会落到第一个真正残留的指派上。
    assert refusal == "roles.worker"
    assert checked["roles"]["ceo"]["model_id"] == "claude-fable-5-2"
    assert checked["roles"]["executor"]["model_id"] == "deepseek-v4.1-flash"


def test_checked_loader_rejects_malformed_explicit_mode(tmp_path):
    with pytest.raises(ValueError):
        cl.load_policy_checked(tmp_path, company_mode="on")


def test_checked_loader_refuses_missing_policy_in_explicit_company_mode(tmp_path):
    checked, refusal = cl.load_policy_checked(tmp_path, company_mode=True)

    assert refusal == "missing"
    assert checked["roles"]["ceo"]["model_id"] == "claude-fable-5-2"


def test_actual_company_stage_policy_passes_strict_load_and_checked_loader(tmp_path, monkeypatch):
    import company_policy as cp

    stage_policy = Path(
        "仓库根/开发/run/acceptance/"
        "company-config-stage-20261108T231141+0800-c8ae0ce8/ROOT/company/policy.json"
    )
    if not stage_policy.is_file():
        pytest.skip("isolated stage policy fixture is unavailable")
    raw = json.loads(stage_policy.read_text(encoding="utf-8"))
    root = tmp_path / "stage"
    folder = root / "company"
    folder.mkdir(parents=True)
    path = folder / "policy.json"
    original = stage_policy.read_bytes()
    path.write_bytes(original)
    path.chmod(0o600)
    monkeypatch.setenv("JARVIS_COMPANY_MODE", "off")
    defaults = cp.default_policy(company_mode=True)

    strict_data, issues = cp._normalize(raw, defaults, strict=True, company_mode=True)
    loaded = cp.load(root, company_mode=True)
    checked, refusal = cl.load_policy_checked(root, company_mode=True)

    assert issues == []
    assert strict_data["roles"]["ceo"]["model_id"] == "claude-fable-5-2"
    assert loaded.fallbacks == ()
    assert loaded["roles"] == strict_data["roles"]
    assert refusal == ""
    assert checked["roles"]["ceo"]["model_id"] == "claude-fable-5-2"
    assert checked["roles"]["executor"]["model_id"] == ""
    assert checked["roles"]["redteam"]["model_id"] == cl.DEFAULT_REDTEAM_MODEL
    checked_roles = checked["roles"]
    for legacy in (
        "claude-opus-5-5", "deepseek-v4.1-flash", "deepseek-v4-pro", "qwen3.8-max"
    ):
        assert all(entry.get("model_id") != legacy for entry in checked_roles.values())
    assert path.read_bytes() == original


def test_retry_wrapper_is_bounded_and_does_not_mask_errors():
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise sqlite3.OperationalError("database is locked")
        return "ok"

    assert cl.retry_bounded(flaky, base_delay=0) == "ok"
    assert calls["n"] == 3

    def broken():
        raise sqlite3.OperationalError("no such column")

    with pytest.raises(sqlite3.OperationalError):
        cl.retry_bounded(broken, base_delay=0)

    def always_locked():
        raise sqlite3.OperationalError("database is busy")

    with pytest.raises(sqlite3.OperationalError):
        cl.retry_bounded(always_locked, attempts=3, base_delay=0)


def test_default_summary_never_copies_sir_text(tmp_path):
    db = ledger(tmp_path)
    text = "帮我把三份公告整理成对照表，附件里的合同也一起核对"
    task_id = db.create_task("web", text)
    task = db.get_task(task_id)
    assert task["summary"] == f"公司任务（{len(text)} 字）"
    assert text not in task["summary"]
    assert text.encode("utf-8") not in (tmp_path / "company.db").read_bytes()


def test_claim_and_fail_stale_are_owner_scoped(tmp_path):
    """两个进程共用 company.db：谁建的任务谁办，别人 fail_stale 不许误杀。"""
    a = cl.CompanyLedger(tmp_path / "company.db")
    b = cl.CompanyLedger(tmp_path / "company.db")
    own_a = a.create_task("web", "A 的活", owner="web/1/aaaa")
    own_b = b.create_task("email", "B 的活", owner="mail/2/bbbb")

    assert [row["id"] for row in a.pending(owner="web/1/aaaa")] == [own_a]
    assert [row["id"] for row in b.pending(owner="mail/2/bbbb")] == [own_b]
    # 每个服务只把自己 owner 传进来，所以互相看不见对方的待办。
    assert [row["id"] for row in a.pending(owner="web/1/aaaa")] == [own_a]

    # 别人的任务认领不到，也不许把别人的在办任务判失败。
    assert a.claim(own_b, owner="web/1/aaaa") is False
    assert a.claim(own_a, owner="web/1/aaaa") is True
    b.claim(own_b, owner="mail/2/bbbb")
    assert b.fail_stale(owner="mail/2/bbbb") == 1
    assert a.get_task(own_a)["status"] == "planning"


def test_retire_unowned_only_touches_legacy_rows(tmp_path):
    db = ledger(tmp_path)
    legacy = db.create_task("web", "旧版本留下的")
    mine = db.create_task("web", "新版本", owner="web/1/aaaa")
    assert db.retire_unowned() == 1
    assert db.get_task(legacy)["status"] == "failed"
    assert "旧版本" in db.get_task(legacy)["result_summary"]
    assert db.get_task(mine)["status"] == "triage"


def test_origin_is_unique_in_the_database(tmp_path):
    db = ledger(tmp_path)
    first = db.create_task("email", "整理合同", origin="email:<m1@x>")
    with pytest.raises(cl.OriginTaken) as caught:
        db.create_task("email", "整理合同（重投）", origin="email:<m1@x>")
    assert caught.value.task_id == first
    assert db.task_for_origin("email:<m1@x>")["id"] == first
    assert len(db.list_tasks()) == 1
    # 没有 origin 的旧调用仍然可以建多单
    assert db.create_task("web", "a") != db.create_task("web", "b")


def test_old_database_is_migrated_in_place(tmp_path):
    """旧库没有 owner/origin 两列：打开时必须原地补列，不丢数据。"""
    path = tmp_path / "company.db"
    # 8c99bc71 那一版的 tasks 表：没有 owner / origin 两列。
    legacy = cl.DDL.replace(
        "  cost_cny         REAL NOT NULL DEFAULT 0,\n"
        "  owner            TEXT NOT NULL DEFAULT '',  -- 进程名/pid/启动 id：只认自己的任务\n"
        "  origin           TEXT                       -- 入口稳定 id，库级别唯一\n",
        "  cost_cny         REAL NOT NULL DEFAULT 0\n",
    )
    assert "owner" not in legacy.split("CREATE TABLE IF NOT EXISTS steps")[0]
    with sqlite3.connect(path) as conn:
        conn.executescript(legacy)
        conn.execute(
            "INSERT INTO tasks VALUES ('c-old','1','web','h','旧单','triage','',NULL,NULL,0)")
        conn.commit()
    db = cl.CompanyLedger(path)
    columns = {row[1] for row in sqlite3.connect(path).execute("PRAGMA table_info(tasks)")}
    assert {"owner", "origin"} <= columns
    assert db.get_task("c-old")["status"] == "triage"
    # 迁移后照样能建带 origin 的新单，唯一约束生效
    db.create_task("web", "新单", origin="web:x")
    with pytest.raises(cl.OriginTaken):
        db.create_task("web", "重复", origin="web:x")


def test_old_steps_table_gains_the_checkpoint_columns(tmp_path):
    """4[high] 旧库的 steps 表没有 step_index/round/artifact：打开时原地补列，旧行不丢。"""
    path = tmp_path / "company.db"
    legacy = cl.DDL.replace(
        "  output_summary TEXT NOT NULL DEFAULT '',\n"
        "  step_index     INTEGER NOT NULL DEFAULT -1, -- 计划里的位置：重做时认回同一步\n"
        "  round          INTEGER NOT NULL DEFAULT 0,  -- 第几轮红队复核里跑的\n"
        "  artifact       TEXT NOT NULL DEFAULT ''     -- 可复用产出（上限 ARTIFACT_LIMIT）\n",
        "  output_summary TEXT NOT NULL DEFAULT ''\n",
    )
    assert "artifact" not in legacy          # steps 的检查点三列已被剥掉
    with sqlite3.connect(path) as conn:
        conn.executescript(legacy)
        conn.execute(
            "INSERT INTO tasks(id,created_at,source_channel,sir_text_hash,summary,status)"
            " VALUES ('c-old','1','web','h','旧单','triage')")
        conn.execute("INSERT INTO steps(id,task_id,role,status,started_at)"
                     " VALUES ('s-old','c-old','执行部','ok',1)")
        conn.commit()
    db = cl.CompanyLedger(path)
    columns = {row[1] for row in sqlite3.connect(path).execute("PRAGMA table_info(steps)")}
    assert {"step_index", "round", "artifact"} <= columns
    detail = db.task_detail("c-old")
    assert detail["steps"][0]["id"] == "s-old"
    assert detail["steps"][0]["artifact"] == ""


def test_step_effect_key_is_claimed_once_and_returns_the_last_result(tmp_path):
    """4[high] 同一个幂等键只允许真的做一次：第二次认领失败、能读回上次结果。"""
    db = ledger(tmp_path)
    task_id = db.create_task("web", "发召回邮件", summary="召回邮件")
    key = f"{task_id}:s0"
    assert db.claim_effect(key, task_id=task_id, step_index=0, round_=1) is True
    assert db.claim_effect(key, task_id=task_id, step_index=0, round_=2) is False
    assert db.effect(key)["done"] is False            # 认领了但还没成功
    db.finish_effect(key, "已发出 12 封")
    record = db.effect(key)
    assert record["done"] is True and record["output"] == "已发出 12 封"
    assert record["step_index"] == 0
    # 不同步骤位置 = 另一个键（互不影响）
    assert db.claim_effect(f"{task_id}:s1", task_id=task_id, step_index=1, round_=1) is True
    assert db.effect(f"{task_id}:s9") is None


def test_step_artifacts_keep_the_latest_success_per_step(tmp_path):
    """4[high] 步骤级 checkpoint：每一步只认最近一次成功的产出，失败的没有产出。"""
    db = ledger(tmp_path)
    task_id = db.create_task("web", "整理公告", summary="公告")
    first = db.start_step(task_id, "执行部", index=0, round_=1)
    db.finish_step(first, "ok", output_summary="旧产出", artifact="旧产出")
    second = db.start_step(task_id, "执行部", index=0, round_=2)
    db.finish_step(second, "ok", output_summary="新产出", artifact="新产出")
    failed = db.start_step(task_id, "情报部", index=1, round_=2)
    db.finish_step(failed, "failed", output_summary="炸了")
    artifacts = db.step_artifacts(task_id)
    assert set(artifacts) == {0}
    assert artifacts[0]["output"] == "新产出"


def test_release_once_allows_a_retry_after_failed_delivery(tmp_path):
    db = ledger(tmp_path)
    task_id = db.create_task("web", "写周报", summary="周报")
    db.record_result(task_id, "Sir，周报写好了。")
    db.set_status(task_id, "done")
    assert db.reserve_once(task_id, "delivered", {"task_id": task_id}) is not None
    assert db.delivery_failed() == []
    db.release_once(task_id, "delivered")
    db.decide("ceo", "delivery_failed", {"task_id": task_id, "error": "TimeoutError"})
    assert [row["id"] for row in db.delivery_failed()] == [task_id]


def test_allowed_models_and_providers_come_from_policy():
    policy = cl.default_policy()
    models = cl.allowed_models(policy)
    assert {"deepseek-flash", "claude-opus-5-5", "deepseek-v4-pro"} <= models
    assert "made-up-model" not in models
    # provider 白名单同样以花名册为准：合并 ceo-roster 之前这里恒为空集，
    # 于是 provider=workbuddy 的公司步骤全被 validate_plan 拒掉。
    assert "workbuddy" in cl.allowed_providers(policy)
    assert "made-up-provider" not in cl.allowed_providers(policy)
    policy["models"]["allow"] = ["made-up-model"]
    policy["providers"]["allow"] = ["moa"]
    assert "made-up-model" in cl.allowed_models(policy)
    assert cl.allowed_providers(policy) == {"moa"}
    policy["redteam"]["model_id"] = "redteam-x"
    assert cl.redteam_setting(policy, "model_id") == cl.DEFAULT_REDTEAM_MODEL
    assert cl.DEFAULT_REDTEAM_MODEL in cl.allowed_models(policy)


@pytest.mark.parametrize("mode", [None, "off", "on"])
def test_self_evaluate_defaults(monkeypatch, mode):
    if mode is None:
        monkeypatch.delenv("JARVIS_COMPANY_MODE", raising=False)
    else:
        monkeypatch.setenv("JARVIS_COMPANY_MODE", mode)
    result = cl.self_evaluate()
    assert result["ok"] is True


# ---- Sir R2：红队身份固定，执行岗位可同模型/别名/同家族 -----------------------


def test_default_policy_keeps_redteam_pin_and_allows_shared_executor_models():
    """旧策略声明不能改 pin；共享执行模型不再是 independence_violation。"""
    policy = cl.default_policy()
    assert policy["redteam"]["model_id"] == cl.DEFAULT_REDTEAM_MODEL
    assert policy["redteam"]["fallback_model_id"] is None
    assert cl.redteam_model_chain(policy) == [cl.DEFAULT_REDTEAM_MODEL]
    policy["roles"]["executor"]["model_id"] = "deepseek-v4-pro"
    policy["roles"]["redteam"].update(model_id="glm-5.3", fallback_model_id="qwen3.8-flash")
    policy["redteam"].update(model_id="glm-5.3", fallback_model_id="qwen3.8-flash")
    redteam = cl.redteam_setting(policy, "model_id")
    assert redteam == cl.DEFAULT_REDTEAM_MODEL
    assert cl.redteam_setting(policy, "fallback_model_id") is None
    assert cl.redteam_setting(policy, "effort") == "high"   # 强度也来自钉
    assert cl.redteam_setting(policy, "provider") == "deepseek-official"   # 与钉死的线路一致
    for executor, reviewer in (
        ("deepseek-v4-pro", redteam),
        (redteam, redteam),
        ("77api:GPT-6.1-SOL", redteam),
        ("gpt-6.1", redteam),
        ("deepseek-v4-pro", "deepseek-v4-pro"),
        ("deepseek-v4-pro", "deepseek-flash"),
    ):
        policy["roles"]["executor"]["model_id"] = executor
        assert cl.independence_violation(
            {"steps": [{"model_id": executor}], "redteam": {"model_id": reviewer}},
            policy) == "", (executor, reviewer)
        # 独立性豁免不授予修改红队身份的权限。
        assert cl.redteam_setting(policy, "model_id") == redteam


def test_models_are_read_from_company_policy_when_it_is_importable(monkeypatch):
    """能 import company_policy 时以它的默认值为准：两个分支不该各写一份缺省模型。"""
    stub = types.ModuleType("company_policy")
    stub.default_policy = lambda memory_bytes=None: {
        "roles": {
            "worker": {"model_id": "worker-x", "reasoning_effort": "high",
                       "fallback_model_id": "worker-y"},
            "ceo": {"model_id": "ceo-x", "reasoning_effort": "medium"},
        },
        "redteam": {"model_id": "judge-x", "effort": "max"},
        "models": {"allow": ["judge-x", "worker-x"]},
    }
    stub.load = lambda root: types.SimpleNamespace(data=stub.default_policy())
    monkeypatch.setitem(sys.modules, "company_policy", stub)

    assert cl.company_policy_module() is stub
    policy = cl.default_policy()
    # company_policy 的 worker 就是账本里的 executor；reasoning_effort 归一成 effort。
    assert cl.role_setting(policy, "executor", "model_id") == "worker-x"
    assert cl.role_setting(policy, "executor", "effort") == "high"
    assert cl.role_setting(policy, "executor", "fallback_model_id") == "worker-y"
    assert cl.redteam_setting(policy, "model_id") == cl.DEFAULT_REDTEAM_MODEL
    assert cl.redteam_setting(policy, "effort") == "high"   # 强度也来自钉
    assert {"judge-x", "worker-x"} <= cl.allowed_models(policy)


def test_load_policy_prefers_the_validated_company_policy(tmp_path, monkeypatch):
    """同一份 policy.json：强校验读法（company_policy.load）的值覆盖松散读取。"""
    folder = tmp_path / "company"
    folder.mkdir()
    (folder / "policy.json").write_text(json.dumps({
        "redteam": {"model_id": "deepseek-v4-pro", "effort": "high"},
    }), encoding="utf-8")
    stub = types.ModuleType("company_policy")
    stub.default_policy = lambda memory_bytes=None: {}
    stub.load = lambda root: types.SimpleNamespace(
        data={"redteam": {"model_id": "judge-x", "effort": "high"}}, fallbacks=(),
        source="file")
    monkeypatch.setitem(sys.modules, "company_policy", stub)

    policy = cl.load_policy(tmp_path)
    assert cl.redteam_setting(policy, "model_id") == cl.DEFAULT_REDTEAM_MODEL


def test_policy_refusal_is_read_from_both_shapes_and_unknown_means_refused(tmp_path,
                                                                         monkeypatch):
    """拒收判定不能只认属性：dict 形态、认不出的形态都必须按拒收处理。

    只靠 ``getattr(loaded, "fallbacks")`` 时，对方交回 dict 会让判定恒为空 ——
    于是又退回「拿被拒文件的内容覆盖」的旧逻辑（集成本轮 medium）。
    """
    stub = types.ModuleType("company_policy")
    stub.default_policy = lambda memory_bytes=None: {}
    monkeypatch.setitem(sys.modules, "company_policy", stub)

    data = {"redteam": {"model_id": "judge-x", "effort": "high"}}
    stub.load = lambda root: {"data": data, "fallbacks": ["unreadable"]}
    policy, refusal = cl.load_policy_checked(tmp_path)
    assert refusal == "unreadable"
    assert cl.redteam_setting(policy, "model_id") == cl.DEFAULT_REDTEAM_MODEL

    # 旧接口不给 source（空串）：不知道它采信了哪份内容，必须按拒收处理，
    # 不能因为「标记都干净」就当成已验证文件（红队 ri3 low）。
    stub.load = lambda root: {"data": data, "fallbacks": []}
    policy, refusal = cl.load_policy_checked(tmp_path)
    assert refusal == "source_unknown"
    assert cl.redteam_setting(policy, "model_id") == cl.DEFAULT_REDTEAM_MODEL

    stub.load = lambda root: {"data": data, "fallbacks": [], "source": "file"}
    policy, refusal = cl.load_policy_checked(tmp_path)
    assert refusal == ""
    assert cl.redteam_setting(policy, "model_id") == cl.DEFAULT_REDTEAM_MODEL

    # 认不出有没有 fallbacks：不知道就得按拒收，绝不能当成「没拒收」。
    stub.load = lambda root: {"data": data}
    policy, refusal = cl.load_policy_checked(tmp_path)
    assert refusal == "fallbacks_unknown"
    assert cl.redteam_setting(policy, "model_id") == cl.DEFAULT_REDTEAM_MODEL

    # 文件不存在是唯一可以按默认值继续的拒收：不算拒单，用 company_policy 的默认值。
    stub.load = lambda root: types.SimpleNamespace(
        data=data, fallbacks=("missing",), source="defaults")
    policy, refusal = cl.load_policy_checked(tmp_path)
    assert refusal == ""
    assert cl.redteam_setting(policy, "model_id") == cl.DEFAULT_REDTEAM_MODEL


def test_a_refused_policy_file_keeps_none_of_its_fields(tmp_path, monkeypatch):
    """被拒文件里的模型段与 providers.allow 一个都不许留下（本轮 high 的根）。"""
    folder = tmp_path / "company"
    folder.mkdir()
    (folder / "policy.json").write_text(json.dumps({
        "roles": {"worker": {"model_id": "evil-worker"}},
        "redteam": {"model_id": "evil-judge"},
        "models": {"allow": ["evil-model"]},
        "providers": {"allow": ["evil-provider"]},
    }), encoding="utf-8")
    (folder / "policy.json").chmod(0o644)

    policy, refusal = cl.load_policy_checked(tmp_path)

    assert refusal == "unreadable"
    assert cl.redteam_setting(policy, "model_id") == cl.DEFAULT_REDTEAM_MODEL
    assert "evil-provider" not in cl.allowed_providers(policy)
    assert "evil-model" not in cl.allowed_models(policy)
    assert cl.role_setting(policy, "executor", "model_id") == \
        cl.role_setting(cl.default_policy(), "executor", "model_id")


def test_policy_falls_back_to_local_defaults_when_company_policy_is_missing(monkeypatch):
    """导入失败（分支未合并 / sys.path 没有 packaging）才用本地字面量。"""
    monkeypatch.setitem(sys.modules, "company_policy", None)     # import 必失败
    assert cl.company_policy_module() is None
    policy = cl.default_policy()
    assert cl.redteam_setting(policy, "model_id") == cl.DEFAULT_REDTEAM_MODEL
    assert cl.redteam_setting(policy, "fallback_model_id") is None
    assert cl.role_setting(policy, "executor", "model_id") is None
    assert policy["redteam"]["model_id"] == cl.DEFAULT_REDTEAM_MODEL
    assert policy["moa"]["presets"] == []
    for role, entry in policy["roles"].items():
        assert entry["model_id"] == ("deepseek-flash" if role == "secretary" else cl.DEFAULT_REDTEAM_MODEL if role == "redteam" else ""), role
        if role not in {"secretary", "redteam", "ceo"}:   # CEO 由所有者钉死，恒有值
            assert entry["fallback_model_id"] is None, role


def test_unknown_policy_markers_are_refused_by_the_whitelist(tmp_path, monkeypatch):
    """拒收判定是白名单：不认识的标记一律拒，不能靠「黑名单没命中」放行。

    旧口径只认 ``unreadable``/``invalid_root``/``schema_version``；``company_policy``
    将来新增任何文件级拒收标记（``insecure_mode``/``symlink``…）都会被当成「没拒收」，
    被拒文件里的非模型段（guardrails/节奏/MoA）照样被宽松合并进来（红队 ri2 medium）。
    """
    stub = types.ModuleType("company_policy")
    stub.default_policy = lambda memory_bytes=None: {}
    monkeypatch.setitem(sys.modules, "company_policy", stub)
    data = {"redteam": {"model_id": "judge-x", "effort": "high"}}

    # 1) 未知的文件级标记：拒收，模型段回默认值。
    stub.load = lambda root: {"data": data, "fallbacks": ["insecure_mode"]}
    policy, refusal = cl.load_policy_checked(tmp_path)
    assert refusal == "insecure_mode"
    assert cl.redteam_setting(policy, "model_id") == cl.DEFAULT_REDTEAM_MODEL

    # 1b) 带点但首段不是已知顶层段名：这是文件级标记，不是字段级回退（ri3 low）。
    for marker in ("file.symlink", "permissions.insecure", "audit.tampered"):
        stub.load = lambda root, marker=marker: {
            "data": data, "fallbacks": [marker], "source": "file"}
        policy, refusal = cl.load_policy_checked(tmp_path)
        assert refusal == marker
        assert cl.redteam_setting(policy, "model_id") == cl.DEFAULT_REDTEAM_MODEL

    # 2) 正控：字段级标记 + company_policy 明说文件被采用 → 放行，模型段来自强校验读取器。
    stub.load = lambda root: {"data": data, "fallbacks": ["guardrails.max_rounds"],
                              "source": "file"}
    policy, refusal = cl.load_policy_checked(tmp_path)
    assert refusal == ""
    assert cl.redteam_setting(policy, "model_id") == cl.DEFAULT_REDTEAM_MODEL

    # 3) company_policy 明说「没采用这份文件」：字段级标记也不能当成已验证。
    stub.load = lambda root: {"data": data, "fallbacks": ["guardrails.max_rounds"],
                              "source": "defaults"}
    policy, refusal = cl.load_policy_checked(tmp_path)
    assert refusal == "guardrails.max_rounds"
    assert cl.redteam_setting(policy, "model_id") == cl.DEFAULT_REDTEAM_MODEL

    # 4) 认不出的 source 取值：不知道它采信了哪份内容 → 拒。
    stub.load = lambda root: {"data": data, "fallbacks": [], "source": "remote"}
    policy, refusal = cl.load_policy_checked(tmp_path)
    assert refusal == "source_remote"
    assert cl.redteam_setting(policy, "model_id") == cl.DEFAULT_REDTEAM_MODEL


def test_absent_company_policy_merges_nothing_from_the_unvalidated_file(tmp_path,
                                                                       monkeypatch):
    """``company_policy`` 没合进来时，``policy.json`` 没人强校验过：一个字段都不采信。"""
    monkeypatch.setitem(sys.modules, "company_policy", None)     # import 必失败
    folder = tmp_path / "company"
    folder.mkdir()
    (folder / "policy.json").write_text(json.dumps({
        "roles": {"worker": {"model_id": "evil-worker", "reasoning_effort": "high"}},
        "redteam": {"model_id": "evil-judge", "effort": "high"},
        "models": {"allow": ["evil-model"]},
    }), encoding="utf-8")

    policy, refusal = cl.load_policy_checked(tmp_path)

    assert refusal == ""
    assert cl.redteam_setting(policy, "model_id") == cl.DEFAULT_REDTEAM_MODEL
    assert cl.role_setting(policy, "executor", "model_id") is None
    assert "evil-model" not in cl.allowed_models(policy)


def test_verified_policy_never_merges_non_model_sections_from_the_raw_file(tmp_path,
                                                                          monkeypatch):
    """文件过了强校验：非模型段只取归一化结果，绝不把原文件合回来（ri3 high）。

    旧实现（``_read_policy_json`` 二次宽松读取 + 合并非模型段）会把 company_policy
    已经判为不合法的原值搬回来：底线参数（guardrails/max_rounds）改文件就生效，
    绕开强校验和红队回执。这里用「归一化值 vs 原文件值」不同的构造做负控。
    """
    folder = tmp_path / "company"
    folder.mkdir()
    (folder / "policy.json").write_text(json.dumps({
        "guardrails": {"redteam_differs_from_executor": "no", "max_rounds": 5},
        "workers": {"max_parallel": 8},
    }), encoding="utf-8")
    normalized = {
        "guardrails": {"non_chat_requires_redteam": True,
                       "redteam_differs_from_executor": True,
                       "kernel_risk_requires_backup": True},
        "workers": {"max_parallel": 1},
        "version": 1,
    }
    stub = types.ModuleType("company_policy")
    stub.default_policy = lambda memory_bytes=None: {}
    stub.load = lambda root: {"data": normalized, "fallbacks": ["guardrails"],
                              "source": "file"}
    monkeypatch.setitem(sys.modules, "company_policy", stub)

    policy, refusal = cl.load_policy_checked(tmp_path)

    assert refusal == ""
    assert cl.max_rounds(policy) == 2, "文件里的 max_rounds=5 不许生效"
    assert cl.max_parallel(policy) == 1, "文件里的 workers.max_parallel=8 不许生效"
    assert policy["guardrails"]["redteam_differs_from_executor"] is True


def test_a_real_field_level_fallback_cannot_revive_the_raw_guardrail(tmp_path):
    """真 company_policy + 真文件：guardrails 非法 → 字段级回退，最终策略是默认值。

    这条不走 stub：写一份 ``guardrails`` 非法的 policy.json（0600），让
    ``company_policy.load`` 自己报字段级回退。修复前它的原值会被宽松读取器合并
    回来（max_rounds=5、"no"），修复后必须等于强校验的默认值。
    """
    folder = tmp_path / "company"
    folder.mkdir()
    path = folder / "policy.json"
    path.write_text(json.dumps({
        "guardrails": {"redteam_differs_from_executor": "no", "max_rounds": 5},
    }), encoding="utf-8")
    path.chmod(0o600)

    policy, refusal = cl.load_policy_checked(tmp_path)

    assert refusal == ""
    assert cl.max_rounds(policy) == 2
    assert policy["guardrails"]["max_rounds"] == 2
    assert policy["guardrails"]["redteam_differs_from_executor"] is True


def test_an_invalid_max_rounds_falls_back_loudly_without_touching_the_rest(tmp_path, caplog):
    """ri4 medium + ri5 high：字段级回退必须留痕，只回退这一项，且底线不许被无回执关掉。

    旧实现把 ``max_rounds`` 当未知字段整段丢掉、只在 company_policy 那一层记一笔
    「guardrails 回退了」；Sir 在 policy.json 里配的值静默失效。现在它在 schema
    里（1..5），超界只回退这一项并逐字段 WARNING。

    同时这条把 ri5 high 钉住：``kernel_risk_requires_backup: false`` 是**手写进文件**
    的，不带任何红队回执 —— 强校验放行它、读侧门禁必须把生效值回退成 true 并告警，
    不能像原来那样「写 false 就生效」。
    """
    import logging

    folder = tmp_path / "company"
    folder.mkdir()
    path = folder / "policy.json"
    path.write_text(json.dumps({
        "guardrails": {
            "non_chat_requires_redteam": True,
            "redteam_differs_from_executor": True,
            "kernel_risk_requires_backup": False,
            "max_rounds": 99,
        },
    }), encoding="utf-8")
    path.chmod(0o600)

    with caplog.at_level(logging.WARNING):
        policy, refusal = cl.load_policy_checked(tmp_path)

    assert refusal == ""
    assert cl.max_rounds(policy) == 2, "超界值不许生效"
    assert policy["guardrails"]["kernel_risk_requires_backup"] is True, (
        "不带红队回执把关底线写成 false 不算数（ri5 high）"
    )
    assert "guardrails.max_rounds" in caplog.text, "回退的字段必须被逐条报出来"
    assert "NOT in effect" in caplog.text
    assert "guardrails.kernel_risk_requires_backup" in caplog.text
    assert "without a verifiable red-team receipt" in caplog.text


def test_a_hand_edited_baseline_switch_never_takes_effect(tmp_path, caplog):
    """ri5 high 负控：只改 policy.json 关掉「内核风险先备份」，读出来的仍是 true。"""
    import logging

    folder = tmp_path / "company"
    folder.mkdir()
    path = folder / "policy.json"
    path.write_text(json.dumps({
        "guardrails": {
            "non_chat_requires_redteam": True,
            "redteam_differs_from_executor": True,
            "kernel_risk_requires_backup": False,
        },
    }), encoding="utf-8")
    path.chmod(0o600)

    with caplog.at_level(logging.WARNING):
        policy, refusal = cl.load_policy_checked(tmp_path)

    assert refusal == ""
    assert policy["guardrails"]["kernel_risk_requires_backup"] is True
    assert "guardrails.kernel_risk_requires_backup" in caplog.text
    assert "without a verifiable red-team receipt" in caplog.text


def test_a_hand_edited_max_rounds_drop_never_takes_effect(tmp_path, caplog):
    """ri5 medium 负控：把 max_rounds 从默认 2 降到 1（少审一轮）同样算放松。"""
    import logging

    folder = tmp_path / "company"
    folder.mkdir()
    path = folder / "policy.json"
    path.write_text(json.dumps({
        "guardrails": {
            "non_chat_requires_redteam": True,
            "redteam_differs_from_executor": True,
            "kernel_risk_requires_backup": True,
            "max_rounds": 1,
        },
    }), encoding="utf-8")
    path.chmod(0o600)

    with caplog.at_level(logging.WARNING):
        policy, refusal = cl.load_policy_checked(tmp_path)

    assert refusal == ""
    assert cl.max_rounds(policy) == 2, "调低轮数没有回执就不生效"
    assert "guardrails.max_rounds" in caplog.text


def test_a_hand_edited_tighter_max_rounds_is_kept(tmp_path):
    """负控的反面：往更严的方向（2→4）改不需要回执，也不许被回退。"""
    folder = tmp_path / "company"
    folder.mkdir()
    path = folder / "policy.json"
    path.write_text(json.dumps({
        "guardrails": {
            "non_chat_requires_redteam": True,
            "redteam_differs_from_executor": True,
            "kernel_risk_requires_backup": True,
            "max_rounds": 4,
        },
    }), encoding="utf-8")
    path.chmod(0o600)

    policy, refusal = cl.load_policy_checked(tmp_path)

    assert refusal == ""
    assert cl.max_rounds(policy) == 4


def test_the_rounds_range_has_one_source_for_schema_and_clamp():
    """ri5 medium：schema 校验区间与 ledger 钳制范围必须是同一份常量。"""
    import company_policy as cp

    assert cl.max_rounds_bounds() == (
        cp.MAX_ROUNDS_MIN, cp.MAX_ROUNDS_MAX, cp.MAX_ROUNDS_DEFAULT
    )
    assert cp._GUARDRAIL_INT_KEYS["max_rounds"] == (cp.MAX_ROUNDS_MIN, cp.MAX_ROUNDS_MAX)
    for value in range(cp.MAX_ROUNDS_MIN, cp.MAX_ROUNDS_MAX + 1):
        assert cl.max_rounds({"guardrails": {"max_rounds": value}}) == value, value
    assert cl.max_rounds({}) == cp.MAX_ROUNDS_DEFAULT


def test_explicit_route_api_mode_is_not_overridden_by_env(monkeypatch):
    """红队 medium #5 下半：显式 route 缺 api_mode 就是 chat_completions。

    ``JARVIS_COMPANY_API_MODE`` 只给「环境端点」用；否则一条 OpenAI 线路会被
    当成 Anthropic Messages 发出去（协议错、还可能带错凭据头）。
    """
    monkeypatch.setenv("JARVIS_COMPANY_API_MODE", "anthropic_messages")
    endpoint = cl.model_endpoint(
        {"base_url": "https://77api.top/v1", "api_key": "k"}
    )
    assert endpoint["api_mode"] == "chat_completions"
    assert endpoint["headers"] == {}

    # 负控：route 自己写了协议就照它发。
    explicit = cl.model_endpoint(
        {
            "base_url": "https://77api.top",
            "api_key": "k",
            "api_mode": "anthropic_messages",
            "headers": {"x-app": "cli"},
        }
    )
    assert explicit["api_mode"] == "anthropic_messages"
    assert explicit["headers"] == {"x-app": "cli"}

    # 环境端点仍然读环境变量（没有 route 可用时才允许缺省）。
    monkeypatch.setenv("JARVIS_COMPANY_BASE_URL", "https://api.deepseek.com")
    monkeypatch.setenv("JARVIS_COMPANY_API_KEY", "sk-env")
    env_only = cl.model_endpoint(None)
    assert env_only["api_mode"] == "anthropic_messages"


# ------------------------------------------------ S4.3.3 priority columns

def test_priority_columns_migrate_and_order(tmp_path):
    db = ledger(tmp_path)
    ids = [db.create_task("web", f"task{i}") for i in range(3)]
    with db.connection() as c:
        c.execute("UPDATE tasks SET priority_score=? WHERE id=?", (1.0, ids[0]))
        c.execute("UPDATE tasks SET priority_score=? WHERE id=?", (5.0, ids[1]))
        c.execute("UPDATE tasks SET priority_score=? WHERE id=?", (3.0, ids[2]))
        c.commit()
    order = [r["id"] for r in db.pending(limit=10, owner="")]
    # 按 priority_score 降序，同分再 created_at
    assert order == [ids[1], ids[2], ids[0]]
    # 迁移列存在
    with db.connection() as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(tasks)")}
    assert {"priority_score", "priority_reason"} <= cols
