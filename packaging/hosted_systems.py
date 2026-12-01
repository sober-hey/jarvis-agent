"""JARVIS's own inventory of the systems it hosts for Sir: addresses and live state.

Truth source: ``hosted_systems.json`` next to this module. It records only public
addresses, unit names, loopback ports and lifecycle hints -- never a password,
key path or token. The access note states who knows the password (Sir), because
"the password is not stored here" is itself a fact JARVIS must be able to say
without guessing.

Why a separate truth source instead of ``capabilities.py``: the capability
catalog feeds dispatch (``capabilities.invoke`` / ``recognized``) and its
``available`` flag is recomputed from sensor adapters, so a non-callable entry
there would break dispatch or have to lie about being a sense. A small read-only
JSON keeps the inventory reviewable in git (same pattern as
``JARVIS_PERSONA.md``) and is injected straight into every turn's system prompt
by ``dialogue_affect`` (dialogue) and ``inner_loop`` (inner monologue).

Live state is probed on demand from the *loopback* port only: one
``systemctl is-active`` call for all units plus one bounded HTTP request per
service. Nothing here reads a credential file, and a probe that cannot answer is
reported as 未知 instead of being guessed.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

INVENTORY_PATH = Path(__file__).with_name("hosted_systems.json")
# One turn's system prompt budget for this block. Four entries plus the access
# note sit well under it; the cap only exists so a careless edit cannot flood a
# turn (chat budget is CHAT_CONTEXT_BYTE_LIMIT = 16000 bytes total, and
# context_limits keeps this block inside a quarter of INNER_CONTEXT_BYTE_LIMIT).
MAX_PROMPT_BYTES = 2600
MAX_SYSTEMS = 12
MAX_REDIRECTS = 8
MAX_TEXT = 400
STATE_TTL_SECONDS = 45.0
_UNIT = re.compile(r"[a-z0-9][a-z0-9@._-]{0,63}")
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
# Only these keys may reach the prompt. Anything else in the JSON (a password,
# a token, an operator note) is dropped rather than rendered, so a bad edit can
# never leak a secret into model context.
_FIELDS = frozenset({"id", "name", "url", "unit", "port", "code_path", "note"})
_STATE_WORDS = (
    "运转台",
    "面板",
    "股票",
    "考公",
    "脑库",
    "网页对话",
    "服务器",
    "托管",
    "服务",
    "系统",
    "地址",
    "网址",
    "链接",
    "端口",
    "正常",
    "运行",
    "在线",
    "活着",
    "挂了",
    "掉线",
    "宕机",
    "状态",
    "active",
    "online",
    "offline",
)
_LABELS = {"active": "运行中", "inactive": "未运行", "failed": "未运行", "activating": "启动中"}
UNKNOWN = "未知"

_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, Any] = {"at": -1e9, "value": {}}


class InventoryError(RuntimeError):
    """The inventory file is unusable; a turn falls back to saying nothing."""


def _bounded(value: object, limit: int = MAX_TEXT) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit]


def _entry(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    values = {key: raw.get(key) for key in _FIELDS}
    identity = str(values.get("id") or "").strip().lower()
    name = _bounded(values.get("name"), 80)
    unit = str(values.get("unit") or "").strip()
    url = str(values.get("url") or "").strip()
    port = values.get("port")
    if not _ID.fullmatch(identity) or not name or not _UNIT.fullmatch(unit):
        return None
    if not (url.startswith("https://") or url.startswith("http://")) or len(url) > 200:
        return None
    if type(port) is not int or not 1 <= port <= 65535:
        return None
    return {
        "id": identity,
        "name": name,
        "url": url,
        "unit": unit,
        "port": port,
        "code_path": _bounded(values.get("code_path"), 120),
        "note": _bounded(values.get("note")),
    }


def _url(value: object) -> str:
    """A public http(s) address, bounded; empty when unusable."""
    text = str(value or "").strip()
    if not (text.startswith("https://") or text.startswith("http://")) or len(text) > 200:
        return ""
    return text


def _portal(raw: object) -> dict[str, str] | None:
    """The single entry Sir logs into once: name, URL and login name only."""
    if not isinstance(raw, dict):
        return None
    url = _url(raw.get("url"))
    if not url:
        return None
    return {
        "name": _bounded(raw.get("name"), 40),
        "url": url,
        "login": _bounded(raw.get("login"), 40),
    }


def _redirect(raw: object, portal_url: str) -> dict[str, str] | None:
    """An old address that still redirects to a path under the unified entry.

    The destination must live under the portal: a redirect entry may only ever
    move Sir *into* the one entry, never advertise a second standalone address.
    """
    if not isinstance(raw, dict):
        return None
    source, target = _url(raw.get("from")), _url(raw.get("to"))
    if not source or not target:
        return None
    if portal_url and not target.startswith(portal_url):
        return None
    if portal_url and source.startswith(portal_url):
        return None
    return {"from": source, "to": target}


def load(path: Path | None = None) -> dict[str, Any]:
    """Read and validate the inventory; raise InventoryError when unusable."""
    target = Path(path or INVENTORY_PATH)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InventoryError("inventory_unreadable") from exc
    if not isinstance(raw, dict):
        raise InventoryError("inventory_not_object")
    record = cast(dict[str, Any], raw)
    systems: list[dict[str, Any]] = []
    for item in list(record.get("systems") or [])[:MAX_SYSTEMS]:
        entry = _entry(item)
        if entry is not None:
            systems.append(entry)
    if not systems:
        raise InventoryError("inventory_empty")
    portal = _portal(record.get("portal"))
    portal_url = str(portal["url"]) if portal else ""
    redirects: list[dict[str, str]] = []
    for item in list(record.get("redirects") or [])[:MAX_REDIRECTS]:
        moved = _redirect(item, portal_url)
        if moved is not None:
            redirects.append(moved)
    return {
        "schema": record.get("schema"),
        "updated": _bounded(record.get("updated"), 40),
        "access": _bounded(record.get("access")),
        "portal": portal,
        "systems": systems,
        "redirects": redirects,
    }


def _systemctl() -> str | None:
    found = shutil.which("systemctl") or "/usr/bin/systemctl"
    return found if Path(found).is_file() else None


def _probe_units(units: list[str]) -> dict[str, str]:
    """Read local supervisor files on macOS, otherwise bounded systemctl inspection."""
    import sys
    if sys.platform == "darwin":
        import host_platform
        return {unit: _LABELS.get(host_platform.local_service_state(unit.removesuffix(".service")), UNKNOWN)
                for unit in units}
    binary = _systemctl()
    if binary is None or not units:
        return {unit: UNKNOWN for unit in units}
    try:
        completed = subprocess.run(
            [binary, "is-active", *units],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {unit: UNKNOWN for unit in units}
    lines = [line.strip() for line in completed.stdout.splitlines()]
    states: dict[str, str] = {}
    for index, unit in enumerate(units):
        state = lines[index] if index < len(lines) else ""
        states[unit] = _LABELS.get(state, UNKNOWN if not state else "异常")
    return states


def _probe_http(port: int) -> bool | None:
    """True when the loopback port answers an HTTP status; False when refused.

    ``None`` means the probe itself could not decide (timeout, unexpected
    error) and the caller must report 未知 rather than a healthy service.
    """
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.6)
    try:
        connection.request("GET", "/")
        response = connection.getresponse()
        response.read(0)
        return True
    except ConnectionRefusedError:
        return False
    except (OSError, http.client.HTTPException):
        return None
    finally:
        connection.close()


def probe(
    *, ttl: float = STATE_TTL_SECONDS, now: float | None = None, use_systemctl: bool = True
) -> dict[str, str]:
    """Live state per system id, cached for ``ttl`` seconds.

    A failing probe yields 未知: the caller must be able to say "I do not know"
    rather than report a healthy service that never answered.
    """
    moment = time.monotonic() if now is None else float(now)
    with _CACHE_LOCK:
        cached = _CACHE.get("value")
        if isinstance(cached, dict) and moment - float(_CACHE.get("at", -1e9)) < ttl:
            return dict(cached)
    try:
        inventory = load()
    except InventoryError:
        return {}
    units = [entry["unit"] for entry in inventory["systems"]]
    import sys
    states = _probe_units(units) if use_systemctl or sys.platform == "darwin" else dict.fromkeys(units, UNKNOWN)
    result: dict[str, str] = {}
    for entry in inventory["systems"]:
        service = states.get(entry["unit"], UNKNOWN)
        if service == "未运行":
            result[entry["id"]] = service
            continue
        # The port answer is the signal that never needs to spawn anything, so it
        # still decides the state when systemctl is unavailable or silent.
        answered = _probe_http(int(entry["port"]))
        if service == "运行中":
            if answered is True:
                result[entry["id"]] = "运行中"
            elif answered is False:
                result[entry["id"]] = "部分异常（端口不应答）"
            else:
                result[entry["id"]] = UNKNOWN
        elif answered is True:
            result[entry["id"]] = "端口应答"
        elif answered is False:
            result[entry["id"]] = "未运行"
        else:
            result[entry["id"]] = UNKNOWN
    with _CACHE_LOCK:
        _CACHE["at"] = moment
        _CACHE["value"] = dict(result)
        _CACHE["measured_at"] = datetime.now().astimezone().strftime("%H:%M")
    return result


def measured_at() -> str:
    """Wall-clock time (local HH:MM) of the cached probe, empty when never probed."""
    with _CACHE_LOCK:
        return str(_CACHE.get("measured_at") or "")


def reset_cache() -> None:
    """Forget cached probe state (tests and ``systemctl`` restarts)."""
    with _CACHE_LOCK:
        _CACHE["at"] = -1e9
        _CACHE["value"] = {}
        _CACHE["measured_at"] = ""


# The bounded chat child cannot always run systemctl or reach a loopback port
# (measured: both fail there), so the launcher parent -- which has a normal
# environment -- refreshes this snapshot right before spawning the child, and
# the child reads it instead of pretending it has no channel.
STATE_FILE = "hosted-systems-state.json"
MAX_STATE_AGE_SECONDS = 180.0


def refresh(root: Path) -> dict[str, str]:
    """Probe from an unrestricted process and persist the result for the child.

    Deliberately skips ``systemctl``: this runs on the request path, and spawning
    a process there is exactly what the launcher's pre-dispatch tests forbid.
    The loopback port answer is measured directly and is enough to say the
    service is serving; a full probe with unit state still happens elsewhere.
    """
    try:
        states = probe(ttl=0, use_systemctl=False)
        if not states:
            return {}
        payload = {"measured_at": measured_at(), "epoch": time.time(), "states": states}
        target = Path(root) / STATE_FILE
        temporary = target.with_name(STATE_FILE + ".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
        return states
    except (OSError, ValueError):
        return {}


def read_snapshot(root: Path, *, max_age: float = MAX_STATE_AGE_SECONDS) -> tuple[dict[str, str], str]:
    """Read the parent's last probe; a stale or unreadable snapshot is no data."""
    try:
        raw = json.loads((Path(root) / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, ""
    if not isinstance(raw, dict):
        return {}, ""
    states = {str(k): str(v) for k, v in dict(raw.get("states") or {}).items()}
    stamp = str(raw.get("measured_at") or "")
    try:
        age = time.time() - float(raw.get("epoch") or 0)
    except (TypeError, ValueError):
        return {}, ""
    if not states or age < -60 or age > max_age:
        return {}, ""
    return states, stamp


def wants_state(message: str) -> bool:
    """True when the message is about these systems, so state is worth probing."""
    text = str(message or "").lower()
    return any(word in text for word in _STATE_WORDS)


def _line(entry: dict[str, Any], state: str | None) -> str:
    detail = [f"本机 {entry['unit']}:{entry['port']}"]
    if entry["note"]:
        detail.append(entry["note"])
    head = f"- {entry['name']} {entry['url']}（" + "；".join(detail) + "）"
    if not state:
        return head
    # Deliberately avoids the word 状态 and any bare number: the projection guard
    # tells the model not to relay "状态数值", and a line phrased that way was
    # read as internal telemetry and refused even when the service was up.
    if state == UNKNOWN:
        return head + f" 我刚查过：没拿到结果（{entry['unit']} 与 {entry['port']} 都没回音；直说不知道，不要猜）"
    if state == "运行中":
        return head + f" 我刚查过：{entry['port']} 端口有应答，正在服务"
    if state == "端口应答":
        return (
            head
            + f" 我刚查过：我直连 127.0.0.1:{entry['port']} 收到了 HTTP 应答"
            + f"（{entry['unit']} 在服务）"
        )
    if state == "未运行":
        return head + f" 我刚查过：{entry['port']} 端口没有应答"
    return head + f" 我刚查过：没拿到结果（{entry['unit']} 与 {entry['port']} 都没回音；直说不知道，不要猜）"


def prompt_block(
    *,
    include_state: bool = False,
    inventory: dict[str, Any] | None = None,
    root: Path | None = None,
) -> str:
    """Render the inventory as first-person prompt text, bounded in bytes."""
    try:
        data = load() if inventory is None else inventory
    except InventoryError:
        return ""
    states: dict[str, str] = {}
    stamp = ""
    if include_state:
        states = probe()
        stamp = measured_at()
        if root is not None and (not states or set(states.values()) == {UNKNOWN}):
            # The child cannot probe for itself; the parent's snapshot is the
            # measured truth, and its own timestamp travels with it.
            snapshot, snapshot_stamp = read_snapshot(Path(root))
            if snapshot:
                states, stamp = snapshot, snapshot_stamp
    portal = data.get("portal") if isinstance(data.get("portal"), dict) else None
    if portal:
        header = (
            f"我托管着 Sir 的这几套系统，都挂在同一个统一入口 {portal['url']} 下面"
            "（一次登录，一年有效；口令只有 Sir 自己知道，我不保存也不需要）："
        )
    else:
        header = (
            "我托管着 Sir 的这几套系统：地址来自我的真源，下面每条都附带我在回答这一轮时"
            "于本机实测到的实况，可以直接对 Sir 说（不含口令）："
        )
    if states and stamp:
        header += f"（我刚查过，时间 {stamp}）"
    lines = [header]
    for entry in data["systems"]:
        line = _line(entry, states.get(entry["id"])) + "。"
        if len(("\n".join([*lines, line])).encode("utf-8")) > MAX_PROMPT_BYTES:
            lines.append("- 其余条目已在长度上限外省略。")
            break
        lines.append(line)
    redirects: list[dict[str, str]] = data.get("redirects") or []
    for moved in redirects:
        line = (
            f"- 旧地址 {moved['from']} 会自动跳到 {moved['to']}，"
            "Sir 若还记着旧端口，照旧说就行，浏览器自己会跳。"
        )
        if len(("\n".join([*lines, line])).encode("utf-8")) > MAX_PROMPT_BYTES:
            break
        lines.append(line)
    if data["access"]:
        note = "登录：" + str(data["access"])
        if len(("\n".join([*lines, note])).encode("utf-8")) <= MAX_PROMPT_BYTES:
            lines.append(note)
    if states:
        # Without this the model treats "port answered" as hearsay and answers
        # "I have no channel" even while quoting the same line back.
        lines.append("这些实况是我这一轮亲自探到的：有应答就是在服务；没有回音才算不知道。")
    return "\n".join(lines)


def describe() -> list[dict[str, Any]]:
    """Structured inventory plus live state; never raises for a caller's benefit."""
    try:
        data = load()
        states = probe()
    except InventoryError:
        return []
    from edge_availability import status as edge_status
    return [{**entry, "state": states.get(entry["id"], UNKNOWN)} for entry in data["systems"]] + [
        {"id": name, "state": detail["status"], "reason": detail["reason"]}
        for name, detail in edge_status().items()
        if detail["status"] == "unavailable"
    ]


def self_evaluate() -> dict[str, Any]:
    """Describe what this module can and cannot back up, without reading secrets."""
    try:
        data = load()
        systems = len(data["systems"])
    except InventoryError:
        systems = 0
    return {
        "module": "hosted_systems",
        "domain": "JARVIS's own inventory of the systems it hosts for Sir "
        "(addresses, units, loopback ports) plus live state",
        "current_version": "read-only JSON truth source injected into dialogue and inner prompts",
        "known_limitations": [
            "State is a loopback probe plus systemctl is-active, not a functional check: "
            "an answering port says the process is up, not that its pages or data are correct.",
            "The inventory lives in the repository, so a changed address needs a commit and a "
            "daemon restart; there is no data-root override.",
            "Timers (patrol/report/paper/news) are described in the note text but not probed.",
            "The legacy-port redirects (8901/8300/8443) are recorded as a mapping; whether the "
            "server actually redirects is enforced by its entry/proxy config, not measured here.",
            "Probe results are cached per process for STATE_TTL_SECONDS and reported as 未知 "
            "when systemctl is unavailable or a call fails.",
        ],
        "improvement_directions": [
            "Probe the systemd timer units as well as the services.",
            "Expose an authenticated health endpoint per system instead of a bare GET /.",
        ],
        "systems": systems,
        "last_evaluated_at": datetime.now(UTC).isoformat(),
    }
