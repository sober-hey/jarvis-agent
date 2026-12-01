"""Tests for the eval_curator (增量抽取 / 聚类 / 双标 / CEO 裁决 / 校准闸门 / 版本化 /
充分停止 / off 零行为 / 脱敏)。全部离线：monkeypatch light_judge.judge / ceo_judge.judge
与时钟，不联网、不读生产库。
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from pathlib import Path

import pytest

import ceo_judge
import eval_curator
import light_judge

NOW = 1_700_000_000.0


# --------------------------------------------------------------------------- helpers


def label(belongs: str = "proj-a", *, is_new=True, dc=False, dec=False,
          com=False, risk=False, amb=False, conf=0.92, reason="r") -> dict:
    return {
        "belongs_to": belongs,
        "is_new": is_new,
        "is_direction_change": dc,
        "has_decision": dec,
        "has_commitment": com,
        "has_risk": risk,
        "ambiguous": amb,
        "confidence": conf,
        "reason": reason,
    }


def light_fake(pairs: dict[str, tuple[dict, dict]], default=None):
    """pairs: message -> (labelA, labelB). 依 system_prompt 区分两种标法。

    未在 pairs 里的内容（典型是校准用的种子文本）默认返回一对与人一致的标签，
    让校准闸门通过；需要故意压低一致率的用例自行覆盖对应种子内容。
    """
    fallback = default if default is not None else (label(), label())

    def judge(task, system_prompt, payload, *, schema_keys=None, root=None, **kw):
        content = payload.get("message")
        pair = pairs.get(content, fallback)
        if pair is None:
            return None
        a, b = pair
        return dict(a if system_prompt == eval_curator._PROMPT_A else b)

    return judge


def ceo_fake(verdicts: dict[str, dict | None], default=None):
    def judge(task, system_prompt, payload, *, schema_keys=None, root=None, **kw):
        content = payload.get("message")
        return verdicts.get(content, default)

    return judge


def mk_db(path: Path, messages: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY, timestamp REAL, role TEXT,"
        " content TEXT, display_metadata TEXT)"
    )
    for m in messages:
        meta = json.dumps({"source_channel": m.get("channel", "web")})
        db.execute(
            "INSERT INTO messages (id, timestamp, role, content, display_metadata)"
            " VALUES (?,?,?,?,?)",
            (m["id"], m["timestamp"], m.get("role", "user"), m["content"], meta),
        )
    db.commit()
    db.close()


def seed_row(msg_id: str, chash: str, ts: float, *, belongs="proj-a", is_new=True,
             dc=False, dec=False, com=False, risk=False, amb=False) -> dict:
    return {
        "msg_id": msg_id,
        "content_hash": chash,
        "timestamp": ts,
        "belongs_to": belongs,
        "is_new": is_new,
        "is_direction_change": dc,
        "has_decision": dec,
        "has_commitment": com,
        "has_risk": risk,
        "ambiguous": amb,
        "note": "",
    }


def raw_row(msg_id: str, chash: str, content: str, ts: float, channel="web") -> dict:
    return {
        "msg_id": msg_id,
        "content_hash": chash,
        "content": content,
        "source_channel": channel,
        "timestamp": ts,
        "role": "user",
    }


def write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rows))


def setup(tmp_path: Path, *, seed_rows, raw_rows, messages, mode="on", extra_env=None):
    seed_dir = tmp_path / "seed"
    write_jsonl(seed_dir / "labeled.jsonl", seed_rows)
    write_jsonl(seed_dir / "raw.jsonl", raw_rows)
    (seed_dir / "dev.jsonl").write_text("")
    (seed_dir / "reserve.jsonl").write_text("")
    (seed_dir / "SHA256SUMS").write_text("")
    data_root = tmp_path / "data"
    mk_db(data_root / "engine-home" / "state.db", messages)
    env = {
        "JARVIS_EVAL_CURATOR_MODE": mode,
        "JARVIS_DATA_ROOT": str(data_root),
        "EVAL_CURATOR_SEED_DIR": str(seed_dir),
    }
    env.update(extra_env or {})
    return data_root, seed_dir, env


def standard_seed():
    """3 条人工种子 + 对应 raw 文本，用于校准。全部 is_new=True、其余 False，
    与默认 fake 标签(label())一致，让校准闸门通过。"""
    contents = ["先做评测集", "把周报整理一下", "评估一下方案 A"]
    seed, raw = [], []
    for i, text in enumerate(contents):
        ch = eval_curator.content_hash(text)
        seed.append(seed_row(f"m{i+1}", ch, 1000.0 + i, belongs="proj-a", is_new=True))
        raw.append(raw_row(f"m{i+1}", ch, text, 1000.0 + i))
    return seed, raw


def _empty_args():
    return []


# --------------------------------------------------------------------------- 1. 增量游标


def test_incremental_cursor_skips_before(monkeypatch, tmp_path):
    seed, raw = standard_seed()
    msgs = [
        {"id": 1, "timestamp": 50.0, "content": "很早以前的话"},
        {"id": 2, "timestamp": 200.0, "content": "启动新项目 Z 的评审"},
    ]
    data_root, _, env = setup(tmp_path, seed_rows=seed, raw_rows=raw, messages=msgs)
    # 预置游标：100 之前都视为已处理
    sdir = data_root / "state" / "eval_curator"
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "cursor.json").write_text(json.dumps({"last_timestamp": 100.0, "last_msg_id": None}))
    monkeypatch.setattr(light_judge, "judge",
                        light_fake({}, default=(label(), label())))
    monkeypatch.setattr(ceo_judge, "judge", ceo_fake({}))
    result = eval_curator.run_once(data_root, now=NOW, environ=env)
    assert result.extracted == 1  # 只有 ts=200 的一条


# --------------------------------------------------------------------------- 2. 簇上限 3


def test_cluster_cap_three(monkeypatch, tmp_path):
    seed, raw = standard_seed()
    dups = ["把周报发给我", "把周报发给我。", "把 周报 发给我", "把周报发给我！", "请把周报发给我"]
    msgs = [{"id": i + 1, "timestamp": 2000.0 + i, "content": t} for i, t in enumerate(dups)]
    data_root, _, env = setup(tmp_path, seed_rows=seed, raw_rows=raw, messages=msgs,
                              extra_env={"EVAL_CLUSTER_MAX": "3"})
    pairs = {t: (label(), label()) for t in dups}
    monkeypatch.setattr(light_judge, "judge", light_fake(pairs))
    monkeypatch.setattr(ceo_judge, "judge", ceo_fake({}))
    result = eval_curator.run_once(data_root, now=NOW, environ=env)
    assert result.accepted == 3  # 每簇最多 3
    pool = [json.loads(l) for l in
            (data_root / "state" / "eval_curator" / "candidates.jsonl").read_text().splitlines() if l.strip()]
    reasons = sorted(p["reason"] for p in pool)
    assert reasons.count("cluster_full") == 2


# --------------------------------------------------------------------------- 3. 双标一致才接受


def test_consistent_double_label_accepted(monkeypatch, tmp_path):
    seed, raw = standard_seed()
    msgs = [{"id": 1, "timestamp": 2000.0, "content": "确定立项做知识库 V2"}]
    data_root, _, env = setup(tmp_path, seed_rows=seed, raw_rows=raw, messages=msgs)
    lab = label(belongs="kb-v2", is_new=True, conf=0.95)
    monkeypatch.setattr(light_judge, "judge", light_fake({msgs[0]["content"]: (lab, lab)}))
    monkeypatch.setattr(ceo_judge, "judge", ceo_fake({}))
    result = eval_curator.run_once(data_root, now=NOW, environ=env)
    assert result.accepted == 1
    accepted = [json.loads(l) for l in
                (data_root / "state" / "eval_curator" / "accepted.jsonl").read_text().splitlines() if l.strip()]
    assert accepted[0]["label_source"] == "light"
    assert accepted[0]["belongs_to"] == "kb-v2"


def test_inconsistent_double_label_goes_to_ceo(monkeypatch, tmp_path):
    seed, raw = standard_seed()
    msgs = [{"id": 1, "timestamp": 2000.0, "content": "要不要改方向去做硬件"}]
    data_root, _, env = setup(tmp_path, seed_rows=seed, raw_rows=raw, messages=msgs)
    a = label(belongs="hw", is_new=True, dc=False, conf=0.9)
    b = label(belongs="hw", is_new=True, dc=True, conf=0.9)  # 方向变化不一致
    verdict = label(belongs="hw", is_new=True, dc=True, conf=0.88)
    monkeypatch.setattr(light_judge, "judge", light_fake({msgs[0]["content"]: (a, b)}))
    monkeypatch.setattr(ceo_judge, "judge", ceo_fake({msgs[0]["content"]: verdict}))
    result = eval_curator.run_once(data_root, now=NOW, environ=env)
    assert result.ceo_calls == 1
    assert result.accepted == 1
    accepted = [json.loads(l) for l in
                (data_root / "state" / "eval_curator" / "accepted.jsonl").read_text().splitlines() if l.strip()]
    assert accepted[0]["label_source"] == "ceo"


# --------------------------------------------------------------------------- 4. CEO 上限


def test_ceo_cap_defers(monkeypatch, tmp_path):
    seed, raw = standard_seed()
    msgs = [
        {"id": 1, "timestamp": 2000.0, "content": "候选一要不要改方向"},
        {"id": 2, "timestamp": 2001.0, "content": "候选二要不要改方向"},
    ]
    data_root, _, env = setup(tmp_path, seed_rows=seed, raw_rows=raw, messages=msgs,
                              extra_env={"EVAL_CEO_CAP": "0"})
    a = label(dc=False)
    b = label(dc=True)
    pairs = {m["content"]: (a, b) for m in msgs}
    monkeypatch.setattr(light_judge, "judge", light_fake(pairs))
    monkeypatch.setattr(ceo_judge, "judge", ceo_fake({}))
    result = eval_curator.run_once(data_root, now=NOW, environ=env)
    assert result.ceo_calls == 0
    assert result.accepted == 0
    pool = [json.loads(l) for l in
            (data_root / "state" / "eval_curator" / "candidates.jsonl").read_text().splitlines() if l.strip()]
    assert all(p["reason"] == "ceo_cap_deferred" for p in pool)


# --------------------------------------------------------------------------- 5. 校准闸门


def test_low_calibration_blocks_accept(monkeypatch, tmp_path):
    seed, raw = standard_seed()
    msgs = [{"id": 1, "timestamp": 2000.0, "content": "确定立项做知识库 V2"}]
    data_root, _, env = setup(tmp_path, seed_rows=seed, raw_rows=raw, messages=msgs)
    # 校准：对种子内容返回与人相反的布尔（故意错）→ 一致率 0。
    bad = label(is_new=False, dc=True, dec=True, com=True, risk=True, amb=True, conf=0.9)
    pairs = {raw[i]["content"]: (bad, bad) for i in range(len(raw))}
    pairs[msgs[0]["content"]] = (label(is_new=True, conf=0.95), label(is_new=True, conf=0.95))
    monkeypatch.setattr(light_judge, "judge", light_fake(pairs))
    monkeypatch.setattr(ceo_judge, "judge", ceo_fake({}))
    result = eval_curator.run_once(data_root, now=NOW, environ=env)
    assert result.calibration_passed is False
    assert result.accepted == 0
    pool = [json.loads(l) for l in
            (data_root / "state" / "eval_curator" / "candidates.jsonl").read_text().splitlines() if l.strip()]
    assert all(p["reason"] == "calibration_gate" for p in pool)


# --------------------------------------------------------------------------- 6. 反思不改人工种子


def test_reflection_never_touches_human_seed(monkeypatch, tmp_path):
    seed, raw = standard_seed()
    data_root, _, env = setup(tmp_path, seed_rows=seed, raw_rows=raw, messages=[])
    eval_dir = data_root / "evaluation" / "timeline-session"
    eval_curator.ensure_initialized(data_root, environ=env)
    before = (eval_dir / "labeled.jsonl").read_text()
    sdir = data_root / "state" / "eval_curator"
    sdir.mkdir(parents=True, exist_ok=True)
    seed_copy = [dict(r) for r in seed]
    accepted = [
        dict(
            seed_row(f"a{i}", eval_curator.content_hash(f"x{i}"), 3000.0,
                     belongs="proj-a", is_new=False, dc=True),
            label_source="light",
        )
        for i in range(12)
    ]
    monkeypatch.setattr(light_judge, "judge", light_fake({}, default=(label(), label())))
    refl = eval_curator._run_reflection(data_root, sdir, seed_copy, accepted, NOW,
                                        eval_curator.params(env), None, [10])
    assert refl["auto_only"] is True
    # 人工种子文件与内存里的种子都未被改写
    assert (eval_dir / "labeled.jsonl").read_text() == before
    assert seed_copy == seed


# --------------------------------------------------------------------------- 7. 版本化 / 哈希 / reserve


def test_versioning_hash_and_reserve(tmp_path):
    eval_dir = tmp_path / "eval"
    eval_dir.mkdir()
    # 既有 reserve：mR 必须永远留在 reserve
    write_jsonl(eval_dir / "reserve.jsonl", [{"msg_id": "mR", "content_hash": "e" * 64}])
    seed_rows = [seed_row(f"m{i}", f"{i:064x}", float(i)) for i in range(10)]
    accepted = [
        dict(seed_row(f"a{i}", f"{i+100:064x}", 5000.0 + i), label_source="light")
        for i in range(10)
    ]
    accepted.append(dict(seed_row("mR", "e" * 64, 9000.0), label_source="light"))
    pub = eval_curator.publish_version(eval_dir, seed_rows=seed_rows, accepted_rows=accepted, now=NOW)

    versioned = eval_dir / f"labeled.v{pub['version']}.jsonl"
    assert versioned.is_file()
    # 哈希匹配
    sums = {}
    for line in (eval_dir / "SHA256SUMS").read_text().splitlines():
        if line.strip():
            d, name = line.split(None, 1)
            sums[Path(name.strip()).name] = d
    import hashlib
    assert sums[f"labeled.v{pub['version']}.jsonl"] == hashlib.sha256(versioned.read_bytes()).hexdigest()

    dev = {json.loads(l)["msg_id"] for l in (eval_dir / "dev.jsonl").read_text().splitlines() if l.strip()}
    res = {json.loads(l)["msg_id"] for l in (eval_dir / "reserve.jsonl").read_text().splitlines() if l.strip()}
    labeled = {json.loads(l)["msg_id"] for l in (eval_dir / "labeled.jsonl").read_text().splitlines() if l.strip()}
    assert not dev & res
    assert dev | res == labeled
    assert "mR" in res  # 既有 reserve 不迁移
    assert stat.S_IMODE((eval_dir / "reserve.jsonl").stat().st_mode) == 0o600
    assert stat.S_IMODE(eval_dir.stat().st_mode) == 0o700


# --------------------------------------------------------------------------- 8. 充分即停


def test_sufficient_stops_model_calls(monkeypatch, tmp_path):
    seed, raw = standard_seed()
    data_root, _, env = setup(tmp_path, seed_rows=seed, raw_rows=raw, messages=[],
                              extra_env={
                                  "EVAL_ROUTE_SIZE": "2", "EVAL_MIN_LABELS": "1",
                                  "EVAL_MIN_IS_NEW": "0", "EVAL_MIN_DIRECTION_CHANGE": "0",
                                  "EVAL_MIN_AMBIGUOUS": "0", "EVAL_MIN_DECISION": "0",
                                  "EVAL_MIN_COMMITMENT": "0", "EVAL_MIN_RISK": "0",
                                  "EVAL_MIN_CHANNEL": "0",
                              })

    called = {"n": 0}

    def boom(*a, **k):
        called["n"] += 1
        raise AssertionError("模型不应被调用")

    monkeypatch.setattr(light_judge, "judge", boom)
    monkeypatch.setattr(ceo_judge, "judge", boom)
    result = eval_curator.run_once(data_root, now=NOW, environ=env)
    assert result.state == "sufficient"
    assert called["n"] == 0


# --------------------------------------------------------------------------- 9. off 零行为


def test_off_mode_zero_behavior(monkeypatch, tmp_path):
    seed, raw = standard_seed()
    data_root, _, env = setup(tmp_path, seed_rows=seed, raw_rows=raw,
                              messages=[{"id": 1, "timestamp": 1.0, "content": "hi"}], mode="off")

    def boom(*a, **k):
        raise AssertionError("off 档不得调模型")

    monkeypatch.setattr(light_judge, "judge", boom)
    monkeypatch.setattr(ceo_judge, "judge", boom)
    monkeypatch.setenv("JARVIS_EVAL_CURATOR_MODE", "off")
    result = eval_curator.tick(data_root, environ=env)
    assert result.state == "off"
    # 不建 state 目录、不建评测集目录
    assert not (data_root / "state").exists()
    assert not (data_root / "evaluation").exists()


# --------------------------------------------------------------------------- 10. 脱敏


def test_redaction_not_persisted(monkeypatch, tmp_path):
    seed, raw = standard_seed()
    secret = "联系我 13800138000 邮箱 a@b.com 密钥 sk-abcdef123456 谢谢"
    msgs = [{"id": 1, "timestamp": 2000.0, "content": secret}]
    data_root, _, env = setup(tmp_path, seed_rows=seed, raw_rows=raw, messages=msgs)
    # 抽取即脱敏
    timeline = eval_curator.load_timeline(data_root / "engine-home" / "state.db")
    cands = eval_curator.extract_candidates(timeline, cursor_ts=0.0, cursor_id=None, known_hashes=set())
    assert cands[0]["content"].count("<redacted>") == 3
    assert "13800138000" not in cands[0]["content"]
    # 跑一轮后，我们自己的产物目录不含原始敏感串（输入库是原始数据，本身含敏感串，不在此列）
    monkeypatch.setattr(light_judge, "judge", light_fake({}, default=(label(), label())))
    monkeypatch.setattr(ceo_judge, "judge", ceo_fake({}))
    eval_curator.run_once(data_root, now=NOW, environ=env)
    outputs = [p for p in data_root.rglob("*")
               if p.is_file() and "engine-home" not in p.parts]
    assert outputs  # 确实产生了产物
    for p in outputs:
        blob = p.read_text(errors="ignore")
        for needle in ("13800138000", "a@b.com", "sk-abcdef123456"):
            assert needle not in blob, f"{needle} 落盘到 {p}"


# --------------------------------------------------------------------------- 11. shadow 不并入评测集


def test_shadow_writes_records_not_eval_set(monkeypatch, tmp_path):
    seed, raw = standard_seed()
    msgs = [{"id": 1, "timestamp": 2000.0, "content": "确定立项做知识库 V2"}]
    data_root, _, env = setup(tmp_path, seed_rows=seed, raw_rows=raw, messages=msgs, mode="shadow")
    lab = label(belongs="kb-v2", conf=0.95)
    monkeypatch.setattr(light_judge, "judge", light_fake({msgs[0]["content"]: (lab, lab)}))
    monkeypatch.setattr(ceo_judge, "judge", ceo_fake({}))
    result = eval_curator.run_once(data_root, now=NOW, environ=env)
    eval_dir = data_root / "evaluation" / "timeline-session"
    assert result.state == "shadow"
    assert result.accepted == 0
    assert list(eval_dir.glob("labeled.v*.jsonl")) == []  # 不发布新版本
    assert not (data_root / "state" / "eval_curator" / "accepted.jsonl").exists()
    shadows = list((data_root / "state" / "shadow" / "eval_curator").glob("*.jsonl"))
    assert shadows and "kb-v2" in shadows[0].read_text()


# --------------------------------------------------------------------------- 12. 日报指标来源


def test_digest_metrics_none_when_off_or_absent(tmp_path):
    data_root = tmp_path / "data"
    data_root.mkdir()
    # off 档 → None
    assert eval_curator.digest_metrics(data_root, NOW, environ={
        "JARVIS_EVAL_CURATOR_MODE": "off", "JARVIS_DATA_ROOT": str(data_root)}) is None
    # on 档但无 status.json → None
    assert eval_curator.digest_metrics(data_root, NOW, environ={
        "JARVIS_EVAL_CURATOR_MODE": "on", "JARVIS_DATA_ROOT": str(data_root)}) is None


def test_digest_metrics_present(tmp_path):
    import time as _t
    data_root = tmp_path / "data"
    sdir = data_root / "state" / "eval_curator"
    sdir.mkdir(parents=True)
    (sdir / "status.json").write_text(json.dumps({
        "state": "active", "counts": {"total": 120}, "target": 300,
        "gate": {"agreement": 0.9}, "missing": ["总数 120/300"],
    }))
    day = _t.strftime("%Y-%m-%d", _t.localtime(NOW))
    (sdir / f"tally-{day}.json").write_text(json.dumps({"added": 4, "light": 3, "ceo": 1}))
    info = eval_curator.digest_metrics(data_root, NOW, environ={
        "JARVIS_EVAL_CURATOR_MODE": "on", "JARVIS_DATA_ROOT": str(data_root)})
    assert info["total"] == 120 and info["target"] == 300
    assert info["added_today"] == 4 and info["light_today"] == 3 and info["ceo_today"] == 1
    assert info["agreement_pct"] == 90
    assert info["sufficient"] is False


# --------------------------------------------------------------------------- 13. 多来源合并/去重/渠道
#
# 新增：sources 抽象从多个真实入口（各引擎 home 的 state.db + mind.db 渠道条目）合并 Sir 原话，
# 跨来源按脱敏内容去重、保留 source_channel，并报告各来源条数。


def mk_messages_db(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY, timestamp REAL, role TEXT,"
        " content TEXT, display_metadata TEXT)"
    )
    for r in rows:
        db.execute(
            "INSERT INTO messages (id, timestamp, role, content, display_metadata) VALUES (?,?,?,?,?)",
            (r["id"], r["timestamp"], r.get("role", "user"), r["content"],
             json.dumps({"source_channel": r.get("channel", "web")})),
        )
    db.commit()
    db.close()


def mk_mind_db(path: Path, entries: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE entries (seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT, category TEXT,"
        " created_at TEXT, source TEXT, payload TEXT, refs TEXT)"
    )
    for e in entries:
        db.execute(
            "INSERT INTO entries (id, category, created_at, source, payload, refs) VALUES (?,?,?,?,?,?)",
            (e["id"], e.get("category", "event"), e["created_at"], e["source"],
             json.dumps(e["payload"]), "[]"),
        )
    db.commit()
    db.close()


def _multi_source_root(tmp_path: Path) -> Path:
    root = tmp_path / "data"
    mk_messages_db(root / "engine-home" / "state.db", [
        {"id": 1, "timestamp": 10.0, "content": "网页里说的话", "channel": "web"},
        {"id": 2, "timestamp": 11.0, "content": "重复的一句话", "channel": "web"},
    ])
    mk_messages_db(root / "voice-home" / "state.db", [
        {"id": 1, "timestamp": 12.0, "content": "语音里说的话", "channel": "voice"},
        {"id": 2, "timestamp": 13.0, "content": "重复的一句话", "channel": "voice"},  # 与 engine 重复
    ])
    mk_mind_db(root / "mind.db", [
        {"id": "x1", "source": "voice", "created_at": "2026-01-01T00:00:00+00:00",
         "payload": {"sir_text": "来自 mind 的一句话"}},
        {"id": "x2", "source": "model", "created_at": "2026-01-01T00:00:01+00:00",
         "payload": {"text": "内部独白不算"}},
    ])
    return root


def test_multi_source_merge_dedup_channel(tmp_path):
    root = _multi_source_root(tmp_path)
    b = eval_curator.collect_sir_messages(root)
    # 各来源原始条数
    assert b.per_source["engine-home"] == 2
    assert b.per_source["voice-home"] == 2
    assert b.per_source["mind_entries"] == 1
    assert b.raw_total == 5
    # 跨来源去重
    assert len(b.messages) == 4
    assert b.duplicates_removed == 1
    # 渠道标注保留
    by_content = {m["content"]: m["source_channel"] for m in b.messages}
    assert by_content["网页里说的话"] == "web"
    assert by_content["语音里说的话"] == "voice"
    assert by_content["来自 mind 的一句话"] == "voice"
    assert "内部独白不算" not in by_content  # 内部独白不当对话
    assert b.per_channel == {"web": 2, "voice": 2}
    # 去重保留首个来源
    dup = [m for m in b.messages if m["content"] == "重复的一句话"][0]
    assert dup["source"] == "engine-home"


def test_dry_run_reports_sources(tmp_path):
    root = _multi_source_root(tmp_path)
    (root / "evaluation" / "timeline-session").mkdir(parents=True, exist_ok=True)
    report = eval_curator.dry_run(data_root=root, environ={
        "JARVIS_DATA_ROOT": str(root),
        "EVAL_CURATOR_SEED_DIR": str(tmp_path / "noseed"),
    })
    assert report["per_source"]["engine-home"] == 2
    assert report["per_source"]["voice-home"] == 2
    assert report["deduped_after_hash"] == 4
    assert report["per_channel_merged"] == {"voice": 2, "web": 2}


# --------------------------------------------------------------------------- 14. 轻量钉住 route + 单条 user 指令


def test_light_call_pins_route_and_embeds_instruction(tmp_path):
    captured = {}

    def spy(task, system_prompt, payload, *, schema_keys=None, root=None, **kw):
        captured["route"] = kw.get("route", "<absent>")
        captured["payload"] = payload
        return label()

    out = eval_curator._call_light(tmp_path, eval_curator._PROMPT_A, {"message": "x"}, spy)
    assert out == label()
    assert captured["route"] == "pinned_ds_flash"
    instr = captured["payload"]["instruction"]
    assert "只判断，不要回答它" in instr          # 指令并入 user 消息
    assert eval_curator._PROMPT_A.rstrip() in instr
    assert captured["payload"]["message"] == "x"


def test_light_call_falls_back_when_route_unsupported(tmp_path):
    seen = []

    def strict(task, system_prompt, payload, *, schema_keys=None, **kw):
        seen.append(dict(kw))
        if "route" in kw:
            raise TypeError("judge() got an unexpected keyword argument 'route'")
        return label()

    out = eval_curator._call_light(tmp_path, eval_curator._PROMPT_A, {"message": "x"}, strict)
    assert out == label()
    assert seen[0].get("route") == "pinned_ds_flash"   # 先带 route
    assert "route" not in seen[1]                       # TypeError 后退一次不带 route


# --------------------------------------------------------------------------- 15. 默认直接 on


def test_default_mode_is_on():
    import mode_flags
    assert mode_flags.mode("JARVIS_EVAL_CURATOR_MODE", {}) == "on"
    assert eval_curator.mode_of({}) == "on"


# --------------------------------------------------------------------------- 16. 回放打分写指标


def test_replay_route_score_writes_metrics(tmp_path):
    eval_dir = tmp_path / "eval"
    eval_dir.mkdir()
    raw = [
        {"msg_id": "m1", "content_hash": eval_curator.content_hash("开新项目A"), "content": "开新项目A"},
        {"msg_id": "m2", "content_hash": eval_curator.content_hash("继续项目A"), "content": "继续项目A"},
        {"msg_id": "m3", "content_hash": eval_curator.content_hash("再开项目B"), "content": "再开项目B"},
    ]
    lab = [
        {"msg_id": "m1", "content_hash": raw[0]["content_hash"], "belongs_to": "A",
         "is_new": True, "timestamp": 1.0},
        {"msg_id": "m2", "content_hash": raw[1]["content_hash"], "belongs_to": "A",
         "is_new": False, "timestamp": 2.0},
        {"msg_id": "m3", "content_hash": raw[2]["content_hash"], "belongs_to": "B",
         "is_new": True, "timestamp": 3.0},
    ]
    write_jsonl(eval_dir / "raw.jsonl", raw)
    write_jsonl(eval_dir / "dev.jsonl", lab)
    write_jsonl(eval_dir / "labeled.jsonl", lab)
    (eval_dir / "labeled.v2.jsonl").write_text("")
    data_root = tmp_path / "data"
    data_root.mkdir()

    def route_fn(text, existing):
        if text == "继续项目A" and "A" in existing:
            return "A"
        return None

    res = eval_curator.replay_route_score(
        eval_dir, root=data_root, light_cap=100,
        router=eval_curator.FakeRouter(route_fn), now=NOW,
        environ={"JARVIS_DATA_ROOT": str(data_root)})
    assert res["version"] == 2
    assert res["scored"] == 3
    assert res["accuracy"] == 1.0
    assert res["new_recall"] == 1.0
    score_file = data_root / "state" / "eval_curator" / "route-score-2.json"
    assert score_file.is_file()
    fg = json.loads((data_root / "state" / "feature_guard" / "metrics.json").read_text())
    assert fg["route_accuracy"] == 1.0
    assert fg["route_accuracy_version"] == 2


def test_run_once_replay_after_publish(tmp_path, monkeypatch):
    seed, raw = standard_seed()
    msgs = [{"id": 1, "timestamp": 2000.0, "content": "确定立项做知识库 V2"}]
    data_root, _, env = setup(tmp_path, seed_rows=seed, raw_rows=raw, messages=msgs)
    lab = label(belongs="kb-v2", conf=0.95)
    monkeypatch.setattr(light_judge, "judge", light_fake({msgs[0]["content"]: (lab, lab)}))
    monkeypatch.setattr(ceo_judge, "judge", ceo_fake({}))

    def route_fn(text, existing):
        return None  # 一律判 NEW（这里只验证回放机制被触发并落盘）

    res = eval_curator.run_once(data_root, now=NOW, environ=env, replay=True,
                                router=eval_curator.FakeRouter(route_fn))
    assert res.version is not None
    assert res.replay.get("scored", 0) >= 1
    score_file = data_root / "state" / "eval_curator" / f"route-score-{res.version}.json"
    assert score_file.is_file()
    fg = data_root / "state" / "feature_guard" / "metrics.json"
    assert fg.is_file() and "route_accuracy" in json.loads(fg.read_text())
    # 附 n / at / 版本
    data = json.loads(fg.read_text())
    assert "route_accuracy_n" in data and "route_accuracy_at" in data
    assert "route_accuracy_version" in data


# --------------------------------------------------------------------------- 17. 校准改口径：候选清单 / 无效重试 / 不泄露未来


def _calib_rows(seed, raw):
    """把种子 + raw 拼成带 content 的校准行。"""
    return [{**s, "content": raw[i]["content"]} for i, s in enumerate(seed)]


def test_calibration_prompt_includes_candidate_list(tmp_path):
    """负控：校准 prompt/payload 必须带候选清单（id + 描述 + 代表句）且声明可输出 NEW。

    若把 _calibration_payload 里的 candidate_labels 去掉，本用例会红——这正是负控的意义。
    """
    seed, raw = standard_seed()
    root = tmp_path / "data"
    root.mkdir()
    captured = {}

    def spy(task, system_prompt, payload, *, schema_keys=None, root=None, **kw):
        captured["payload"] = payload
        captured["prompt"] = system_prompt
        return label(is_new=True)  # belongs proj-a + is_new -> 有效标签 NEW

    res = eval_curator.run_calibration(
        root, _calib_rows(seed, raw), size=30, light=spy, light_budget=[100], context_span=3)
    payload = captured["payload"]
    assert "candidate_labels" in payload
    cand = payload["candidate_labels"]
    assert "proj-a" in cand                       # 已有标签在清单里
    assert cand["proj-a"]["examples"]             # 带代表句
    assert "description" in cand["proj-a"]        # 带一句话描述
    assert "NEW" in captured["prompt"]            # 规则声明可输出 NEW
    assert res["scored"] >= 1


def test_calibration_rejects_out_of_list_label(tmp_path):
    """清单外自由文本判无效：重试一次仍无效 -> ok=null、不计分、不进分母。"""
    seed, raw = standard_seed()
    root = tmp_path / "data"
    root.mkdir()
    rows = _calib_rows(seed, raw)
    calls = {"n": 0}

    def fake(task, system_prompt, payload, *, schema_keys=None, root=None, **kw):
        calls["n"] += 1
        return label(belongs="自创的中文短语", is_new=False)  # 不在候选清单内

    res = eval_curator.run_calibration(root, rows, size=30, light=fake, light_budget=[100])
    assert res["scored"] == 0                 # 全部清单外 -> 不计分
    assert res["agreement"] == 0.0
    assert all(d.get("ok") is None for d in res["details"])
    assert calls["n"] == 2 * len(rows)        # 每条都重试了一次（原始 + 重试）


def test_calibration_replay_no_future_leak(tmp_path):
    """按时间回放：每条只拿到它之前的上下文，绝不泄露未来句。"""
    def h(t):
        return eval_curator.content_hash(t)

    rows = [
        {"msg_id": "a", "content": "第一句", "content_hash": h("第一句"),
         "timestamp": 1.0, "belongs_to": "proj-a", "is_new": True},
        {"msg_id": "b", "content": "第二句", "content_hash": h("第二句"),
         "timestamp": 2.0, "belongs_to": "proj-a", "is_new": False},
        {"msg_id": "c", "content": "第三句", "content_hash": h("第三句"),
         "timestamp": 3.0, "belongs_to": "proj-a", "is_new": False},
    ]
    root = tmp_path / "data"
    root.mkdir()
    captured = {}

    def spy(task, system_prompt, payload, *, schema_keys=None, root=None, **kw):
        captured[payload["message_id"]] = list(payload["context_before"])
        return label(belongs="proj-a", is_new=(payload["message_id"] == "a"))

    eval_curator.run_calibration(root, rows, size=30, light=spy, light_budget=[100],
                                 context_span=3)
    assert captured["a"] == []                       # 首句之前无上下文
    assert captured["b"] == ["第一句"]               # 只看到前一句
    assert captured["c"] == ["第一句", "第二句"]     # 只看到前两句
    for before in captured.values():                 # 任何 before 都不含未来句
        assert "第三句" not in before


# --------------------------------------------------------------------------- 18. route_accuracy 24h 限频


def test_route_accuracy_due_24h(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    env = {"JARVIS_DATA_ROOT": str(data), "JARVIS_EVAL_CURATOR_MODE": "on"}
    base_t = NOW
    # 无 metrics -> 需要跑
    assert eval_curator._route_accuracy_due(data, base_t, env) is True
    # 有 route_accuracy 但无时间戳 -> 仍需要跑
    fg = data / "state" / "feature_guard"
    fg.mkdir(parents=True)
    (fg / "metrics.json").write_text(json.dumps({"route_accuracy": 0.99}))
    assert eval_curator._route_accuracy_due(data, base_t, env) is True
    # 写入回放时间戳 -> 24h 内不跑，超过 24h 才跑
    eval_curator._write_route_accuracy_state(data, env, accuracy=0.99, version=2,
                                             at=base_t, n=40)
    assert eval_curator._route_accuracy_due(data, base_t + 3600, env) is False
    assert eval_curator._route_accuracy_due(data, base_t + 23 * 3600, env) is False
    assert eval_curator._route_accuracy_due(data, base_t + 24 * 3600 + 1, env) is True


def test_run_once_route_accuracy_throttled_after_first(tmp_path, monkeypatch):
    """第一轮写 route_accuracy；24h 内再跑不再回放（不重复付费调用）。"""
    seed, raw = standard_seed()
    msgs = [{"id": 1, "timestamp": 2000.0, "content": "确定立项做知识库 V2"}]
    data_root, _, env = setup(tmp_path, seed_rows=seed, raw_rows=raw, messages=msgs)
    lab = label(belongs="kb-v2", conf=0.95)
    monkeypatch.setattr(light_judge, "judge", light_fake({msgs[0]["content"]: (lab, lab)}))
    monkeypatch.setattr(ceo_judge, "judge", ceo_fake({}))

    calls = {"n": 0}

    class CountingRouter(eval_curator.FakeRouter):
        def route(self, msg_id, text, channel):
            calls["n"] += 1
            return super().route(msg_id, text, channel)

    res1 = eval_curator.run_once(data_root, now=NOW, environ=env, replay=True,
                                 router=CountingRouter(lambda t, e: None))
    assert res1.replay.get("scored", 0) >= 1
    first = calls["n"]
    assert first > 0

    res2 = eval_curator.run_once(data_root, now=NOW + 3600, environ=env, replay=True,
                                 router=CountingRouter(lambda t, e: None))
    assert calls["n"] == first       # 24h 内没再回放
    assert not res2.replay           # 未触发回放
