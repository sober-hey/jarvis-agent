"""静态守卫：除白名单外，任何 packaging/*.py 不许直接调 §5.5 的 Sir 出口。

用 ast 遍历（不 import 产品模块）。匹配调用名：属性调用的 .attr 或裸名调用的 .id。
对通用名 enqueue 额外要求接收者文本含 'outreach'（排除 backend.enqueue 等无关方法）。
白名单两档：整文件（出口定义处 + CORE Sir 对话路径）与「文件 + 外层函数名」。
"""
from __future__ import annotations

import ast
from pathlib import Path

# §5.5 七类出口（daemon_timeline 以字符串常量单独查）
SIR_EXITS = {
    "enqueue_intent", "enqueue", "append_timeline",
    "queue_waiting_notice", "write_outbox_draft", "queue_sir_confirmation_mail",
}

# 整文件放行：出口定义处（outreach/task_api/task_workers）+ 新门面（presenter）。
# 注意（01 裁决 D-3-2）：daemon_wiring.py **不整文件放行**，它只放行下面 PAIR_WHITELIST 里
# 逐个列出的 Sir 对话/三类亲批路径——P0 复审发现最大的串线源就在 contact() 里，
# 整文件放行会让本守卫对它失明。
WHOLE_FILE_WHITELIST = {
    "presenter.py",      # 新门面：唯一 Sir 出口
    "outreach.py",       # 出口定义处
    "task_api.py",       # 出口定义处（write_outbox_draft / queue_sir_confirmation_mail）
    "task_workers.py",   # 出口定义处（append_timeline / queue_waiting_notice / deliver）
}

# 精确到「文件 + 外层函数名」：只放行真正的 Sir 单渠道调用点
PAIR_WHITELIST = {
    ("company_runner.py", "_deliver_text"),      # Sir 公司单的最终答复（唯一合法出口）
    ("company_steer.py", "notice"),              # Sir 公司改口通知
    ("web_server.py", "_chat_chain"),            # Sir 网页对话
    ("jarvis_socket.py", "company_email_admit"),  # Sir socket/邮件对话
    ("spine_card_delivery.py", "deliver_card"),  # Sir spine 卡片（邮件）
    # reminder_engine 的 Sir 事项提醒（紧急/汇报）是 Sir 单渠道，不是内部事务
    ("reminder_engine.py", "dispatch_urgent"),
    ("reminder_engine.py", "_escalate_if_needed"),
    ("reminder_engine.py", "report_event"),
    # daemon_wiring（01 裁决 D-3-2 精确对，不整文件放行）
    ("daemon_wiring.py", "contact"),               # Sir 主动外联：内部支走 presenter，user 支留在此
    ("daemon_wiring.py", "enqueue_once"),          # Sir 旧路径
    ("daemon_wiring.py", "check_key_requests"),    # 模型 key 请求 = Sir 三类 spend，保留直达
    ("daemon_wiring.py", "_report_dialogue_task"),  # Sir 对话任务结果回报
    ("health_scheduler.py", "_enqueue"),
    ("health_scheduler.py", "_send_pending_critical"),
    ("health_scheduler.py", "_morning"),
}


# --------------------------------------------------------------- Bark / 设备告警出口
# 复审 L-N2：model_alerts（Bark 手机推送）、spend_notify.send_text（Bark）、
# system_alerts.record（Sir 手机 App 系统面板）也是「对 Sir 说话」的渠道——内部单/内部池
# 不许直接把崩溃、暂停等内部事务打到 Sir 的手机与面板上。这里把它们并进静态守卫出口清单。
BARK_MODULES = {
    "model_alerts": {"note_failure"},
    "spend_notify": {"send_text"},
    "system_alerts": {"record"},
}

# 精确到「文件 + 外层函数名」：逐个都是 Sir 设备告警/系统健康告警，内容为系统态或
# Sir 侧业务（不含内部业务内容）。内部单/内部池的路径已改走 presenter digest。
BARK_PAIR_WHITELIST = {
    ("agent_quota.py", "_alert"),                         # 租约对账不一致（系统健康）
    ("attempt_reconcile.py", "alert"),                    # 启动对账收掉未决占位（系统健康）
    ("attempt_reconcile.py", "_run_locked"),              # 对账 upkeep 自身异常
    ("company_runner.py", "_process"),                    # Sir 公司单 CEO 计划失败（Sir 业务）
    ("daemon_wiring.py", "_alert_distillation_failure"),  # 蒸馏失败（系统健康）
    ("item_ledger.py", "_alert"),                         # 事项账本摄入异常
    ("knowledge_base.py", "_alert"),                      # 知识库建库异常
    ("memory_bus.py", "_alert"),                          # 记忆总线异常
    ("memory_index.py", "_alert"),                        # 记忆索引异常
    ("model_alerts.py", "note_failure"),                  # 定义处：推送 + 落面板（Sir 设备告警）
    ("model_group.py", "record_failure"),                 # 模型线路级失败（provider 健康）
    ("model_router.py", "detect_cost_anomaly"),           # 花费异常（Sir spend 监视）
    ("reminder_engine.py", "_alert"),                     # 提醒 tick 失败
    ("resource_monitor.py", "_alert"),                    # 资源监视
    ("role_alerts.py", "alert_role_down"),                # 岗位模型掉线
    ("session_lifecycle.py", "archive_scan"),             # 归档扫描异常
    ("session_registry.py", "register_dispatch_ref"),     # 会话派发登记异常
    ("session_router.py", "route"),                       # 内部来源被 Sir 路由拒收（info 留痕）
    ("session_summary.py", "validate_refs"),              # 摘要引用校验异常
    ("session_summary.py", "_run"),                       # 摘要 upkeep 异常
    # task_workers 只有这两个配对放行（不整文件放行）：Sir 单崩溃告警 + 池暂停告警。
    # 内部单/内部池在这两个函数内部已按 audience 分流到 presenter digest。
    ("task_workers.py", "_alert_admission_zero"),
    ("task_workers.py", "_note_worker_crash"),
    ("watch_gateway.py", "__post_init__"),                # 付款结果未知（Sir spend 亲批）
}


