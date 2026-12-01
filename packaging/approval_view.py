"""审批待批项的**只读统一视图**（审批闸合并 S1）。

背景：待批项现在分散在三个存储里——`tool_policy` 的 `<data_root>/approvals/requests/*.json`、
花钱账本的 sqlite、K1 邮件批复的 sqlite。三处各有自己的状态字段与过期语义，于是
「现在有几件事在等 Sir 点头」没有任何地方答得出来。

本模块只做一件事：**只读**地把三处合成一个视图（`approval_view()`），供控制台/秘书/盯盘读。

三条硬约束（精确版，别过度承诺）：

1. **不写业务数据、不过期**：不构造 ``ToolPolicy``（它的 ``list_pending()`` 会顺手 expire 记录并写盘），
   直接读 request JSON。sqlite 统一 ``mode=ro``——它禁止 SQL 写，但**不禁止 SQLite 自己去拿读锁**，也不保证
   不碰辅助文件：普通库（盘上无 ``-wal``）实测读取前后文件指纹一致；**活跃 WAL 库**可能被 SQLite 创建/更新
   ``-shm``，这一点不隐藏，写在 ``warnings[source]="wal_shm_may_be_touched"`` 里（错误返回也保留该 warning）。
各源的候选路径都可由参数覆盖（测试与迁移用）；缺省按生产布局拼。
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
import os
import stat
import sqlite3
from pathlib import Path
from typing import Any

import redact_util

#: 视图里单条文本的最大长度（超出截断，避免把整段 prompt 塞进控制台）。
#: 待批记录允许出现的已知状态（复审 b2m-2：未知状态不能静默跳过）
_KNOWN_STATES = frozenset({
    "approved", "reserved", "pay_pending", "charged", "charge_failed",
    "charge_unknown", "refunded", "rejected", "expired", "executing",
})

MAX_TEXT = 200
#: 单源最多返回多少条（按时间正序，最老的在前——最老的等得最久）。
MAX_ITEMS = 200
#: 单个来源可用性判定/读取的 sqlite 超时（秒）。只读视图不该等锁。
SQLITE_TIMEOUT = 0.0  # 不等锁：只读视图碰上排他锁就立刻失败并记 error，而不是卡住调用方


def _clip(text: object, limit: int = MAX_TEXT) -> str:
    raw = "" if text is None else str(text)
    try:
        raw = redact_util.scrub(raw)
    except Exception:  # noqa: BLE001 - 脱敏不可用时宁可给记号，也不回显原文
        return "[REDACTION UNAVAILABLE]"
    return raw if len(raw) <= limit else raw[: limit - 1] + "…"


def _now() -> float:
    import time

    return time.time()


def _item(source: str, *, item_id: object, kind: object, target: object,
          risk: object = "", created_at: object = None, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    stamp = None
    try:
        stamp = float(created_at) if created_at is not None else None
    except (TypeError, ValueError, OverflowError):
        stamp = None
    # NaN / ±Infinity 是**非法时间**：它们能通过 float() 却会污染排序键，且 json.dumps 默认会把它们
    # 写成 NaN/Infinity（不是合法 JSON）。一律当缺失处理，视图里只出现有限数。
    if stamp is not None and not math.isfinite(stamp):
        stamp = None
    item: dict[str, Any] = {
        "source": source,
        "id": _clip(item_id, 80),
        "kind": _clip(kind, 40),
        "target": _clip(target),
        "risk": _clip(risk, 20),
        "created_at": stamp,
        "age_s": round(_now() - stamp, 1) if stamp is not None else None,
    }
    if item["age_s"] is not None and not math.isfinite(item["age_s"]):
        item["age_s"] = None
    if extra:
        item.update({k: _clip(v) for k, v in extra.items()})
    return item


# --------------------------------------------------------------------------- #
# 源 1：tool_policy（Sentinel）的待批请求
# --------------------------------------------------------------------------- #

def tool_policy_pending(data_root: Path) -> dict[str, Any]:
    """直接读 ``<data_root>/approvals/requests/*.json``，只取 ``state == "pending"``。

    不构造 ``ToolPolicy``：它的 ``list_pending()`` 会调用 ``_expire``（写盘）。只读视图不该
    改变任何一条记录的状态。
    """
    directory = Path(data_root) / "approvals" / "requests"
    items: list[dict[str, Any]] = []
    # 用 os.scandir 而不是 Path.glob：glob 会把 PermissionError 咽掉，目录不可读时会安静地返回空，
    # 于是「读不了」被伪装成「零待批且健康」。scandir 会把 OSError 抛出来，我们据此记源故障。
    try:
        entries = sorted(os.scandir(directory), key=lambda item: item.name)
    except FileNotFoundError:
        entries = []
    except OSError as exc:
        return {"items": [], "error": "unreadable_requests"}
    paths: list[Path] = []
    unstatable = 0
    for entry in entries:
        if not entry.name.endswith(".json"):
            continue
        try:
            # 复审 b2g-2：DirEntry.is_file 在条目**消失时直接返回 False**（不抛异常），
            # 这样崩掉的 .json 会被静默漏掉、`read_errors` 还显示健康。
            # 改用 lstat：拿不到状态就是"无法确认的待批"，必须计数。
            info = os.lstat(entry.path)
        except OSError:
            unstatable += 1
            continue
        if stat.S_ISREG(info.st_mode):
            paths.append(Path(entry.path))
        else:
            # 复审 b2h-2：符号链接/FIFO/设备文件同样"无法确认是否待批"，
            # 静默跳过还是会少报，必须计入源错误。
            unstatable += 1
    read_errors = unstatable
    for path in paths:
        try:
            payload = path.read_text(encoding="utf-8")
        except OSError:
            read_errors += 1  # 权限/IO 故障是**源故障**，不能当坏记录悄悄跳过
            continue
        except UnicodeDecodeError:
            read_errors += 1  # 非法 UTF-8 同样是源故障（ValueError 家族，别让它逃出函数）
            continue
        try:
            record = json.loads(payload)
        except (ValueError, RecursionError):
            # 复审 finding 1：坏 JSON 原来静默跳过、不计 read_errors ——
            # 结果就是"健康但少报待批"。坏记录同样是源故障，必须计数。
            read_errors += 1
            continue
        if not isinstance(record, dict):
            # 复审 b2g-3：合法 JSON 但不是对象（[] / null / 字符串）同样是坏记录，
            # 之前静默跳过 → 仍然"健康但少报待批"。现在计入源错误。
            read_errors += 1
            continue
        state = record.get("state")
        if not isinstance(state, str) or not state.strip():
            # 复审 b2i-2：缺 state / state 为 null 的记录无法判断是否待批，
            # 静默跳过仍然会"健康但少报待批"，必须计入源错误。
            read_errors += 1
            continue
        if state != "pending":
            if state in _KNOWN_STATES:
                continue      # 明确不是待批：正常跳过
            # 复审 b2m-2：未知状态（拼错/带空格）无法判断是否待批 → 计入源错误，不能静默
            read_errors += 1
            continue
        items.append(
            _item(
                "tool_policy",
                item_id=record.get("approval_id") or path.stem,
                kind=record.get("tool") or record.get("kind"),
                target=record.get("target"),
                risk=record.get("risk"),
                created_at=record.get("created_at"),
                extra={"reason": record.get("reason")} if record.get("reason") else None,
            )
        )
    # 复审 finding 4：各源 created_at 类型不一致时直接 sort 会 TypeError，
    # 一次比较失败就让整个审批视图不可用。统一收敛成 float 再排。
    items.sort(key=lambda it: _sort_stamp(it.get("created_at")))
    # 不在这里截断：截断会让 counts 少报（reviewer r1 high）。视图层统一截 items。
    return {"items": items, "error": ("unreadable_requests" if read_errors else None)}


# --------------------------------------------------------------------------- #
# sqlite 只读小工具
# --------------------------------------------------------------------------- #

def _open_ro(path: Path) -> sqlite3.Connection:
    """只读打开：统一 ``mode=ro``（**不用 immutable**——它关掉锁与变更检测，一致性承诺证不了）。

    WAL 状态不在这里判定：由 :func:`_table_pending` 判定一次后传入，避免同一事实两处各判一次。
    """
    # 用 as_uri 做百分号转义：路径里的 # 会被当成 fragment、? 会被当成查询串起点，
    # 拼字符串会打开错库甚至在默认模式下「创建」一个新库——只读保证就没了。
    #
    # 只用一种策略：``mode=ro``。不做 ``immutable=1``——它会关掉锁与变更检测，对「可能被写入的库」
    # 无法保证读到一致完整的内容，那种承诺我们证不了，就不做。
    #
    # 代价（必须明说）：对**正在写入的 WAL 库**，SQLite 机制上可能创建/更新 ``-shm`` 辅助文件；
    # 这不是我们写业务数据，但确实是文件系统层面的副作用，因此：
    #   * WAL 状态**只判定一次**（打开前读 ``-wal`` 是否存在），同一个判定结果既决定 warning、也用于报告，
    #     不再出现「用 A 策略打开却按 B 策略解释」的不一致；
    #   * 调用方在 ``warnings[source]="wal_shm_may_be_touched"`` 里看到这件事。
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=SQLITE_TIMEOUT)
    connection.row_factory = sqlite3.Row
    return connection


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(row["name"]) for row in rows}


def _table_pending(path: Path, *, table: str, id_columns: tuple[str, ...], kind_column: str | None,
                   target_columns: tuple[str, ...], risk_column: str | None,
                   time_columns: tuple[str, ...], pending_values: tuple[str, ...],
                   state_column: str,
                   projector: Any = None,
                   extra_columns: tuple[str, ...] = ()) -> dict[str, Any]:
    """通用「某表里状态为 pending 的行」读取器：按实际列名自适应，缺列就跳过。"""
    if not Path(path).exists():
        return {"items": [], "error": None, "missing": True}
    # WAL 状态**只在这里判定一次**，且必须基于**解析后**的真实路径：传入的可能是符号链接，
    # 真实库旁边的 -wal 不会出现在链接旁边。
    real_path = Path(path).resolve()
    wal_present = Path(str(real_path) + "-wal").exists()
    degraded = "wal_shm_may_be_touched" if wal_present else None
    try:
        connection = _open_ro(path)
    except sqlite3.Error as exc:
        # 打开过程中失败也不能保证此前没碰过辅助文件：风险 warning 照带
        return {"items": [], "error": type(exc).__name__, "degraded": degraded}
    try:
        columns = _columns(connection, table)
        if not columns:
            # 库在但表不在：schema 错误；连接已打开过，WAL 副作用风险照实带出
            return {"items": [], "error": "table_missing", "degraded": degraded}
        if state_column not in columns:
            return {"items": [], "error": "no_state_column", "degraded": degraded}
        select = [c for c in (*id_columns, kind_column, *target_columns, risk_column, *time_columns,
                              state_column, *extra_columns)
                  if c and c in columns]
        placeholders = ",".join("?" for _ in pending_values)
        query = (
            f"SELECT {', '.join(select)} FROM {table} "
            f"WHERE {state_column} IN ({placeholders})"
        )
        rows = connection.execute(query, pending_values).fetchall()
    except sqlite3.Error as exc:
        return {"items": [], "error": type(exc).__name__, "degraded": degraded}
    finally:
        connection.close()
    degraded = "wal_shm_may_be_touched" if wal_present else None

    items: list[dict[str, Any]] = []
    for row in rows:
        record = dict(row)
        item_id = next((record[c] for c in id_columns if c in record and record[c] not in (None, "")), "")
        kind = record.get(kind_column) if kind_column else ""
        target = next((record[c] for c in target_columns if c in record and record[c]), "")
        risk = record.get(risk_column) if risk_column else ""
        time_column = next((c for c in time_columns if c in record and record[c] is not None), None)
        created = record.get(time_column) if time_column else None
        item = _item("", item_id=item_id, kind=kind, target=target, risk=risk, created_at=created)
        if time_column and time_column.endswith("_ms") and item.get("created_at") is not None:
            item["created_at"] = item["created_at"] / 1000.0
            item["age_s"] = round(_now() - item["created_at"], 1)
        if projector is not None:
            # 每个源的表结构不一样（花钱账本用 payee_name/amount_cents/currency…），
            # 通用读取器只给骨架，源特有的字段由 projector 补齐；它抛错不算整源失败。
            try:
                extra = projector(record)
            except Exception:  # noqa: BLE001 - 单行字段异常只让这条记录缺字段
                # 关键：投影失败时要把通用读取器拼出来的 target **清空**。
                # 它可能是未脱敏的原始列（例如花钱账本的 payee_name 全名），
                # 「只让这条记录缺字段」绝不能变成「退回未脱敏形态」（红队 r1 high）。
                extra = {"target": "", "fields_incomplete": True}
            if isinstance(extra, dict):
                item.update(extra)
        items.append(item)
    return {"items": items, "error": None, "degraded": degraded}


# --------------------------------------------------------------------------- #
# 源 2/3：花钱账本 与 K1 邮件批复
# --------------------------------------------------------------------------- #

def _sort_stamp(value: object) -> float:
    """把 created_at 收敛成可比较的 float；认不出的排最前，绝不抛异常。"""

    try:
        if isinstance(value, bool):
            return 0.0
        if isinstance(value, (int, float)):
            number = float(value)
        elif isinstance(value, str):
            number = float(value.strip())
        else:
            return 0.0
    except (TypeError, ValueError):
        return 0.0
    return number if number == number and abs(number) != float("inf") else 0.0


def _epoch_seconds(value: Any) -> float | None:
    """把 ``created_at`` 之类的值收敛成 epoch 秒；解析不出来返回 ``None``。

    花钱账本存的是 RFC3339 文本，K1/其它源可能是毫秒整数。这里只做读侧换算，
    非法值（含 ``NaN``/``±inf``/空串/乱码）一律 ``None``，绝不让一个坏时间戳把整源打成异常。
    """

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (OverflowError, ValueError):
            # 超大整数（如 10**400）转 float 会抛 OverflowError：坏时间戳只能让本字段为空，
            # 不能把这一行整份投影打掉（红队 r3 medium）。
            return None
        if not math.isfinite(number):
            return None
        # 数字一律按**秒**解释，单位由列名决定（``*_ms`` 由通用读取器先除以 1000），
        # 不按数量级猜：86400000 若被误当毫秒会算成 1970-01-02，而它作为秒是 1972-09-27——
        # 两种单位差 2.7 年，靠「大到像毫秒」去猜必然出错（红队 r1 high / r3 medium）。
        return number
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _amount_text(cents: int | None, currency: str) -> str:
    """分 → 展示金额，**纯整数运算**。

    不能写成 ``cents / 100`` 再 ``:.2f``：超过 2^53 安全整数附近的偶数分会在浮点里丢精度，
    审批时显示的金额就会和 ``amount.cents`` 对不上（红队 r2 medium：9007199254740990 分会显示成 .91）。
    """

    if cents is None:
        return ""
    sign = "-" if cents < 0 else ""
    yuan, fen = divmod(abs(int(cents)), 100)
    text = f"{sign}{yuan}.{fen:02d}"
    return f"{text} {currency}".strip()


def _spend_projection(record: dict[str, Any]) -> dict[str, Any]:
    """花钱请求在待批视图里的形态：Sir 要一眼看清「给谁、多少钱、干什么、还剩多久」。

    安全：
    * 收款方只出**脱敏名**（``redact_util.mask_payee_name``，与账本对外展示同一规则）；
    * ``payee_account_hint`` 之类的账号提示**一律不投影**；
    * ``purpose`` 走既有脱敏并按长度截断。
    """

    payee = record.get("payee_name") or ""
    # 复审 finding 2：platform 原来只 strip 就拼进 target，绕过了 _clip 的脱敏与限长。
    platform = _clip(redact_util.scrub(str(record.get("payee_platform") or "").strip()), 40)
    masked = redact_util.mask_payee_name(payee) if payee else ""
    amount = record.get("amount_cents")
    # 复审 b2e-1/2：currency 与 budget_month 原来直接进公开投影，绕过 _clip —— 现在同样走脱敏+限长。
    currency = _clip(redact_util.scrub(str(record.get("currency") or "").strip()), 8)
    amount_int = amount if isinstance(amount, int) and not isinstance(amount, bool) else None
    created = _epoch_seconds(record.get("created_at"))
    expires = _epoch_seconds(record.get("expires_at"))
    now = _now()
    projection: dict[str, Any] = {
        "target": (masked + (f" @ {platform}" if platform else "")) if masked else "",
        "amount": {"cents": amount_int, "currency": currency},
        "amount_text": _amount_text(amount_int, currency),
        "purpose": redact_util.scrub(str(record.get("purpose") or ""))[:120],
        "budget_month": _clip(redact_util.scrub(str(record.get("budget_month") or "")), 16),
        "expires_at": expires,
        "expires_in_s": round(expires - now, 1) if expires is not None else None,
    }
    if created is not None:
        projection["created_at"] = created
        projection["age_s"] = round(now - created, 1)
    return projection


def spend_pending(db_path: Path) -> dict[str, Any]:
    """花钱账本：``requests`` 表里 ``state='pending'`` 的请求（不含已 reserved/charged）。"""
    result = _table_pending(
        Path(db_path),
        table="requests",
        id_columns=("spend_id", "id"),
        kind_column="kind",
        # 空元组：target **只由** _spend_projection 产生（脱敏形态）。通用读取器若按列名拼，
        # 拼出来的就是 payee_name 全名，投影异常时就会漏出去（红队 r1 high）。
        target_columns=(),
        risk_column="risk",
        time_columns=("created_at", "created_ms", "requested_at"),
        pending_values=("pending",),
        state_column="state",
        projector=_spend_projection,
        # 投影需要的列必须真的取出来：通用读取器只按上面那几个列名 SELECT
        # projector 要读的列都必须列在这里（通用读取器只 SELECT 它认识的列；
        # payee_name/purpose 从 target_columns 里移除后只能从这里进来）。
        extra_columns=("payee_name", "payee_platform", "purpose",
                       "amount_cents", "currency", "budget_month", "expires_at"),
    )
    for item in result["items"]:
        item["source"] = "spend"
    return result


def k1_pending(db_path: Path) -> dict[str, Any]:
    """K1 邮件批复：``k1_approvals`` 表里 ``status='PENDING'`` 的行。"""
    result = _table_pending(
        Path(db_path),
        table="k1_approvals",
        id_columns=("approval_id", "id"),
        kind_column="task_kind",
        target_columns=("target", "operation_type"),
        risk_column="risk",
        time_columns=("created_ms", "created_at"),
        pending_values=("PENDING", "pending"),
        state_column="status",
    )
    for item in result["items"]:
        item["source"] = "k1"  # 毫秒换算已在 _table_pending 里按字段名（*_ms）完成
    return result


# --------------------------------------------------------------------------- #
# 视图
# --------------------------------------------------------------------------- #

class WatchStateUnresolved(RuntimeError):
    """watch 状态目录解析不出来（站点模块不可用）。调用方据此记 error，而不是猜目录。"""


def default_spend_db(data_root: Path, environ: dict[str, str] | None = None) -> Path:
    """花钱账本的真实位置：``<$JARVIS_WATCH_STATE_DIR>/spend/spend.sqlite3``。

    路径来自 ``watch_gateway``（``state = pairs.path.parent``）：``$JARVIS_WATCH_STATE_DIR`` 优先，
    否则用**同一份站点路径解析** ``site_paths.site_path("/var/lib/jarvis-watch")``。
    解析不出来就抛 :class:`WatchStateUnresolved`（由视图记成 ``errors["spend"]``），
    **不会**退回 ``<data_root>/watch`` 去猜一个目录。
    """
    env = dict(os.environ if environ is None else environ)
    # watch_gateway 支持用 JARVIS_WATCH_SPEND_DB 直接覆盖整个库路径；这里必须同源，否则会读错地方。
    direct = env.get("JARVIS_WATCH_SPEND_DB")
    if direct:
        return Path(direct)
    override = env.get("JARVIS_WATCH_STATE_DIR")
    if override:
        state = Path(override)
    else:
        # 与 watch_gateway 完全同源：它用站点默认目录（/var/lib/jarvis-watch），不猜、不做字符串替换。
        try:
            from site_paths import site_path  # noqa: PLC0415 - 与 watch_gateway 同一份站点路径解析

            state = Path(site_path("/var/lib/jarvis-watch"))
        except Exception as exc:  # noqa: BLE001 - 解析不了就明确报错，绝不猜一个目录
            raise WatchStateUnresolved("watch_state_dir_unresolved") from exc
    return state / "spend" / "spend.sqlite3"


def default_k1_db(data_root: Path, environ: dict[str, str] | None = None) -> Path:
    """K1 邮件批复库：``$JARVIS_K1_DB`` 或 ``<data_root>/k1-approval/approvals.sqlite3``。"""
    env = dict(os.environ if environ is None else environ)
    return Path(env.get("JARVIS_K1_DB") or (Path(data_root) / "k1-approval" / "approvals.sqlite3"))


def approval_view(
    data_root: Path,
    *,
    spend_db: Path | None = None,
    k1_db: Path | None = None,
) -> dict[str, Any]:
    """三源合成的只读视图。**永不抛异常**：单源失败只记 ``error``，连 data_root 非法也一样。"""
    root: Path | None
    root_error: str | None = None
    try:
        root = Path(data_root)
    except BaseException as exc:  # noqa: BLE001 - None/非法路径对象/__fspath__ 抛错都收敛
        root, root_error = None, type(exc).__name__
    # data_root 坏了只影响依赖它的源（tool_policy、以及未显式给出路径的 spend/k1）；
    # 显式传入 spend_db / k1_db 的调用方仍然应该拿到那两个源的读取结果。

    def safe(name: str, thunk):
        """逐源兜底：任何异常都只记在**这一源**上，绝不让它中断其它来源。"""
        try:
            return thunk()
        except WatchStateUnresolved as exc:
            return {"items": [], "error": str(exc)}
        except BaseException as exc:  # noqa: BLE001 - 视图永不抛
            return {"items": [], "error": type(exc).__name__}

    def _root_or_raise() -> Path:
        if root is None:
            raise ValueError(root_error or "bad_data_root")
        return root

    def spend_target() -> Path:
        if spend_db is not None:
            return spend_db
        env = dict(os.environ)
        # env 已经给出全部信息时不需要 data_root（data_root 坏了不该连累这一源）
        if env.get("JARVIS_WATCH_SPEND_DB"):
            return Path(env["JARVIS_WATCH_SPEND_DB"])
        if env.get("JARVIS_WATCH_STATE_DIR"):
            # 复审 b2h-4：`default_spend_db` 只用环境变量/站点路径，**从不使用 data_root**。
            # 所以 data_root 坏了不该连累这条源（原来会先 _root_or_raise() 直接报错）。
            return default_spend_db(Path(), env)
        # 复审 b2i-3：`default_spend_db` 全程只用环境变量与站点路径，**从不使用 data_root**，
        # 所以这里根本不需要 root；两处都不设环境变量时也不该被 data_root 的解析错误连累。
        return default_spend_db(Path(), env)

    def k1_target() -> Path:
        if k1_db is not None:
            return k1_db
        env = dict(os.environ)
        if env.get("JARVIS_K1_DB"):
            return Path(env["JARVIS_K1_DB"])
        return default_k1_db(_root_or_raise())

    sources = {
        "tool_policy": safe("tool_policy", lambda: tool_policy_pending(_root_or_raise())),
        "spend": safe("spend", lambda: spend_pending(spend_target())),
        "k1": safe("k1", lambda: k1_pending(k1_target())),
    }
    items: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    errors: dict[str, str] = {}
    warnings: dict[str, str] = {}
    for name, payload in sources.items():
        if not isinstance(payload, dict):  # 理论上不会发生；保险起见仍然隔离
            counts[name] = 0
            errors[name] = "bad_source_payload"
            continue
        source_items = payload.get("items") or []
        counts[name] = len(source_items)
        items.extend(source_items)
        if payload.get("error"):
            errors[name] = str(payload["error"])
        if payload.get("degraded"):
            warnings[name] = str(payload["degraded"])
    # 复审 b2g-6：合并阶段这里也是原始比较，混类型会 TypeError 掀掉整个视图。
    items.sort(key=lambda it: _sort_stamp(it.get("created_at")))
    total = len(items)
    limit = MAX_ITEMS * 3
    return {
        "total": total,
        "counts": counts,
        "errors": errors,
        "warnings": warnings,
        "items": items[:limit],
        "truncated": total > limit,
        "read_only": True,
    }


def main(argv: list[str] | None = None) -> int:
    """命令行走廊：``python approval_view.py <data_root>`` 打印只读视图（控制台/秘书/人工排障用）。"""
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("用法: approval_view.py <data-root> [--spend-db PATH] [--k1-db PATH]", file=sys.stderr)
        return 2
    root = Path(args[0])
    options = {}
    rest = args[1:]
    while rest:
        flag = rest.pop(0)
        if flag in ("--spend-db", "--k1-db") and rest:
            options["spend_db" if flag == "--spend-db" else "k1_db"] = Path(rest.pop(0))
        else:
            print(f"未知参数: {flag}", file=sys.stderr)
            return 2
    view = approval_view(root, **options)
    print(json.dumps(view, ensure_ascii=False, indent=2))
    # 复审 b2n-5：读失败必须反映到退出码，否则监控/脚本会把"读不出来"当成成功。
    errors = view.get("errors") or {}
    if not errors:
        return 0
    sources = ("tool_policy", "spend", "k1")
    failed = [name for name in sources if name in errors]
    return 3 if len(failed) == len(sources) else 1


if __name__ == "__main__":
    raise SystemExit(main())

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "approval_view",
        "domain": "observability_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
