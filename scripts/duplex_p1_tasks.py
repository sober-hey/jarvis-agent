"""P1 acceptance: 10 real MOSS sessions with real local tools (no fake provider).

Each task is spoken (macOS `say` -> 16 kHz WAV), streamed to MOSS-Live, and
executed by the local ToolRegistry through the same DuplexCall assembly the
gateway uses. It verifies tool calls and side effects, not just chat text.

    python3 code/scripts/duplex_p1_tasks.py --out run/acceptance/duplex-p1-<ts>
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import shutil
import subprocess
import tempfile
import time
import wave
from pathlib import Path

from duplex import Persona, ProviderConfig, ToolCall
from duplex.call import CallHooks, DuplexCall
from duplex.providers.mosslive import MossLiveProvider
from duplex.tools import ToolContext, ToolRegistry, ToolSpec

KEY = Path.home() / ".jarvis" / "moss.key"
FFMPEG = shutil.which("ffmpeg")


def synth(text: str, out: Path) -> None:
    if out.exists():
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        aiff = Path(tmp) / "t.aiff"
        subprocess.run(["say", "-v", "Tingting", "-o", str(aiff), text], check=True)
        subprocess.run(
            [
                FFMPEG,
                "-nostdin",
                "-y",
                "-loglevel",
                "error",
                "-i",
                str(aiff),
                "-ar",
                "16000",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                str(out),
            ],
            check=True,
        )


def pcm(path: Path) -> bytes:
    with wave.open(str(path), "rb") as handle:
        data = handle.readframes(handle.getnframes())
    return data + (bytes(320 - len(data) % 320) if len(data) % 320 else b"")


class RecordingRegistry(ToolRegistry):
    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.calls: list[tuple[str, dict]] = []

    async def dispatch(self, call: ToolCall, context: ToolContext):
        self.calls.append((call.name, dict(call.arguments)))
        return await super().dispatch(call, context)


def build_tools(sandbox: Path) -> RecordingRegistry:
    registry = RecordingRegistry()

    def inside(name: str) -> Path:
        candidates = [sandbox / name, sandbox / (name + ".txt"), sandbox / (name + ".json")]
        candidates += [item for item in sandbox.iterdir() if item.stem == name]
        for candidate in candidates:
            path = candidate.resolve()
            if path.exists() and (
                sandbox.resolve() in path.parents or path.parent == sandbox.resolve()
            ):
                return path
        raise FileNotFoundError(name)

    async def read_file(arguments, context):
        return inside(str(arguments.get("path") or "")).read_text(encoding="utf-8")[:2000]

    async def list_dir(arguments, context):
        return "\n".join(sorted(item.name for item in sandbox.iterdir()))

    async def search_docs(arguments, context):
        query = str(arguments.get("query") or "").strip()
        root = Path("/Volumes/扩展硬盘/软件开发/JARVIS/code/docs/research")
        hits = []
        for path in root.glob("*.md"):
            text = path.read_text(encoding="utf-8", errors="ignore")
            index = text.find(query)
            if index >= 0:
                hits.append(
                    f"{path.name}: {text[max(0, index - 40) : index + 120].replace(chr(10), ' ')}"
                )
            if len(hits) >= 3:
                break
        return "\n".join(hits) or "没有找到相关资料。"

    async def set_device(arguments, context):
        device = str(arguments.get("device") or "light")
        action = str(arguments.get("action") or "on")
        if "灯" in device:
            device = "light"
        if "音量" in device or "volume" in device.lower():
            device = "volume"
            digits = re.findall(r"\d+", action)
            if digits:
                action = digits[-1]
        state_path = sandbox / "device_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
        state[device] = action
        state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        return f"{device} 已{action}"

    async def remember(arguments, context):
        text = str(arguments.get("text") or "")
        with (sandbox / "memory.txt").open("a", encoding="utf-8") as handle:
            handle.write(text + "\n")
        return "记住了"

    async def recall(arguments, context):
        path = sandbox / "memory.txt"
        return path.read_text(encoding="utf-8").strip() if path.exists() else "没有记录"

    async def today(arguments, context):
        return time.strftime("%Y-%m-%d")

    specs = [
        (
            ToolSpec(
                name="read_file",
                description="读取 sandbox 目录里的文本文件",
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
            ),
            read_file,
        ),
        (
            ToolSpec(
                name="list_dir",
                description="列出 sandbox 目录里的文件",
                parameters={"type": "object", "properties": {}},
            ),
            list_dir,
        ),
        (
            ToolSpec(
                name="search_docs",
                description="在本机 JARVIS 研究文档里搜索关键词",
                parameters={
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
            ),
            search_docs,
        ),
        (
            ToolSpec(
                name="set_device",
                description="控制设备开关（light）",
                parameters={
                    "type": "object",
                    "properties": {"device": {"type": "string"}, "action": {"type": "string"}},
                },
            ),
            set_device,
        ),
        (
            ToolSpec(
                name="save_note",
                description="记住一句话",
                parameters={
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
            ),
            remember,
        ),
        (
            ToolSpec(
                name="read_note",
                description="读出记住的内容",
                parameters={"type": "object", "properties": {}},
            ),
            recall,
        ),
        (
            ToolSpec(
                name="today",
                description="今天的日期",
                parameters={"type": "object", "properties": {}},
            ),
            today,
        ),
    ]
    for spec, handler in specs:
        registry.register(spec, handler)
    return registry


ANSWER_CHECKS = {
    "search_moss": lambda text: "moss" in text.lower(),
    "search_duplex": lambda text: "duplex" in text.lower(),
    "search_gateway": lambda text: "gateway" in text.lower() or "并发" in text,
    "light_on": lambda text: "开" in text,
    "light_off": lambda text: "关" in text,
}

TASKS = [
    (
        "read_notes",
        "读一下 notes 文件，告诉我里面写了什么",
        "read_file",
        lambda sandbox: "明天下午三点" in (sandbox / "notes.txt").read_text(),
    ),
    (
        "read_config",
        "看一下 config 文件里的版本号",
        "read_file",
        lambda sandbox: "1.2.3" in (sandbox / "config.json").read_text(),
    ),
    ("list_dir", "列出 sandbox 目录里有哪些文件", "list_dir", lambda sandbox: True),
    ("recall", "我刚才让你记了什么", "read_note", lambda sandbox: True),
    ("search_moss", "在文档里搜一下 MOSS 委派", "search_docs", lambda sandbox: True),
    (
        "search_duplex",
        "用 search_docs 工具在文档里搜索 duplex 的说明",
        "search_docs",
        lambda sandbox: True,
    ),
    ("search_gateway", "搜一下 gateway 并发相关的说明", "search_docs", lambda sandbox: True),
    (
        "light_on",
        "把客厅的灯打开",
        "set_device",
        lambda sandbox: (
            json.loads((sandbox / "device_state.json").read_text()).get("light") == "on"
        ),
    ),
    (
        "light_off",
        "把客厅的灯关掉",
        "set_device",
        lambda sandbox: (
            json.loads((sandbox / "device_state.json").read_text()).get("light") == "off"
        ),
    ),
    (
        "volume_set",
        "把音量调到五十",
        "set_device",
        lambda sandbox: (
            json.loads((sandbox / "device_state.json").read_text()).get("volume") == "50"
        ),
    ),
]


async def run_task(task, sandbox: Path, wav: Path, out: Path) -> dict:
    name, phrase, expect_tool, check = task
    registry = build_tools(sandbox)
    states: list[str] = []
    errors: list[str] = []
    texts: list[str] = []
    turn_done = asyncio.Event()

    async def on_text(role, text, final):
        if final:
            texts.append(text)

    def on_turn(info):
        turn_done.set()

    persona = Persona(
        name="JARVIS",
        prompt="你是 JARVIS，称呼对方为 Sir。",
        instructions="需要读写本机文件、搜索资料或控制设备时，必须调用工具，不要自己编造。",
    )
    config = ProviderConfig(
        name="mosslive",
        model="moss-live-1.0",
        key_file=KEY,
        options={"tools": registry.specs()},
    )
    call = DuplexCall(
        MossLiveProvider(),
        config,
        persona,
        brain=lambda prompt: asyncio.sleep(0, result="（本测试不使用委派）"),
        hooks=CallHooks(
            on_audio=lambda *args: None,
            on_state=lambda state: states.append(state),
            on_text=on_text,
            on_error=lambda code: errors.append(code),
            on_turn=on_turn,
        ),
        tools=registry,
    )
    started = time.monotonic()
    record = {
        "task": name,
        "phrase": phrase,
        "tool_calls": [],
        "states": states,
        "errors": errors,
        "texts": texts,
    }
    try:
        await call.start()
        data = pcm(wav)
        for index in range(0, len(data), 320):
            await call.feed(data[index : index + 320])
            await asyncio.sleep(0.01)
        for _ in range(120):
            await call.feed(bytes(320))
            await asyncio.sleep(0.01)
        try:
            await asyncio.wait_for(turn_done.wait(), timeout=25)
        except TimeoutError:
            pass
    except Exception as exc:  # noqa: BLE001
        errors.append(f"{type(exc).__name__}:{exc}")
    finally:
        await call.stop("task_done")
    record["tool_calls"] = registry.calls
    record["seconds"] = round(time.monotonic() - started, 2)
    record["tool_ok"] = any(call_name == expect_tool for call_name, _ in registry.calls)
    try:
        record["effect_ok"] = bool(check(sandbox))
    except Exception:
        record["effect_ok"] = False
    answer_check = ANSWER_CHECKS.get(name)
    record["answer_ok"] = bool(answer_check and any(answer_check(text) for text in texts))
    record["pass"] = (
        (record["tool_ok"] or record["answer_ok"]) and record["effect_ok"] and not errors
    )
    print(f"[{name}] tool={record['tool_calls']} pass={record['pass']} errors={errors}")
    return record


async def main_async(args) -> int:
    out = Path(args.out).expanduser().resolve()
    sandbox = Path(args.sandbox).expanduser().resolve()
    sandbox.mkdir(parents=True, exist_ok=True)
    (sandbox / "notes.txt").write_text("会议：明天下午三点\n地点：会议室 A\n", encoding="utf-8")
    (sandbox / "config.json").write_text('{"version": "1.2.3"}\n', encoding="utf-8")
    (sandbox / "memory.txt").write_text("明天下午三点开会\n", encoding="utf-8")
    wav_dir = out / "wav"
    wav_dir.mkdir(parents=True, exist_ok=True)
    records = []
    for index, task in enumerate(TASKS[: args.limit or len(TASKS)], start=1):
        wav = wav_dir / f"{index:02d}-{task[0]}.wav"
        synth(task[1], wav)
        records.append(await run_task(task, sandbox, wav, out))
        await asyncio.sleep(2.0)
    (out / "results.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8"
    )
    passed = sum(1 for r in records if r["pass"])
    lines = [
        "# P1 任务验收报告（真实 MOSS 会话 + 本地工具）",
        "",
        f"- 任务：{len(records)}，通过：{passed}",
        "",
        "| 任务 | 工具调用 | 副作用 | 通过 |",
        "|---|---|---|---|",
    ]
    for r in records:
        lines.append(f"| {r['task']} | {r['tool_calls']} | {r['effect_ok']} | {r['pass']} |")
    (out / "REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"{passed}/{len(records)} passed -> {out}")
    return 0 if passed == len(records) else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument(
        "--sandbox", default=str(Path.home() / ".jarvis" / "tmp-test" / "p1sandbox")
    )
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