def _is_bark_exit(node: ast.Call) -> bool:
    """模块名限定的 Bark/面板调用（``model_alerts.note_failure`` 等），避免误伤 .record()。"""
    if not isinstance(node.func, ast.Attribute):
        return False
    try:
        recv = ast.unparse(node.func.value).lower()
    except Exception:  # noqa: BLE001
        recv = ""
    for module, names in BARK_MODULES.items():
        if node.func.attr in names and module in recv:
            return True
    return False


def _scan_file_bark(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []

    def walk(node, chain: tuple[str, ...]):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk(child, chain + (child.name,))
            else:
                if isinstance(child, ast.Call) and _is_bark_exit(child):
                    found.append((chain, _callee_name(child), child.lineno))
                walk(child, chain)

    walk(tree, ())
    return found


def test_no_direct_bark_alert_outside_whitelist():
    """内部单/内部池不许直接调 model_alerts / spend_notify / system_alerts（L-N2）。

    这三个模块是 Sir 的手机 Bark 推送与 App 系统面板出口。整文件放行**不适用**于本项：
    即使文件在 WHOLE_FILE_WHITELIST 里（如 task_workers.py），Bark 调用也必须有精确的
    (文件, 外层函数) 白名单，否则判红。
    """
    pkg = Path(__file__).resolve().parent
    offenders = []
    for path in sorted(pkg.glob("*.py")):
        if path.name.startswith("test_"):
            continue
        for chain, name, lineno in _scan_file_bark(path):
            if any((path.name, func) in BARK_PAIR_WHITELIST for func in chain):
                continue
            offenders.append(f"{path.name}:{lineno} {'>'.join(chain) or '<module>'}->{name}")
    assert not offenders, "Sir 设备告警被非白名单调用: " + "; ".join(offenders)


def _callee_name(node: ast.Call) -> str | None:
    f = node.func
    if isinstance(f, ast.Attribute):
        return f.attr
    if isinstance(f, ast.Name):
        return f.id
    return None


def _is_sir_exit(node: ast.Call) -> bool:
    name = _callee_name(node)
    if name not in SIR_EXITS:
        return False
    if name == "enqueue":
        recv = node.func.value if isinstance(node.func, ast.Attribute) else None
        try:
            text = ast.unparse(recv).lower() if recv is not None else ""
        except Exception:  # noqa: BLE001
            text = ""
        return "outreach" in text
    return True


def _scan_file(path: Path):
    """返回 [(外层函数链, 调用名, 行号)]。

    外层函数链是为了认「嵌套 def」：白名单写的是真实业务函数名，
    而调用点常落在它内部的闭包里（例如 company_runner._deliver_text 里的 to_timeline）。
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []

    def walk(node, chain: tuple[str, ...]):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk(child, chain + (child.name,))
            else:
                if isinstance(child, ast.Call) and _is_sir_exit(child):
                    found.append((chain, _callee_name(child), child.lineno))
                walk(child, chain)

    walk(tree, ())
    return found


def test_no_direct_sir_exit_outside_whitelist():
    pkg = Path(__file__).resolve().parent
    offenders = []
    for path in sorted(pkg.glob("*.py")):
        if path.name.startswith("test_"):
            continue
        for chain, name, lineno in _scan_file(path):
            if path.name in WHOLE_FILE_WHITELIST:
                continue
            if any((path.name, func) in PAIR_WHITELIST for func in chain):
                continue
            offenders.append(f"{path.name}:{lineno} {'>'.join(chain) or '<module>'}->{name}")
    assert not offenders, "Sir 出口被非白名单调用: " + "; ".join(offenders)


def test_daemon_timeline_only_in_publish_deliveries():
    """daemon_timeline 子进程只允许在 daemon_wiring.publish_deliveries 里出现。

    注意：daemon_wiring.py 按 01 裁决 D-3-2 不整文件放行，所以这里精确到函数——
    它的 `daemon_timeline.py` 字样必须落在 publish_deliveries 内部。
    """
    pkg = Path(__file__).resolve().parent
    offenders = []
    for path in sorted(pkg.glob("*.py")):
        if path.name.startswith("test_") or path.name in WHOLE_FILE_WHITELIST:
            continue
        if path.name in {"daemon_wiring.py"}:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            hits = [
                node.lineno for node in ast.walk(tree)
                if isinstance(node, ast.Constant) and node.value == "daemon_timeline.py"
            ]
            allowed = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                        and node.name == "publish_deliveries":
                    allowed.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
            offenders.extend(f"{path.name}:{line}" for line in hits if line not in allowed)
            continue
        text = path.read_text(encoding="utf-8")
        if "daemon_timeline.py" in text:
            offenders.append(path.name)
    assert not offenders, "daemon_timeline 出现在非白名单位置: " + ", ".join(offenders)
