"""Product knowledge base: readable conclusions with verifiable provenance.

Knowledge items live in the same append-only ``mind.db`` truth as memory (category
``knowledge.<parent>``), and are projected into ``knowledge_items``.  New items
always start as ``draft`` and never enter default retrieval until a human- or
test-backed ``verify`` promotes them to ``verified``.  Reuse never overwrites the
original source fields.

Import has no side effects.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Sequence

MODULE = "knowledge_base"
VERSION = "1.0"

CATEGORIES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("技术研究", ("模型与算法", "系统与架构", "开源项目")),
    ("工程经验与踩坑", ("环境与构建", "数据库", "并发与时序", "部署与运维")),
    ("工具与模型评测", ("外部API", "本地模型", "框架与库")),
    ("流程方法", ("开发流程", "验收方法", "复盘方法")),
    ("领域资料", ("业务规则", "资料索引")),
)
PARENT_CATEGORIES: tuple[str, ...] = tuple(p for p, _ in CATEGORIES)

VERIFY_KINDS: tuple[str, ...] = (
    "test_log", "measured_record", "independent_model_review", "sir_confirmation",
)

MAX_TITLE = 120
MAX_BODY = 20000


def _data_root(root: Path | None) -> Path:
    return Path(root) if root is not None else Path(os.environ.get("JARVIS_DATA_ROOT", "."))


def _alert(root: Path | None, message: str, alert_id: str) -> None:
    try:
        import system_alerts

        system_alerts.record(root, level="warning", source="knowledge_base",
                             message=str(message)[:200], alert_id=alert_id)
    except Exception:  # noqa: BLE001
        return


def _content_sha16(title: str, body: str) -> str:
    return hashlib.sha256((title + "\n" + body).encode("utf-8")).hexdigest()[:16]


def ensure_categories(root: Path | None = None) -> int:
    from memory_index import open_index

    db = open_index(root)
    try:
        db.execute("BEGIN IMMEDIATE")
        count = 0
        for parent, children in CATEGORIES:
            for child in (("", *children)):
                cur = db.execute(
                    "INSERT OR IGNORE INTO knowledge_categories(parent,child) VALUES(?,?)",
                    (parent, child),
                )
                count += cur.rowcount
                if child == "":
                    continue
        db.execute("COMMIT")
        return count
    finally:
        db.close()


def _category_known(root: Path | None, category: str) -> bool:
    from memory_index import open_index

    if category not in PARENT_CATEGORIES:
        return False
    db = open_index(root)
    try:
        row = db.execute("SELECT 1 FROM knowledge_categories WHERE parent=? LIMIT 1",
                         (category,)).fetchone()
        return row is not None
    finally:
        db.close()


def propose(*, title: str, body: str, category: str, subcategory: str = "",
            tags: Sequence[str] = (), source_uri: str = "", source_session_id: str = "",
            evidence: Sequence[str] = (), root: Path | None = None) -> dict[str, Any] | None:
    import memory_bus
    from memory_index import MemoryIndex

    base = _data_root(root)
    if not title or len(title) > MAX_TITLE:
        return None
    if not body or not str(body).strip() or len(body) > MAX_BODY:
        return None
    if not evidence and not source_uri:
        _alert(base, "knowledge item without source", f"kb-nosource-{time.strftime('%Y%m%d')}")
        return None
    if not _category_known(base, category):
        _alert(base, f"unknown knowledge category {category}",
               f"kb-badcat-{time.strftime('%Y%m%d')}")
        return None
    payload = {
        "schema": "kb-v1",
        "title": title,
        "body": body,
        "category": category,
        "subcategory": subcategory,
        "tags": list(tags),
        "source_uri": source_uri,
        "source_session_id": source_session_id,
        "evidence_ids": list(evidence),
        "idem_key": f"kb:{_content_sha16(title, body)}",
    }
    row = memory_bus.append_entry(f"knowledge.{category}", payload, source="knowledge-base",
                                  root=base, refs=list(evidence))
    if row is not None:
        MemoryIndex(base).sync()
    return row


def _kb_row(root: Path, kb_id: str) -> dict[str, Any] | None:
    from memory_index import open_index

    db = open_index(root)
    try:
        row = db.execute("SELECT * FROM knowledge_items WHERE kb_id=?", (kb_id,)).fetchone()
        return dict(row) if row else None
    finally:
        db.close()


def verified_items(root: Path | None = None, *, include_draft: bool = False,
                   limit: int = 500) -> list[dict[str, Any]]:
    """只读列出可参与检索的知识条目（A-R2 §4-5：检索侧的唯一公开读包装）。

    真源仍是 mind.db，这里读的是 knowledge_items 投影；投影不可读时返回空表，
    绝不让知识库变成检索的必需路径。
    """
    path = _data_root(root) / "state" / "memory" / "memory_index.db"
    if not path.exists():
        return []
    status_clause = ("superseded_by IS NULL" if include_draft
                     else "status='verified' AND superseded_by IS NULL")
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        db.row_factory = sqlite3.Row
        try:
            rows = db.execute(
                "SELECT kb_id,title,body,category,source_session_id,evidence_ids "
                f"FROM knowledge_items WHERE {status_clause} LIMIT ?", (int(limit),)
            ).fetchall()
        finally:
            db.close()
    except Exception:  # noqa: BLE001 - 检索侧读不到就当没有知识条目
        return []
    return [dict(row) for row in rows]


def verify(kb_id: str, *, kind: str, evidence: Sequence[str], verified_by: str,
           root: Path | None = None) -> dict[str, Any] | None:
    import memory_bus
    from memory_index import MemoryIndex

    base = _data_root(root)
    if kind not in VERIFY_KINDS:
        return None
    if not evidence:
        return None
    row = _kb_row(base, kb_id)
    if row is None:
        return None
    if kind == "independent_model_review" and verified_by == row.get("source_session_id"):
        return None
    payload = {
        "schema": "kb-v1", "kb_id": kb_id, "kind": kind, "evidence_ids": list(evidence),
        "verified_by": verified_by, "at": time.time(),
        "idem_key": f"kbverify:{kb_id}:{kind}:{verified_by}",
    }
    entry = memory_bus.append_entry("knowledge.verify", payload, source="knowledge-base",
                                    root=base, refs=list(evidence))
    if entry is not None:
        MemoryIndex(base).sync()
    return entry


def deprecate(kb_id: str, *, superseded_by: str | None = None, reason: str,
              root: Path | None = None) -> dict[str, Any] | None:
    import memory_bus
    from memory_index import MemoryIndex

    base = _data_root(root)
    row = _kb_row(base, kb_id)
    if row is None:
        return None
    payload = {
        "schema": "kb-v1", "kb_id": kb_id, "superseded_by": superseded_by,
        "reason": reason, "at": time.time(),
        "idem_key": f"kbdep:{kb_id}:{superseded_by or ''}",
    }
    entry = memory_bus.append_entry("knowledge.deprecate", payload, source="knowledge-base",
                                    root=base)
    if entry is not None:
        MemoryIndex(base).sync()
    return entry


def record_reuse(kb_id: str, *, session_id: str, root: Path | None = None) -> int | None:
    import memory_bus
    from memory_index import MemoryIndex

    base = _data_root(root)
    row = _kb_row(base, kb_id)
    if row is None:
        return None
    payload = {
        "schema": "kb-v1", "kb_id": kb_id, "session_id": session_id, "at": time.time(),
        "idem_key": f"kbreuse:{kb_id}:{session_id}:{int(time.time()*1000)}",
    }
    entry = memory_bus.append_entry("knowledge.reuse", payload, source="knowledge-base",
                                    root=base)
    if entry is None:
        return None
    MemoryIndex(base).sync()
    updated = _kb_row(base, kb_id)
    return int(updated["reuse_count"]) if updated else 0


# --------------------------------------------------------------------------- #
# Migration: reflection.lessons & recent research outputs (S3.7.4)
# --------------------------------------------------------------------------- #
_LESSON_CATEGORY = [
    (("sqlite", "db", "锁", "事务"), "工程经验与踩坑", "数据库"),
    (("部署", "服务", "launchd"), "工程经验与踩坑", "部署与运维"),
    (("模型", "api", "超时"), "工具与模型评测", "外部API"),
]


def _lesson_category(trigger: str) -> tuple[str, str]:
    low = (trigger or "").lower()
    for needles, parent, child in _LESSON_CATEGORY:
        if any(n in low for n in needles):
            return parent, child
    return "流程方法", "复盘方法"


def import_lessons(*, root: Path, days: int = 3650, dry_run: bool = False) -> dict[str, int]:
    base = Path(root)
    ensure_categories(base)
    reflect = base / "reflection.db"
    result = {"scanned": 0, "proposed": 0, "skipped": 0, "draft_total": 0}
    if not reflect.exists():
        return result
    db = sqlite3.connect(f"file:{reflect}?mode=ro", uri=True, timeout=2.0)
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute(
            "SELECT lesson_key,trigger,action,self_knowledge,count,sources FROM lessons"
        ).fetchall()
    finally:
        db.close()
    for row in rows:
        result["scanned"] += 1
        parent, child = _lesson_category(row["trigger"])
        title = str(row["trigger"] or "经验")[:60]
        body = f"{row['action']}\n{row['self_knowledge']}"
        try:
            sources = json.loads(row["sources"]) if row["sources"] else []
        except Exception:  # noqa: BLE001
            sources = []
        evidence = []
        for src in sources if isinstance(sources, list) else []:
            if isinstance(src, dict):
                day = src.get("day", "")
                for eid in src.get("evidence_ids", []) or []:
                    evidence.append(f"reflection:{day}:{eid}")
        if dry_run:
            result["proposed"] += 1
            continue
        entry = propose(
            title=title, body=body, category=parent, subcategory=child,
            source_uri=f"reflection.db:lesson:{row['lesson_key']}",
            evidence=evidence or [f"reflection.db:lesson:{row['lesson_key']}"],
            root=base,
        )
        if entry is not None:
            result["proposed"] += 1
        else:
            result["skipped"] += 1
    if not dry_run:
        from memory_index import open_index

        idx = open_index(base)
        try:
            result["draft_total"] = int(
                idx.execute("SELECT count(*) FROM knowledge_items WHERE status='draft'").fetchone()[0])
        finally:
            idx.close()
    return result


def import_research(*, root: Path, since_days: int = 30, dry_run: bool = False) -> dict[str, int]:
    base = Path(root)
    ensure_categories(base)
    result = {"scanned": 0, "proposed": 0, "skipped": 0, "draft_total": 0}
    mind = base / "mind.db"
    if not mind.exists():
        return result
    cutoff = time.time() - since_days * 86400
    db = sqlite3.connect(f"file:{mind}?mode=ro", uri=True, timeout=2.0)
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute(
            "SELECT seq,id,payload,created_at FROM entries WHERE category IN "
            "('evolution_research_session','evolution_weekly_completed') ORDER BY seq"
        ).fetchall()
    finally:
        db.close()
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except Exception:  # noqa: BLE001
            continue
        created = payload.get("created_at")
        try:
            ts = float(created) if created is not None else time.time()
        except (TypeError, ValueError):
            ts = time.time()
        if ts < cutoff:
            continue
        result["scanned"] += 1
        topics = payload.get("topics") or []
        title = str(topics[0])[:60] if topics else "研究产出"
        body = str(payload.get("summary") or payload.get("abstract") or title)
        if dry_run:
            result["proposed"] += 1
            continue
        entry = propose(
            title=title, body=body, category="技术研究", subcategory="模型与算法",
            source_uri=f"mind.entries:{row['id']}",
            evidence=[f"mind.entries:{row['id']}"], root=base,
        )
        if entry is not None:
            result["proposed"] += 1
        else:
            result["skipped"] += 1
    if not dry_run:
        from memory_index import open_index

        idx = open_index(base)
        try:
            result["draft_total"] = int(
                idx.execute("SELECT count(*) FROM knowledge_items WHERE status='draft'").fetchone()[0])
        finally:
            idx.close()
    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Knowledge base import")
    parser.add_argument("--data-root", required=True)
    parser.add_argument("--import-lessons", action="store_true")
    parser.add_argument("--import-research", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--days", type=int, default=30)
    args = parser.parse_args(argv)
    base = Path(args.data_root)
    out: dict[str, Any] = {}
    if args.import_lessons:
        out["lessons"] = import_lessons(root=base, dry_run=args.dry_run)
    if args.import_research:
        out["research"] = import_research(root=base, since_days=args.days, dry_run=args.dry_run)
    if not out:
        out["categories"] = ensure_categories(base)
    print(json.dumps(out, ensure_ascii=False))
    return 0


def _bigrams(text: str) -> set[str]:
    import unicodedata

    norm = unicodedata.normalize("NFKC", text or "")
    norm = "".join(ch for ch in norm if ch.isalnum())
    if not norm:
        return set()
    return {norm[i:i + 2] for i in range(len(norm) - 1)} or {norm}


#: 待确认参数 知识库并入全局召回的条数上限
KB_RECALL_LIMIT = 4


def retrieve(root: Path | None = None, query: str = "", *, limit: int = KB_RECALL_LIMIT,
             include_draft: bool = False) -> list[dict[str, Any]]:
    """按关键词把知识库命中并入检索：只读 ``knowledge_items`` 投影，按二元组重合度打分。

    返回 [{kb_id, title, category, content, score}]，按分且降序取前 ``limit`` 条。
    知识库不可读/空库/查询为空一律返回 []（绝不把知识库变成检索的必需路径）。
    """
    q = (query or "").strip()
    if not q:
        return []
    try:
        rows = verified_items(root, include_draft=include_draft, limit=2000)
    except Exception:  # noqa: BLE001
        return []
    qb = _bigrams(q)
    if not qb:
        return []
    scored: list[tuple[float, dict[str, Any]]] = []
    for row in rows:
        title = str(row.get("title") or "")
        body = str(row.get("body") or "")
        cb = _bigrams(title + " " + body)
        if not cb:
            continue
        score = len(qb & cb) / len(qb)
        if score <= 0:
            continue
        scored.append((score, row))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    out: list[dict[str, Any]] = []
    for score, row in scored[:max(0, int(limit))]:
        title = str(row.get("title") or "")
        body = str(row.get("body") or "")
        content = (title + "：" + body) if title else body
        out.append({
            "kb_id": str(row.get("kb_id") or ""),
            "title": title,
            "category": str(row.get("category") or ""),
            "content": content.strip()[:2000],
            "score": round(float(score), 4),
        })
    return out


def _seed_marker(root: Path) -> Path:
    return Path(root) / "state" / "knowledge" / ".seeded"


def ensure_seeded(root: Path | None = None, *, force: bool = False) -> dict[str, Any]:
    """首次 ``JARVIS_KNOWLEDGE_MODE`` 为 on 时自动建库：ensure_categories + 从既有
    lessons/research 产物自动 import（复用 import_lessons/import_research，幂等）。

    幂等：靠 ``state/knowledge/.seeded`` 标记文件；已建库直接返回 ``already=True``。
    off 档不建库、不写标记（返回 ``seeded=False``）。任何异常都不外抛（返回 error 摘要），
    由后台 upkeep 调用，绝不影响主循环。
    """
    import mode_flags

    try:
        if mode_flags.mode("JARVIS_KNOWLEDGE_MODE") == "off":
            return {"seeded": False, "reason": "off"}
    except Exception:  # noqa: BLE001
        return {"seeded": False, "reason": "mode_unavailable"}
    base = _data_root(root)
    marker = _seed_marker(base)
    if marker.exists() and not force:
        return {"seeded": False, "already": True}
    out: dict[str, Any] = {"seeded": True, "at": time.time()}
    try:
        out["categories"] = ensure_categories(base)
    except Exception as exc:  # noqa: BLE001
        out["categories_error"] = type(exc).__name__
    try:
        out["lessons"] = import_lessons(root=base)
    except Exception as exc:  # noqa: BLE001
        out["lessons_error"] = type(exc).__name__
    try:
        out["research"] = import_research(root=base)
    except Exception as exc:  # noqa: BLE001
        out["research_error"] = type(exc).__name__
    try:
        marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        marker.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    return out


def self_evaluate() -> dict[str, object]:
    """Static metadata only: no database, no network."""
    return {
        "module": MODULE,
        "domain": "knowledge_base",
        "current_version": VERSION,
        "known_limitations": [
            "验证只认证据形态，不判断结论在现实中是否仍成立",
            "草稿默认不进检索；迁移条目一律 draft 待人工/Sir 复核",
            "复用与审核都不覆盖来源字段，但也不校验来源链接是否可达",
        ],
        "categories": [p for p, _ in CATEGORIES],
    }


if __name__ == "__main__":
    sys.exit(main())
