"""Device-scoped recording jobs for the configured Lark user."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time


class MinutesError(Exception):
    def __init__(self, status: int, code: str):
        self.status = status
        self.code = code
        super().__init__(code)


def _write(path: Path, content: bytes) -> None:
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


class WatchMinutes:
    def __init__(self, root: Path):
        self.root = root
        self._lock = threading.Lock()
        self._active: Path | None = None

    def get(self, device: str, recording: str, audio: bytes | None = None) -> dict:
        if not (self.root / "enabled").is_file() or not (self.root / "lark-cli").is_file():
            raise MinutesError(503, "lark_not_configured")
        directory = self.root / "jobs" / hashlib.sha256(f"{device}:{recording}".encode()).hexdigest()
        with self._lock:
            try:
                state = json.loads((directory / "job.json").read_text("utf-8"))
            except FileNotFoundError:
                if audio is None:
                    raise MinutesError(404, "not_found") from None
                if self._active is not None:
                    raise MinutesError(429, "lark_busy") from None
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                _write(directory / "recording.m4a", audio)
                state = {"state": "queued", "sha256": hashlib.sha256(audio).hexdigest()}
                self._save(directory, state)
            if audio is not None and hashlib.sha256(audio).hexdigest() != state["sha256"]:
                raise MinutesError(409, "recording_conflict")
            phase = state["state"]
            retryable = phase in {"queued", "uploaded"} or (
                phase == "transcribing" and time.time() - state.get("checked_at", 0) >= 10
            )
            if retryable and self._active is None:
                self._active = directory
                threading.Thread(target=self._process, args=(directory, state.copy(), recording), daemon=True).start()
            if self._active != directory and phase in {"uploading", "creating"}:
                phase = "unknown"
            return {"state": phase, "transcript": state.get("transcript"), "error_code": state.get("error_code")}

    @staticmethod
    def _save(directory: Path, state: dict) -> None:
        _write(directory / "job.json", json.dumps(state, ensure_ascii=False).encode("utf-8"))

    def _call(self, directory: Path, *arguments: str, timeout: int) -> dict:
        environment = {key: os.environ[key] for key in ("HOME", "USER", "PATH", "LANG", "TMPDIR") if key in os.environ}
        environment["LARKSUITE_CLI_CONFIG_DIR"] = str(self.root / "config-lark")
        completed = subprocess.run(
            [str(self.root / "lark-cli"), *arguments, "--as", "user", "--format", "json"],
            cwd=directory, env=environment, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout,
        )
        output = json.loads(completed.stdout)
        if completed.returncode != 0 or output.get("ok") is False:
            issue = output.get("error")
            subtype = issue.get("subtype") if isinstance(issue, dict) else None
            if subtype in {"quota_exceeded", "missing_scopes", "need_user_authorization"}:
                raise MinutesError(403, subtype)
            raise MinutesError(502, "lark_unconfirmed")
        data = output.get("data")
        if not isinstance(data, dict):
            raise MinutesError(502, "lark_unconfirmed")
        return data

    def _process(self, directory: Path, state: dict, recording: str) -> None:
        try:
            if state["state"] == "queued":
                state["state"] = "uploading"
                self._save(directory, state)
                upload = self._call(
                    directory, "drive", "+upload", "--file", "./recording.m4a",
                    "--name", f"JARVIS-{recording}.m4a", timeout=120,
                )
                file_token = upload.get("file_token")
                if not isinstance(file_token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", file_token):
                    raise MinutesError(502, "lark_unconfirmed")
                state.update(state="uploaded", file_token=file_token)
                self._save(directory, state)
                (directory / "recording.m4a").unlink(missing_ok=True)

            if state["state"] == "uploaded":
                state["state"] = "creating"
                self._save(directory, state)
                minute = self._call(directory, "minutes", "+upload", "--file-token", state["file_token"], timeout=60)
                minute_token = minute.get("minute_token")
                if not isinstance(minute_token, str) or not re.fullmatch(r"[a-z0-9]{1,128}", minute_token):
                    raise MinutesError(502, "lark_unconfirmed")
                state.update(state="transcribing", minute_token=minute_token)
                self._save(directory, state)

            state["checked_at"] = time.time()
            self._save(directory, state)
            detail = self._call(
                directory, "minutes", "+detail", "--minute-tokens", state["minute_token"],
                "--transcript", "--wait-ready", "--wait-timeout-seconds", "60", "--output-dir", "./result",
                timeout=85,
            )
            entry = next((item for item in detail.get("minutes", []) if item.get("minute_token") == state["minute_token"]), {})
            file = entry.get("artifacts", {}).get("transcript_file")
            if not isinstance(file, str):
                return
            resolved = (directory / file).resolve()
            if not resolved.is_relative_to((directory / "result").resolve()) or not resolved.is_file():
                return
            with resolved.open(encoding="utf-8") as stream:
                transcript = stream.read(30001)
            if not transcript.strip():
                return
            if len(transcript) > 30000:
                transcript = transcript[:30000] + "\n… 请在 Lark 查看完整逐字稿。"
            state.update(state="ready", transcript=transcript)
            state.pop("error_code", None)
            self._save(directory, state)
            resolved.unlink(missing_ok=True)
        except (MinutesError, OSError, subprocess.TimeoutExpired, ValueError, TypeError) as exc:
            code = exc.code if isinstance(exc, MinutesError) else "lark_unconfirmed"
            if state["state"] in {"uploading", "creating"}:
                state["state"] = "unknown" if code == "lark_unconfirmed" else "failed"
            state["error_code"] = code
            try:
                self._save(directory, state)
            except OSError:
                pass
        finally:
            with self._lock:
                self._active = None

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "watch_minutes",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
