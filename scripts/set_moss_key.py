"""GUI key entry for the MOSS-Live provider.

Opens a native macOS dialog with a hidden answer field, then writes the key to
~/.jarvis/moss.key with mode 0600. The key is never printed, never logged and
never passed on a command line.

    python3 scripts/set_moss_key.py            # popup, then save
    python3 scripts/set_moss_key.py --test     # save, then verify the key against MOSS
    python3 scripts/set_moss_key.py --status   # show whether a key exists (masked)
    python3 scripts/set_moss_key.py --delete   # remove the stored key
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

DEFAULT_PATH = Path.home() / ".jarvis" / "moss.key"
MIN_LENGTH = 8
MAX_LENGTH = 4096

APPLESCRIPT = """
on run argv
    set promptText to item 1 of argv
    try
        set answer to display dialog promptText default answer "" with hidden answer buttons {"取消", "保存"} default button "保存" with title "JARVIS · MOSS 语音"
        return "ok" & tab & (text returned of answer)
    on error number -128
        return "cancel"
    end try
end run
"""


def _die(message: str, code: int = 1) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(code)


def prompt_key() -> str | None:
    if sys.platform != "darwin":
        _die("这个弹窗只在 macOS 上可用；其他系统请手工写入 key 文件（0600）。")
    result = None
    try:
        result = subprocess.run(
            [
                "osascript",
                "-e",
                APPLESCRIPT,
                "--",
                "粘贴 MOSS API Key（只存本机，权限 0600，不进日志）：",
            ],
            capture_output=True,
            text=True,
            timeout=180,
        )
    except subprocess.TimeoutExpired:
        _die("输入超时，已取消。")
    if result is None:
        _die("未取得弹窗结果，已取消。")
    if result.returncode != 0:
        _die("弹窗调用失败（osascript 返回非零）。")
    out = result.stdout.strip()
    if out == "cancel" or not out:
        return None
    if not out.startswith("ok\t"):
        _die("弹窗返回格式异常，已取消。")
    return out[len("ok\t") :]


def validate(key: str) -> str:
    key = key.strip()
    if not key:
        _die("key 为空，未保存。")
    if any(ch.isspace() for ch in key):
        _die("key 里含空白字符，可能粘多了，未保存。")
    if not (MIN_LENGTH <= len(key) <= MAX_LENGTH):
        _die(f"key 长度异常（{len(key)}），未保存。")
    return key


def save(path: Path, key: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(prefix=".moss-key-", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(key + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    os.chmod(path, 0o600)


def status(path: Path) -> int:
    if not path.exists():
        print(f"未配置：{path} 不存在")
        return 1
    info = path.stat()
    if info.st_mode & 0o077:
        print(f"存在但权限不安全：{oct(info.st_mode & 0o777)}（应为 0o600）")
        return 2
    key = path.read_text(encoding="utf-8").strip()
    print(f"已配置：{path}（长度 {len(key)}，权限 0o600，内容未显示）")
    return 0


async def verify(path: Path) -> int:
    websockets = None
    try:
        import websockets  # type: ignore[no-redef]
    except ImportError:
        _die("缺少 websockets 依赖，无法在线校验；key 已保存。")
    if websockets is None:
        _die("缺少 websockets 依赖，无法在线校验；key 已保存。")
    key = path.read_text(encoding="utf-8").strip()
    url = "wss://api.mosi.cn/v1/realtime?model=moss-live-1.0"
    headers = {"Authorization": f"Bearer {key}"}
    try:
        async with websockets.connect(url, additional_headers=headers, open_timeout=8) as socket:
            await socket.send(
                json.dumps({"action": "attach_session", "delegation": {"type": "client"}})
            )
            while True:
                raw = await asyncio.wait_for(socket.recv(), timeout=8)
                message = json.loads(raw)
                if message.get("action") == "session_attached":
                    print("key 可用：会话已建立（未创建任何对话）。")
                    return 0
                if message.get("action") == "error":
                    print(f"key 可能不可用：{message.get('data', {}).get('error') or message}")
                    return 3
    except Exception as exc:  # noqa: BLE001 - one-line diagnostic, no key material
        print(f"校验失败（{type(exc).__name__}）：key 已保存，稍后可重试。")
        return 4


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MOSS-Live key entry (macOS dialog, 0600)")
    parser.add_argument("--path", default=str(DEFAULT_PATH), help="key file path")
    parser.add_argument(
        "--test", action="store_true", help="verify the key against MOSS after saving"
    )
    parser.add_argument("--status", action="store_true", help="show whether a key exists (masked)")
    parser.add_argument("--delete", action="store_true", help="delete the stored key")
    args = parser.parse_args(argv)
    path = Path(args.path).expanduser()

    if args.status:
        return status(path)
    if args.delete:
        if path.exists():
            path.unlink()
            print(f"已删除 {path}")
        else:
            print("本来就没有")
        return 0

    key = prompt_key()
    if key is None:
        print("已取消，未保存。")
        return 0
    save(path, validate(key))
    print(f"已保存到 {path}（权限 0o600，内容未显示）。")
    if args.test:
        return asyncio.run(verify(path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
