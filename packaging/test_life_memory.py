"""D 包（生活记忆闭环）测试：全离线、全打桩（高德注入 client、轻量模型注入 judge、记忆注入 recorder）。

覆盖设计 §7.4 D7 的八条：两点一线日 / 复杂日纠正 / 48h 过期 / 第二天再问 / 错因进下一次提示词 /
高德日上限 / 健康基线三态 / 开关 off 零行为。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import decision_inbox
import life_memory
import memory_bus
import mode_flags
import senses.digest as digest

TZ = ZoneInfo("Asia/Shanghai")
DAY = "2026-11-23"
HOME = (34.580, 105.720)
WORK = (34.600, 105.730)
SHOP = (34.620, 105.750)
PLAZA = (34.640, 105.760)


# --------------------------------------------------------------------- helpers

def at(day: str, hour: int, minute: int = 0) -> float:
    year, month, date = (int(part) for part in day.split("-"))
    return datetime(year, month, date, hour, minute, tzinfo=TZ).timestamp()


def env(monkeypatch, root: Path, senses: Path) -> None:
    monkeypatch.setenv("JARVIS_SENSES_ROOT", str(senses))
    monkeypatch.setenv("JARVIS_LIFE_MEMORY_MODE", "on")
    monkeypatch.delenv("JARVIS_LIFE_DB", raising=False)
    monkeypatch.delenv("JARVIS_DATA_ROOT", raising=False)
    monkeypatch.delenv("AMAP_API_KEY", raising=False)
    root.mkdir(parents=True, exist_ok=True)
    (senses / "tracks").mkdir(parents=True, exist_ok=True)


def write_tracks(senses: Path, visits: list[tuple[tuple[float, float], int, int, int]]) -> None:
    """visits: [(地点坐标, 开始时, 开始分, 停留分钟)] → 一行一个 overland 批次，10 分钟一个点。"""
    write_tracks_on(senses, DAY, visits)


def write_tracks_on(senses: Path, day: str, visits: list[tuple[tuple[float, float], int, int, int]]) -> None:
    lines = []
    for (lat, lon), hour, minute, minutes in visits:
        year, month, date = (int(part) for part in day.split("-"))
        start = datetime(year, month, date, hour, minute, tzinfo=TZ)
        locations = []
        for step in range(0, minutes + 1, 10):
            moment = start + timedelta(minutes=step)
            locations.append({
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [lon, lat]},
                "properties": {"timestamp": moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")},
            })
        lines.append(json.dumps({"locations": locations}))
    (senses / "tracks" / f"{day}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def label(root: Path, place: tuple[float, float], name: str, kind: str) -> None:
    with life_memory._db(root) as conn:
        life_memory._write_label(conn, place_id=digest._place_id(place[0], place[1]),
                                 lat=place[0], lon=place[1], label=name, kind=kind,
                                 usual_activity="", source="sir_confirmed", now=0.0)


class Judge:
    """轻量模型打桩：按 task 回固定答案，并记下收到的每一次调用。"""

    def __init__(self, **answers):
        self.answers = answers
        self.calls: list[dict] = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        handler = self.answers.get(kwargs["task"])
        if handler is None:
            return None
        return handler(kwargs) if callable(handler) else handler

    def payloads(self, task: str) -> list[dict]:
        return [call["user_payload"] for call in self.calls if call["task"] == task]


class FakeAmap:
    """高德打桩：不发请求，只记调用次数。"""

    def __init__(self):
        self.reverse: list[tuple[float, float]] = []
        self.poi: list[tuple[float, float]] = []

    def reverse_geocode(self, latitude, longitude, *, radius=1000, **kwargs):
        self.reverse.append((latitude, longitude))
        return {"formatted_address": "甘肃省天水市秦州区某路 1 号"}

    def search_poi(self, latitude, longitude, keywords, *, radius=1000, limit=10, **kwargs):
        self.poi.append((latitude, longitude))
        return {"pois": [{"name": "华阳国际商场", "type": "购物中心", "distance_m": 40},
                         {"name": "某小区", "type": "住宅区", "distance_m": 120}]}


@pytest.fixture
def memory(monkeypatch):
    calls: list[dict] = []

    def remember_simple(kind, content, *, scope, source, source_kind, source_ref,
                        importance=0.5, confidence=0.6, idem_key="", root=None, **_kwargs):
        calls.append({"kind": kind, "content": content, "scope": scope, "source": source,
                      "source_kind": source_kind, "source_ref": source_ref,
                      "importance": importance, "idem_key": idem_key})
        return {"id": f"mem-{len(calls)}"}

    monkeypatch.setattr(memory_bus, "remember_simple", remember_simple)
    return calls


def location_infer(**over):
    answer = {"place": "华阳国际商场", "activity": "逛街", "confidence": 0.62, "reason": "周边是商场"}
    answer.update(over)
    return answer


def rows(root: Path, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    with life_memory._db(root) as conn:
        return conn.execute(sql, params).fetchall()


# ------------------------------------------------------------------ 1 两点一线日

def test_two_point_day_is_simple_and_written_to_domain_location(tmp_path, monkeypatch, memory):
    root, senses = tmp_path / "data", tmp_path / "senses"
    env(monkeypatch, root, senses)
    write_tracks(senses, [(HOME, 7, 30, 60), (WORK, 9, 0, 480), (HOME, 19, 30, 150)])
    label(root, HOME, "家", "home")
    label(root, WORK, "公司", "work")
    judge = Judge()

    created = life_memory.analyze_day(root, "location", DAY, now=at(DAY, 19, 0), judge=judge)

    assert len(created) == 3
    assert judge.calls == []  # 已确认的家/公司不调模型
    report = rows(root, "SELECT pattern,text FROM day_reports WHERE domain='location' AND day=?", (DAY,))
    assert len(report) == 1 and report[0]["pattern"] == "simple"
    text = report[0]["text"]
    assert "两点一线" in text and "离家 09:00" in text and "到家 19:30" in text
    assert all(row["state"] == "auto" for row in rows(root, "SELECT state FROM inferences"))
    assert life_memory.pending_cards(root, now=at(DAY, 19, 30)) == []
    written = [call for call in memory if call["scope"] == "domain:location"]
    assert written and written[0]["source_ref"] == f"life:location:{DAY}"
    assert "两点一线" in written[0]["content"]
    assert written[0]["source"] == "life_memory" and written[0]["source_kind"] == "sense"
    # 报告行给日报用：第二天读到昨天那段
    lines = life_memory.report_lines(root, now=at("2026-11-24", 19, 0))
    assert lines and lines[0].startswith("定位：") and "两点一线" in lines[0]


# ------------------------------------------------------------------ 2 复杂日 + 纠正

def _complex_day(tmp_path, monkeypatch, memory, *, rule="先看周边有没有住户区，再判断是不是在朋友家"):
    root, senses = tmp_path / "data", tmp_path / "senses"
    env(monkeypatch, root, senses)
    write_tracks(senses, [(HOME, 7, 30, 60), (WORK, 9, 0, 240), (SHOP, 15, 0, 90), (HOME, 19, 30, 120)])
    label(root, HOME, "家", "home")
    label(root, WORK, "公司", "work")
    analyze_judge = Judge(life_location_infer=location_infer())
    reply_judge = Judge(
        life_reply_parse={"items": [{"no": 1, "verdict": "correct", "truth": "我在朋友家吃饭"}]},
        life_lesson={"cause": "location_error", "rule": rule, "place_label": "朋友家",
                     "place_kind": "home"},
    )
    amap = FakeAmap()
    life_memory.analyze_day(root, "location", DAY, now=at(DAY, 19, 0), amap_client=amap,
                            judge=analyze_judge)
    return root, senses, reply_judge, amap


def test_complex_day_asks_once_then_correction_writes_lesson_and_label(tmp_path, monkeypatch, memory):
    root, _senses, reply_judge, amap = _complex_day(tmp_path, monkeypatch, memory)

    cards = life_memory.pending_cards(root, now=at(DAY, 19, 10))
    assert len(cards) == 1
    card = cards[0]
    assert card["domain"] == "location" and card["day"] == DAY
    assert card["title"] == f"{DAY} 定位分析确认"
    assert "我对 11月23日 的判断，对的回“对”" in card["question"]
    assert "1. 15:00-16:30 在华阳国际商场（置信 0.62），可能在逛街" in card["question"]
    assert amap.poi and amap.reverse  # 逆地理 + 周边搜索都调过

    result = life_memory.apply_reply(root, card["inbox_id"], "1 不对，我在朋友家吃饭",
                                     now=at(DAY, 20, 0), judge=reply_judge)

    assert result == {"ok": True, "confirmed": 0, "corrected": 1, "ignored": 0}
    lessons = rows(root, "SELECT * FROM lessons")
    assert len(lessons) == 1
    assert lessons[0]["truth"] == "我在朋友家吃饭"
    assert lessons[0]["cause"] == "location_error"
    assert lessons[0]["rule"] == "先看周边有没有住户区，再判断是不是在朋友家"
    labels = {row["place_id"]: row for row in rows(root, "SELECT * FROM place_labels")}
    assert any(row["label"] == "朋友家" and row["source"] == "sir_corrected" for row in labels.values())
    report = rows(root, "SELECT text FROM day_reports WHERE domain='location' AND day=?", (DAY,))
    assert report and "朋友家" in report[0]["text"]
    assert life_memory.pending_cards(root, now=at(DAY, 20, 30)) == []
    assert decision_inbox.list_open(root) == []
    inferred = rows(root, "SELECT state,truth FROM inferences WHERE item_no=1")
    assert inferred[0]["state"] == "corrected" and inferred[0]["truth"] == "我在朋友家吃饭"


# ------------------------------------------------------------------ 3 48 小时过期

def test_unanswered_inference_expires_after_48h_and_is_written_off(tmp_path, monkeypatch, memory):
    root, _senses, _reply, _amap = _complex_day(tmp_path, monkeypatch, memory)
    asked_at = at(DAY, 19, 0)

    life_memory.tick(root, now=asked_at + life_memory.LIFE_ASK_TTL_SECONDS + 120)

    state = rows(root, "SELECT state FROM inferences WHERE item_no=1")
    assert state[0]["state"] == "expired"
    text = rows(root, "SELECT text FROM day_reports WHERE domain='location' AND day=?", (DAY,))[0]["text"]
    assert "作废" in text and "华阳国际商场" not in text
    assert life_memory.pending_cards(root, now=asked_at + 200000) == []
    assert decision_inbox.list_open(root) == []


# ------------------------------------------------------------------ 4 第二天仍能问

def test_pending_card_is_still_served_next_day_with_fewer_hours(tmp_path, monkeypatch, memory):
    root, _senses, _reply, _amap = _complex_day(tmp_path, monkeypatch, memory)
    asked_at = at(DAY, 19, 0)

    first = life_memory.pending_cards(root, now=asked_at + 3600)
    later = life_memory.pending_cards(root, now=asked_at + 25 * 3600)

    assert len(first) == 1 and len(later) == 1
    assert first[0]["inbox_id"] == later[0]["inbox_id"]
    assert first[0]["hours_left"] == 47 and later[0]["hours_left"] == 23


# ------------------------------------------------------------------ 5 错因进下一次提示词

def test_next_analysis_payload_carries_previous_lesson_rule(tmp_path, monkeypatch, memory):
    root, senses, reply_judge, _amap = _complex_day(
        tmp_path, monkeypatch, memory, rule="先看周边有没有住户区，再判断是不是在朋友家")
    card = life_memory.pending_cards(root, now=at(DAY, 19, 10))[0]
    life_memory.apply_reply(root, card["inbox_id"], "1 不对，我在朋友家吃饭",
                            now=at(DAY, 20, 0), judge=reply_judge)

    next_day = "2026-11-24"
    write_tracks_on(senses, next_day, [(PLAZA, 14, 0, 90)])
    judge = Judge(life_location_infer=location_infer(place="秦州区万达广场", activity="看电影",
                                                     confidence=0.5))
    life_memory.analyze_day(root, "location", next_day, now=at(next_day, 19, 0),
                            amap_client=FakeAmap(), judge=judge)

    payloads = judge.payloads("life_location_infer")
    assert payloads and "先看周边有没有住户区，再判断是不是在朋友家" in payloads[0]["rules"]
    assert payloads[0]["sir"].startswith("Sir 在甘肃天水")


# ------------------------------------------------------------------ 6 高德日上限

def test_amap_is_not_called_after_daily_cap(tmp_path, monkeypatch, memory):
    root, senses = tmp_path / "data", tmp_path / "senses"
    env(monkeypatch, root, senses)
    write_tracks(senses, [(SHOP, 15, 0, 90)])
    with life_memory._db(root) as conn:
        with life_memory._txn(conn):
            conn.execute("INSERT INTO amap_usage(day,calls) VALUES(?,?)",
                         (DAY, life_memory.LIFE_AMAP_DAILY_CAP))
    amap = FakeAmap()
    judge = Judge()

    life_memory.analyze_day(root, "location", DAY, now=at(DAY, 19, 0), amap_client=amap, judge=judge)

    assert amap.reverse == [] and amap.poi == []
    calls = rows(root, "SELECT calls FROM amap_usage WHERE day=?", (DAY,))[0]["calls"]
    assert calls == life_memory.LIFE_AMAP_DAILY_CAP
    claim = rows(root, "SELECT claim FROM inferences")[0]["claim"]
    assert "（未能分析）" in claim


# ------------------------------------------------------------------ 7 健康三态

def _health_db(senses: Path, history: list[float], today: float) -> None:
    (senses / "health").mkdir(parents=True, exist_ok=True)
    path = senses / "health" / "health.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE points(metric,ts,qty,vmin,vmax)")
    conn.execute("CREATE TABLE sleep(day,sleep_start,sleep_end,total,deep,core,rem,awake,in_bed)")
    start = datetime.fromisoformat(DAY) - timedelta(days=len(history))
    for index, value in enumerate(history):
        day = (start + timedelta(days=index)).date().isoformat()
        conn.execute("INSERT INTO points(metric,ts,qty) VALUES('step_count',?,?)",
                     (day + "T04:00:00Z", value))
    conn.execute("INSERT INTO points(metric,ts,qty) VALUES('step_count',?,?)",
                 (DAY + "T04:00:00Z", today))
    conn.execute("INSERT INTO points(metric,ts,qty) VALUES('resting_heart_rate',?,?)",
                 (DAY + "T04:00:00Z", 58))
    conn.commit()
    conn.close()


VARIED = [8000, 9000, 7000, 8500, 7500, 8200, 7800, 8600, 7400, 8100,
          7900, 8300, 7700, 8400, 7600, 8000, 8800, 7200, 8150, 7850]


def test_health_within_baseline_asks_nothing(tmp_path, monkeypatch, memory):
    root, senses = tmp_path / "data", tmp_path / "senses"
    env(monkeypatch, root, senses)
    _health_db(senses, VARIED, 8200)
    judge = Judge()

    created = life_memory.analyze_day(root, "health", DAY, now=at(DAY, 19, 0), judge=judge)

    assert created == [] and judge.calls == []
    report = rows(root, "SELECT pattern,text FROM day_reports WHERE domain='health' AND day=?", (DAY,))
    assert report[0]["pattern"] == "simple"
    assert "步数 8200" in report[0]["text"] and "都在你平常的范围内" in report[0]["text"]
    assert life_memory.pending_cards(root, now=at(DAY, 19, 30)) == []


def test_health_anomaly_asks_and_confirmation_promotes_to_global(tmp_path, monkeypatch, memory):
    root, senses = tmp_path / "data", tmp_path / "senses"
    env(monkeypatch, root, senses)
    _health_db(senses, VARIED, 20000)
    analyze_judge = Judge(life_health_explain={"explanation": "今天走了两万步，可能是去爬山了",
                                               "confidence": 0.7})
    life_memory.analyze_day(root, "health", DAY, now=at(DAY, 19, 0), judge=analyze_judge)

    cards = life_memory.pending_cards(root, now=at(DAY, 19, 10))
    assert len(cards) == 1 and cards[0]["domain"] == "health"
    assert "1. 今天走了两万步，可能是去爬山了（置信 0.70）" in cards[0]["question"]
    payload = analyze_judge.payloads("life_health_explain")[0]
    assert payload["metric"] == "steps" and payload["today"] == 20000.0

    life_memory.apply_reply(root, cards[0]["inbox_id"], "对",
                            now=at(DAY, 20, 0), judge=Judge(life_reply_parse={"items": [
                                {"no": 1, "verdict": "yes", "truth": ""}]}))

    promoted = [call for call in memory if call["scope"] == "global"]
    assert promoted and promoted[0]["idem_key"] == f"life:health:{DAY}:steps"
    assert promoted[0]["importance"] == life_memory.LIFE_PROMOTE_IMPORTANCE
    text = rows(root, "SELECT text FROM day_reports WHERE domain='health' AND day=?", (DAY,))[0]["text"]
    assert "爬山" in text


def test_health_with_too_few_samples_only_reports_numbers(tmp_path, monkeypatch, memory):
    root, senses = tmp_path / "data", tmp_path / "senses"
    env(monkeypatch, root, senses)
    _health_db(senses, [8000, 8100, 7900], 30000)
    judge = Judge()

    life_memory.analyze_day(root, "health", DAY, now=at(DAY, 19, 0), judge=judge)

    assert judge.calls == []
    report = rows(root, "SELECT pattern,text FROM day_reports WHERE domain='health' AND day=?", (DAY,))
    assert report[0]["pattern"] == "simple" and "步数 30000" in report[0]["text"]
    assert life_memory.pending_cards(root, now=at(DAY, 19, 30)) == []


# ------------------------------------------------------------------ 8 开关 off

def test_switch_off_makes_tick_a_noop(tmp_path, monkeypatch):
    root, senses = tmp_path / "data", tmp_path / "senses"
    env(monkeypatch, root, senses)
    monkeypatch.setenv("JARVIS_LIFE_MEMORY_MODE", "off")
    write_tracks(senses, [(HOME, 7, 30, 60)])

    assert life_memory.tick(root, now=at(DAY, 19, 0)) == {
        "analyzed": [], "expired": 0, "backfilled": 0}
    assert not (root / "state" / "life" / "life.db").exists()
    assert life_memory.pending_cards(root, now=at(DAY, 19, 0)) == []
    assert life_memory.report_lines(root, now=at(DAY, 19, 0)) == []


# ------------------------------------------------------------------ 其余口径

def test_no_track_day_is_finalized_as_no_data(tmp_path, monkeypatch, memory):
    root, senses = tmp_path / "data", tmp_path / "senses"
    env(monkeypatch, root, senses)

    assert life_memory.analyze_day(root, "location", DAY, now=at(DAY, 19, 0), judge=Judge()) == []
    report = rows(root, "SELECT pattern,text FROM day_reports WHERE domain='location' AND day=?", (DAY,))
    assert report[0]["pattern"] == "simple" and "没有定位数据" in report[0]["text"]


def test_tick_analyzes_today_only_after_analyze_time(tmp_path, monkeypatch, memory):
    root, senses = tmp_path / "data", tmp_path / "senses"
    env(monkeypatch, root, senses)
    write_tracks(senses, [(HOME, 7, 30, 60)])
    label(root, HOME, "家", "home")

    life_memory.tick(root, now=at(DAY, 8, 0))
    assert rows(root, "SELECT 1 FROM day_reports") == []

    life_memory.tick(root, now=at(DAY, 19, 0))
    days = {row["day"] for row in rows(root, "SELECT day FROM day_reports WHERE domain='location'")}
    assert DAY in days


def test_apply_reply_falls_back_to_local_all_yes(tmp_path, monkeypatch, memory):
    root, _senses, _reply, _amap = _complex_day(tmp_path, monkeypatch, memory)
    card = life_memory.pending_cards(root, now=at(DAY, 19, 10))[0]

    result = life_memory.apply_reply(root, card["inbox_id"], "对，是", now=at(DAY, 20, 0),
                                     judge=Judge())

    assert result == {"ok": True, "confirmed": 1, "corrected": 0, "ignored": 0}
    inferred = rows(root, "SELECT state FROM inferences WHERE item_no=1")
    assert inferred[0]["state"] == "confirmed"
    labels = rows(root, "SELECT label,source FROM place_labels WHERE label='华阳国际商场'")
    assert labels and labels[0]["source"] == "sir_confirmed"


def test_unparsed_reply_keeps_card_open(tmp_path, monkeypatch, memory):
    root, _senses, _reply, _amap = _complex_day(tmp_path, monkeypatch, memory)
    card = life_memory.pending_cards(root, now=at(DAY, 19, 10))[0]

    result = life_memory.apply_reply(root, card["inbox_id"], "随便说点别的", now=at(DAY, 20, 0),
                                     judge=Judge())

    assert result["ok"] is False and result.get("reason") == "unparsed"
    assert rows(root, "SELECT state FROM inferences WHERE item_no=1")[0]["state"] == "asked"
    assert len(life_memory.pending_cards(root, now=at(DAY, 20, 10))) == 1


def test_self_evaluate_is_static(tmp_path):
    info = life_memory.self_evaluate()
    assert info["module"] == "life_memory"
    assert info["current_version"] and info["prompt_version"] == life_memory.PROMPT_VERSION
    assert isinstance(info["known_limitations"], list)


def test_switch_is_registered_in_mode_flags():
    assert mode_flags.REGISTERED["JARVIS_LIFE_MEMORY_MODE"] == (mode_flags.MODES, "on")
    assert mode_flags.mode("JARVIS_LIFE_MEMORY_MODE", {"JARVIS_LIFE_MEMORY_MODE": "off"}) == "off"


def test_shadow_means_off_not_half_on(tmp_path, monkeypatch):
    """复审阻断项 B5：shadow 档必须与日报段同义（都按 off 处理）。

    feature_guard / CEO 巡检会把开关自动降成 shadow。若 _on() 把 shadow 当 on，
    就会出现"分析照跑、卡照开、结论照写进 mind.db，而日报段被隐藏" ——
    卡永远没人能答，48 小时后被批量作废，还以影子观察的名义写下真实记忆。
    """
    import daily_life_section

    root, senses = tmp_path / "data", tmp_path / "senses"
    env(monkeypatch, root, senses)
    monkeypatch.setenv("JARVIS_LIFE_MEMORY_MODE", "shadow")

    assert life_memory._on() is False
    assert daily_life_section.enabled() is False
    assert life_memory.tick(root, now=at(DAY, 19, 0)) == {
        "analyzed": [], "expired": 0, "backfilled": 0}
    assert not (root / "state" / "life" / "life.db").exists()

def _seq(*answers):
    """按调用顺序依次返回给定 dict 的桩（Judge 的 handler 必须是 callable）。"""
    box = {"index": 0}

    def handler(_kwargs):
        index = box["index"]
        box["index"] += 1
        return answers[min(index, len(answers) - 1)]

    return handler


def test_report_lines_are_chronological_and_corrections_use_sir_words(tmp_path, monkeypatch, memory):
    """冒烟实测发现的两处质量问题：日报不按时间排、纠正后的条目丢了时间窗。

    桩必须回 dict（_call_judge 只收 dict）；早前版本喂 list，模型调用降级成
    "在某处（未能分析）"，于是"排序"和"可能在在"两条断言恒真，守不住修复（复审 O34）。
    """
    root, senses = tmp_path / "data", tmp_path / "senses"
    env(monkeypatch, root, senses)
    write_tracks(senses, [(HOME, 7, 0, 60), (PLAZA, 14, 0, 90), (HOME, 19, 0, 60)])
    judge = Judge(life_location_infer=_seq(
        {"place": "某大厦", "activity": "在加班", "confidence": 0.3, "reason": "x"},
        {"place": "某商场", "activity": "在逛街", "confidence": 0.3, "reason": "x"},
        {"place": "某大厦", "activity": "回家", "confidence": 0.3, "reason": "x"},
    ))
    life_memory.analyze_day(root, "location", DAY, now=at(DAY, 18, 30), judge=judge)
    inbox = life_memory.pending_cards(root, now=at(DAY, 19, 0))[0]["inbox_id"]
    life_memory.apply_reply(root, inbox, "1 对 2 对 3 不对，我在朋友家", now=at(DAY, 20, 0),
                            judge=Judge(life_reply_parse={"items": [
                                {"no": 1, "verdict": "yes", "truth": ""},
                                {"no": 2, "verdict": "yes", "truth": ""},
                                {"no": 3, "verdict": "correct", "truth": "我在朋友家"}]}),
                            )

    text = rows(root, "SELECT text FROM day_reports WHERE domain='location' AND day=?", (DAY,))[0]["text"]
    lines = [line for line in text.splitlines() if line and not line.startswith("未确认")]
    times = [line[:5] for line in lines]
    assert times == sorted(times), text                     # 按时间排
    # 桩真被用上了：确认的条目带模型给的活动
    assert any("可能" in line for line in lines), text
    assert "在在" not in text, text                          # 活动自带"在"时不再补
    corrected = [line for line in lines if "朋友家" in line]
    assert corrected and corrected[0].startswith("19:00"), text   # 纠正后保留时间窗


def test_report_lines_sort_by_window_not_creation_order():
    """直接守排序键：创建顺序与时间顺序不一致时，必须按时间窗排（复审 O34）。

    端到端那条用例里推断本来就是按时间创建的，去掉排序也绿——守不住，所以这里直接测键。
    """
    rows = [
        {"claim": "19:00-20:59 在家", "created_at": 1.0, "item_no": 1, "state": "auto",
         "evidence_json": "{}", "truth": ""},
        {"claim": "07:00-07:59 在公司", "created_at": 2.0, "item_no": 2, "state": "auto",
         "evidence_json": "{}", "truth": ""},
        {"claim": "某指标异常（无时间窗）", "created_at": 3.0, "item_no": 3, "state": "auto",
         "evidence_json": "{}", "truth": ""},
    ]
    ordered = [life_memory._report_line(row) for row in sorted(rows, key=life_memory._report_sort_key)]
    assert ordered[0].startswith("07:00"), ordered
    assert ordered[1].startswith("19:00"), ordered
    assert "无时间窗" in ordered[2], ordered


def test_amap_client_falls_back_to_jarvis_base_key(tmp_path, monkeypatch):
    """生产首跑教训：daemon 的 HOME 不一定等于推理用的 HOME。

    from_environment() 只认 AMAP_API_KEY / ~/.jarvis/amap.key；key 实际放在
    <JARVIS_BASE>/data/.jarvis/amap.key 时整条定位链会静默退化成"在未知"。
    """
    import amap
    base = tmp_path / "base"
    (base / "data/.jarvis").mkdir(parents=True)
    (base / "data/.jarvis/amap.key").write_text("x" * 32, encoding="utf-8")
    monkeypatch.setenv("JARVIS_BASE", str(base))
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    monkeypatch.delenv("AMAP_API_KEY", raising=False)
    seen = {}

    class FakeClient:
        def __init__(self, key):
            seen["key"] = key

    monkeypatch.setattr(amap.AmapClient, "from_environment", classmethod(lambda cls: None))
    monkeypatch.setattr(amap, "AmapClient", FakeClient)
    assert isinstance(life_memory._amap_client(), FakeClient)
    assert seen["key"] == "x" * 32
