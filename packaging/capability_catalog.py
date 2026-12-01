"""Capability catalog: heavy capabilities that live on devices, not on the server.

The brain runs on a server without a GPU (see
``docs/planning/CAPABILITY_ABSORPTION_PRINCIPLES.md`` 4.5). Heavy capabilities
(visual grounding, upscaling, inpainting, design workbench) are therefore not
installed on the server: each one is described here — what it does, why it is
heavy, which platforms it runs on, its license and control level, the stepwise
instructions a device agent executes, and how to verify the result — and is
installed on a device only when a task needs it.

Authorization is fixed by the catalog entry, not by a caller:

* ``L2.5`` — on the owner-reviewed list, so a device agent may install it
  without asking (still recorded, still reversible).
* ``L3`` — everything else: an out-of-list capability, an unverified source, or
  any ⚠️ license. Those require Sir's approval before anything runs.

``<data root>/capability_catalog.json`` may override descriptive fields and may
only *tighten* authorization. An override that relaxes ``L3`` to ``L2.5``, or
that adds an out-of-list entry as ``L2.5``, is rejected outright — a data file
must never be able to turn an unapproved capability into an auto-installed one.

Nothing in this module installs, downloads, connects or executes anything:
``install_plan`` only returns structured steps.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from collections.abc import Sequence
from copy import deepcopy
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

MAX_FILE_BYTES = 512 * 1024
MAX_ENTRIES = 64
MAX_STEPS = 40
MAX_TEXT = 2000
MAX_URL = 500
MAX_URLS = 12

AUTHORIZATIONS: tuple[str, ...] = ("L2.5", "L3")
# Higher is stricter. An unknown authorization is treated like L3.
_RANK = {"L2.5": 1, "L3": 2}

_ID = re.compile(r"[a-z0-9][a-z0-9.-]{0,63}")
_URL = re.compile(r"https?://[^\s\"'<>]{1,500}")
_CONTROL = {"✅", "⚠️"}

_ENTRY_FIELDS = frozenset(
    {
        "id",
        "name",
        "provides",
        "why_heavy",
        "platforms",
        "license",
        "install",
        "verify",
        "authorization",
        "costs_money",
        "size_hint",
        "source_status",
        "notes",
    }
)
_LICENSE_FIELDS = frozenset({"name", "control", "notes"})
_INSTALL_FIELDS = frozenset(
    {"source_urls", "target_dir", "requirements", "disk", "memory", "steps"}
)
_VERIFY_FIELDS = frozenset({"commands", "expect"})


class CatalogError(RuntimeError):
    """The catalog cannot be used safely; ``code`` is machine-readable."""

    def __init__(self, code: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail or {}


def self_evaluate() -> dict[str, Any]:
    """State what the catalog can and cannot back up, without reading anything."""
    return {
        "module": "capability_catalog",
        "domain": "owner-reviewed catalog of heavy device-side capabilities, install "
        "authorization levels and stepwise install plans",
        "current_version": "built-in four-entry catalog plus a tighten-only override file; "
        "plans are structured data, never executed",
        "known_limitations": [
            "The install and verify steps have NOT been executed or verified in this sandbox; "
            "they are transcribed instructions for a device agent, not a tested installer.",
            "Licenses are recorded, not adjudicated: every ⚠️ entry (research/non-commercial "
            "weights, unverified plugin templates, unverified source) needs Sir's judgement "
            "before use, which is why those entries are L3.",
            "No checksum, version pin or download was performed here; a device agent must "
            "confirm the source it actually downloads.",
            "open-design has no confirmed upstream URL or plugin-template license in this "
            "catalog; its source_status is 'unverified' and it is therefore L3.",
            "Overrides may tighten authorization but the file cannot prove who wrote it: it is "
            "0600 and owner-checked, not signed.",
        ],
        "improvement_directions": [
            "Pin each source to a version/commit with a sha256 and record a dated verification.",
            "Replace transcribed verify commands with scripts the device agent runs and reports.",
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
    }


def _text(value: Any, field: str, limit: int = MAX_TEXT) -> str:
    if type(value) is not str or not value.strip() or len(value) > limit or "\0" in value:
        raise CatalogError("invalid_catalog_entry", {"field": field})
    return value


def _strings(value: Any, field: str, *, limit: int, allow_empty: bool = False) -> list[str]:
    if not isinstance(value, list) or len(cast(list[Any], value)) > limit:
        raise CatalogError("invalid_catalog_entry", {"field": field})
    items = cast(list[Any], value)
    if not items and not allow_empty:
        raise CatalogError("invalid_catalog_entry", {"field": field})
    return [_text(item, field) for item in items]


def _optional_text(value: Any, field: str, limit: int = MAX_TEXT) -> str:
    if value in (None, ""):
        return ""
    return _text(value, field, limit)


def _authorization(value: Any) -> str:
    if value not in AUTHORIZATIONS:
        raise CatalogError("invalid_catalog_entry", {"field": "authorization"})
    return cast(str, value)


def _entry(raw: Any, *, entry_id: str | None = None) -> dict[str, Any]:
    """Validate one catalog entry and return a normalized copy."""
    if not isinstance(raw, dict):
        raise CatalogError("invalid_catalog_entry")
    record = cast(dict[str, Any], raw)
    missing = _ENTRY_FIELDS - set(record)
    if missing or set(record) - _ENTRY_FIELDS:
        raise CatalogError("invalid_catalog_entry", {"missing": sorted(missing)})
    identifier = _text(record["id"], "id", 64)
    if not _ID.fullmatch(identifier) or (entry_id is not None and identifier != entry_id):
        raise CatalogError("invalid_catalog_entry", {"field": "id"})
    platforms = _strings(record["platforms"], "platforms", limit=8)
    if any(item not in ("macos", "linux") for item in platforms):
        raise CatalogError("invalid_catalog_entry", {"field": "platforms"})
    license_raw = record["license"]
    if not isinstance(license_raw, dict) or set(cast(dict[str, Any], license_raw)) != _LICENSE_FIELDS:
        raise CatalogError("invalid_catalog_entry", {"field": "license"})
    license_value = cast(dict[str, Any], license_raw)
    if license_value["control"] not in _CONTROL:
        raise CatalogError("invalid_catalog_entry", {"field": "license.control"})
    install_raw = record["install"]
    if not isinstance(install_raw, dict) or set(cast(dict[str, Any], install_raw)) != _INSTALL_FIELDS:
        raise CatalogError("invalid_catalog_entry", {"field": "install"})
    install = cast(dict[str, Any], install_raw)
    source_urls = _strings(install["source_urls"], "source_urls", limit=MAX_URLS, allow_empty=True)
    for url in source_urls:
        if not _URL.fullmatch(url):
            raise CatalogError("invalid_catalog_entry", {"field": "source_urls"})
    verify_raw = record["verify"]
    if not isinstance(verify_raw, dict) or set(cast(dict[str, Any], verify_raw)) != _VERIFY_FIELDS:
        raise CatalogError("invalid_catalog_entry", {"field": "verify"})
    verify = cast(dict[str, Any], verify_raw)
    source_status = record["source_status"]
    if source_status not in ("verified", "unverified"):
        raise CatalogError("invalid_catalog_entry", {"field": "source_status"})
    authorization = _authorization(record["authorization"])
    if type(record["costs_money"]) is not bool:
        raise CatalogError("invalid_catalog_entry", {"field": "costs_money"})
    if license_value["control"] == "⚠️" and authorization != "L3":
        # A constrained license is never auto-installed.
        raise CatalogError("invalid_catalog_entry", {"field": "authorization"})
    if source_status == "unverified" and authorization != "L3":
        # An unconfirmed source is never auto-installed either.
        raise CatalogError("invalid_catalog_entry", {"field": "authorization"})
    return {
        "id": identifier,
        "name": _text(record["name"], "name", 200),
        "provides": _text(record["provides"], "provides"),
        "why_heavy": _text(record["why_heavy"], "why_heavy"),
        "platforms": platforms,
        "license": {
            "name": _text(license_value["name"], "license.name", 200),
            "control": license_value["control"],
            "notes": _optional_text(license_value["notes"], "license.notes"),
        },
        "install": {
            "source_urls": source_urls,
            "target_dir": _text(install["target_dir"], "install.target_dir", 500),
            "requirements": _strings(install["requirements"], "requirements", limit=20),
            "disk": _text(install["disk"], "install.disk", 200),
            "memory": _text(install["memory"], "install.memory", 200),
            "steps": _strings(install["steps"], "install.steps", limit=MAX_STEPS),
        },
        "verify": {
            "commands": _strings(verify["commands"], "verify.commands", limit=MAX_STEPS),
            "expect": _text(verify["expect"], "verify.expect"),
        },
        "authorization": authorization,
        "costs_money": record["costs_money"],
        "size_hint": _text(record["size_hint"], "size_hint", 200),
        "source_status": source_status,
        "notes": _optional_text(record["notes"], "notes"),
    }


def _entry_template(
    *,
    entry_id: str,
    name: str,
    provides: str,
    why_heavy: str,
    platforms: list[str],
    license_name: str,
    control: str,
    license_notes: str,
    source_urls: list[str],
    target_dir: str,
    requirements: list[str],
    disk: str,
    memory: str,
    steps: list[str],
    verify_commands: list[str],
    expect: str,
    authorization: str,
    costs_money: bool,
    size_hint: str,
    source_status: str,
    notes: str,
) -> dict[str, Any]:
    return _entry(
        {
            "id": entry_id,
            "name": name,
            "provides": provides,
            "why_heavy": why_heavy,
            "platforms": platforms,
            "license": {"name": license_name, "control": control, "notes": license_notes},
            "install": {
                "source_urls": source_urls,
                "target_dir": target_dir,
                "requirements": requirements,
                "disk": disk,
                "memory": memory,
                "steps": steps,
            },
            "verify": {"commands": verify_commands, "expect": expect},
            "authorization": authorization,
            "costs_money": costs_money,
            "size_hint": size_hint,
            "source_status": source_status,
            "notes": notes,
        }
    )


def _builtin_entries() -> dict[str, dict[str, Any]]:
    """The owner-reviewed list (2026-10-24 decision table items 14-17).

    Steps name the official project and what to check; they are instructions for
    a device agent, not a tested installer. Nothing here is downloaded at import.
    """
    entries = [
        _entry_template(
            entry_id="locate-anything",
            name="LocateAnything（MLX 版，看图找东西）",
            provides="在一张图里指出某个东西在哪里，给出位置框，配合电脑操作就能点界面。",
            why_heavy="视觉定位模型权重数 GB，推理需要苹果芯片的统一内存，服务器（无显卡的 ECS）跑不动。",
            platforms=["macos"],
            license_name="英伟达 LocateAnything 权重：仅研究/非营利；基座通义千问研究许可",
            control="⚠️",
            license_notes="权重许可仅限研究与个人非营利使用，不得商用、不得再分发；仅能装在 Sir 自己的设备上，不随公开仓库分发。是否接受由 Sir 判断。",
            source_urls=[
                "https://huggingface.co/nvidia",
                "https://github.com/ml-explore/mlx",
            ],
            target_dir="~/.jarvis-devices/capabilities/locate-anything",
            requirements=["Apple silicon (M 系列)", "python3.11+", "mlx", "约 4-6 GB 可用内存"],
            disk="模型权重数 GB（按实际下载包计）",
            memory="推理时约 4-6 GB，按需加载，用完卸载",
            steps=[
                "先向 Sir 报告：此能力权重为仅研究/非营利许可，需他本人确认后才安装。",
                "在 Hugging Face 上定位英伟达官方 LocateAnything 权重仓库，记录仓库名与 commit。",
                "把权重下载到 ~/.jarvis-devices/capabilities/locate-anything/weights/（目录 0700）。",
                "在隔离虚拟环境 ~/.jarvis-devices/capabilities/locate-anything/venv 安装 mlx 与该模型的推理脚本依赖，不装进主环境。",
                "写一个最小推理入口：输入图片路径与要找的东西（英文或中文名词），输出归一化坐标框与置信度。",
                "用 3 张真实图片各跑一次，记录延迟与峰值内存。",
                "把实际下载来源、commit、文件 sha256 与许可原文链接写进该目录的 SOURCE.md。",
            ],
            verify_commands=[
                "python -c \"import mlx.core as mx; print(mx.__version__)\"",
                "~/.jarvis-devices/capabilities/locate-anything/venv/bin/python -c \"import json,sys; print(json.dumps({'ok': True}))\"",
            ],
            expect="依赖可导入、权重文件存在且 sha256 与 SOURCE.md 一致、三张样例图都能返回至少一个坐标框。",
            authorization="L3",
            costs_money=False,
            size_hint="约 4-6 GB 内存 + 数 GB 权重",
            source_status="unverified",
            notes="2026-10-24 决策表第 14 项：许可受约束，需 Sir 判断；本清单只登记，不预装。",
        ),
        _entry_template(
            entry_id="real-esrgan",
            name="Real-ESRGAN（图片变清晰）",
            provides="把模糊或偏小的图片放大变清晰，修老照片、放大素材。",
            why_heavy="神经网络超分模型，CPU 上慢且占内存，装服务器会挤占主脑资源；按需在设备上跑更合适。",
            platforms=["macos", "linux"],
            license_name="Real-ESRGAN 代码与官方权重：BSD-3-Clause",
            control="✅",
            license_notes="BSD-3-Clause，可修改、可再分发，可本地运行；随附权重同为官方发布。",
            source_urls=["https://github.com/xinntao/Real-ESRGAN/releases"],
            target_dir="~/.jarvis-devices/capabilities/real-esrgan",
            requirements=["python3.10+", "pip", "约 2 GB 可用磁盘", "可选 ffmpeg（处理视频）"],
            disk="约 1-2 GB（依赖 + 权重）",
            memory="推理时约 1-2 GB，按需加载",
            steps=[
                "创建隔离虚拟环境 ~/.jarvis-devices/capabilities/real-esrgan/venv（目录 0700），不装进主环境。",
                "在该环境安装 Real-ESRGAN 官方包（pip install realesrgan 或按官方 README 的方式），记录版本。",
                "从官方 releases 下载 RealESRGAN_x4plus 权重到 weights/ 子目录，记录文件名与 sha256。",
                "写一个最小入口：输入图片路径、输出路径、放大倍数，输出处理后的文件路径与尺寸。",
                "用一张真实照片跑一次，记录耗时与内存峰值。",
                "把来源 URL、版本、sha256 写进该目录的 SOURCE.md。",
            ],
            verify_commands=[
                "~/.jarvis-devices/capabilities/real-esrgan/venv/bin/python -c \"import realesrgan, torch; print(torch.__version__)\"",
                "ls -l ~/.jarvis-devices/capabilities/real-esrgan/weights/",
            ],
            expect="依赖可导入、权重文件存在、对一张测试图输出尺寸为输入的 4 倍且肉眼更清晰。",
            authorization="L2.5",
            costs_money=False,
            size_hint="约 1-2 GB 磁盘，1-2 GB 内存",
            source_status="verified",
            notes="2026-10-24 决策表第 15 项：✅ BSD，纳入能力池按需安装。",
        ),
        _entry_template(
            entry_id="lama",
            name="LaMa（擦除修补）",
            provides="擦掉图片里的路人、水印、杂物，并自然补全背景。",
            why_heavy="图像修补模型推理占内存、依赖重，属于偶尔用一次的重能力，装服务器不划算。",
            platforms=["macos", "linux"],
            license_name="LaMa 代码与官方权重：Apache-2.0",
            control="✅",
            license_notes="Apache-2.0，可修改、可再分发，可本地运行。",
            source_urls=["https://github.com/advimman/lama"],
            target_dir="~/.jarvis-devices/capabilities/lama",
            requirements=["python3.10+", "pip", "约 1-2 GB 可用磁盘"],
            disk="约 1 GB（依赖 + big-lama 权重）",
            memory="推理时约 2 GB，按需加载",
            steps=[
                "创建隔离虚拟环境 ~/.jarvis-devices/capabilities/lama/venv（目录 0700），不装进主环境。",
                "按官方 README 安装 LaMa 推理依赖，记录版本。",
                "下载官方 big-lama 权重到 weights/ 子目录，记录文件名与 sha256。",
                "写一个最小入口：输入原图路径、掩码图路径、输出路径；掩码为白色区域表示要擦掉。",
                "用一张真实照片与手绘掩码跑一次，记录耗时与内存峰值。",
                "把来源 URL、版本、sha256 写进该目录的 SOURCE.md。",
            ],
            verify_commands=[
                "~/.jarvis-devices/capabilities/lama/venv/bin/python -c \"import torch; print(torch.__version__)\"",
                "ls -l ~/.jarvis-devices/capabilities/lama/weights/",
            ],
            expect="依赖可导入、权重存在、擦除区域被自然补全且输出尺寸与原图一致。",
            authorization="L2.5",
            costs_money=False,
            size_hint="约 1 GB 磁盘，约 2 GB 内存",
            source_status="verified",
            notes="2026-10-24 决策表第 16 项：✅ Apache，纳入能力池按需安装。",
        ),
        _entry_template(
            entry_id="open-design",
            name="open-design（设计工作台）",
            provides="做幻灯片、海报、网页、短动画这类设计活儿。",
            why_heavy="体量大（Node 工具链 + 模板 + 浏览器渲染），必须跑在隔离目录里，服务器上装会拖垮主脑。",
            platforms=["macos", "linux"],
            license_name="主项目 Apache-2.0；插件与模板许可待核实",
            control="⚠️",
            license_notes="主项目标称 Apache-2.0，但插件与模板的来源与许可未核实，且上游仓库地址在本清单中尚未确认；需 Sir 判断后才能安装。",
            source_urls=[],
            target_dir="~/.jarvis-devices/capabilities/open-design",
            requirements=["Node.js 20+", "npm", "约 2-4 GB 可用磁盘", "建议独立用户目录或容器隔离"],
            disk="约 2-4 GB",
            memory="构建时约 2-4 GB",
            steps=[
                "先向 Sir 报告：上游仓库地址与插件/模板许可尚未核实，需他确认来源后才能安装。",
                "Sir 确认来源后，把仓库地址与 commit 写进本清单覆盖文件（来源 + 日期）再重试。",
                "在 ~/.jarvis-devices/capabilities/open-design 下克隆仓库（目录 0700），不装进主环境。",
                "按官方 README 安装 Node 依赖，记录 Node 与依赖版本。",
                "用官方示例模板生成一份最小产出（例如一张海报或一页幻灯片）。",
                "把来源 URL、commit、许可原文链接写进该目录的 SOURCE.md。",
            ],
            verify_commands=[
                "node --version",
                "ls -l ~/.jarvis-devices/capabilities/open-design",
            ],
            expect="Node 版本满足要求、依赖安装完成、官方示例能生成一个可打开的文件。",
            authorization="L3",
            costs_money=False,
            size_hint="约 2-4 GB 磁盘",
            source_status="unverified",
            notes="2026-10-24 决策表第 17 项：✅ Apache 但插件模板另核、来源待确认，故按 L3 处理。",
        ),
    ]
    return {entry["id"]: entry for entry in entries}


class CapabilityCatalog:
    """Built-in entries, optionally overridden (tighten-only) by a private file."""

    def __init__(self, data_root: Path | None = None) -> None:
        self.data_root = None if data_root is None else Path(data_root).expanduser()
        self.path = (
            None if self.data_root is None else self.data_root / "capability_catalog.json"
        )
        self._builtin = _builtin_entries()
        self._entries: dict[str, dict[str, Any]] = dict(self._builtin)
        self.overrides: list[dict[str, Any]] = []
        if self.path is not None:
            self._apply_override_file()

    # ------------------------------------------------------------- override
    def _read_override(self) -> dict[str, Any] | None:
        path = cast(Path, self.path)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise CatalogError("catalog_unreadable", {"path": str(path)}) from exc
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & 0o077
            ):
                raise CatalogError("catalog_not_private", {"path": str(path)})
            if info.st_size > MAX_FILE_BYTES:
                raise CatalogError("catalog_too_large")
            body = os.read(fd, MAX_FILE_BYTES + 1)
        finally:
            os.close(fd)
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise CatalogError("catalog_corrupt") from None
        if not isinstance(data, dict):
            raise CatalogError("catalog_corrupt")
        return cast(dict[str, Any], data)

    def _apply_override_file(self) -> None:
        data = self._read_override()
        if data is None:
            return
        document = cast(dict[str, Any], data)
        if set(document) - {"version", "source", "reviewed_on", "entries"}:
            raise CatalogError("catalog_corrupt", {"reason": "unknown_keys"})
        if document.get("version") != 1:
            raise CatalogError("catalog_corrupt", {"reason": "version"})
        source = document.get("source")
        if type(source) is not str or not source.strip() or len(source) > 500:
            raise CatalogError("catalog_override_needs_source")
        reviewed = document.get("reviewed_on")
        if type(reviewed) is not str:
            raise CatalogError("catalog_override_needs_date")
        try:
            date.fromisoformat(reviewed)
        except ValueError:
            raise CatalogError("catalog_override_needs_date") from None
        raw_entries = document.get("entries")
        if not isinstance(raw_entries, dict):
            raise CatalogError("catalog_corrupt", {"reason": "entries"})
        overrides = cast(dict[str, Any], raw_entries)
        if len(overrides) > MAX_ENTRIES:
            raise CatalogError("catalog_too_large")
        applied: list[dict[str, Any]] = []
        for key, raw in overrides.items():
            if not isinstance(key, str) or not _ID.fullmatch(key):
                raise CatalogError("catalog_corrupt", {"reason": "entry_id"})
            if not isinstance(raw, dict):
                raise CatalogError("catalog_corrupt", {"reason": "entry"})
            patch = cast(dict[str, Any], raw)
            base = self._builtin.get(key)
            if base is None:
                # A new capability may be described here, but only as L3:
                # adding it to a file must never make it auto-installable.
                if patch.get("authorization") != "L3":
                    raise CatalogError("override_relaxes_authorization", {"id": key})
                merged = _entry({**_patch_placeholder(key), **patch}, entry_id=key)
            else:
                if patch.get("authorization") not in (None, "L3", base["authorization"]):
                    raise CatalogError("override_relaxes_authorization", {"id": key})
                if "id" in patch and patch["id"] != key:
                    raise CatalogError("catalog_corrupt", {"reason": "entry_id"})
                merged = _entry({**base, **patch}, entry_id=key)
                if _RANK[merged["authorization"]] < _RANK[base["authorization"]]:
                    raise CatalogError("override_relaxes_authorization", {"id": key})
                # A file may add facts, never upgrade a judgement: relabelling a
                # constrained license as fully controllable, or an unconfirmed
                # source as verified, would change what Sir is told.
                if (
                    base["license"]["control"] == "⚠️"
                    and merged["license"]["control"] != "⚠️"
                ):
                    raise CatalogError("override_relaxes_control", {"id": key})
                if (
                    base["source_status"] == "unverified"
                    and merged["source_status"] != "unverified"
                ):
                    raise CatalogError("override_relaxes_source_status", {"id": key})
            self._entries[key] = merged
            applied.append({"id": key, "source": source, "reviewed_on": reviewed})
        self.overrides = applied

    # ----------------------------------------------------------------- API
    def list(self) -> list[dict[str, Any]]:
        """Every effective entry, sorted by id (copies)."""
        return [deepcopy(self._entries[key]) for key in sorted(self._entries)]

    def get(self, catalog_id: str) -> dict[str, Any]:
        if type(catalog_id) is not str or not _ID.fullmatch(catalog_id):
            raise CatalogError("invalid_catalog_id")
        entry = self._entries.get(catalog_id)
        if entry is None:
            raise CatalogError("unknown_capability", {"catalog_id": catalog_id})
        return deepcopy(entry)

    def search(self, keyword: str) -> list[dict[str, Any]]:
        """Case-insensitive substring match over id, name, provides and license."""
        if type(keyword) is not str or not keyword.strip():
            raise CatalogError("invalid_keyword")
        needle = keyword.strip().lower()
        hits: list[dict[str, Any]] = []
        for key in sorted(self._entries):
            entry = self._entries[key]
            haystack = " ".join(
                [
                    entry["id"],
                    entry["name"],
                    entry["provides"],
                    entry["why_heavy"],
                    entry["license"]["name"],
                ]
            ).lower()
            if needle in haystack:
                hits.append(deepcopy(entry))
        return hits

    def classify(self, catalog_id: str) -> str:
        """``L2.5``, ``L3`` or ``unknown`` (unknown is never auto-installable)."""
        if type(catalog_id) is not str or not _ID.fullmatch(catalog_id):
            return "unknown"
        entry = self._entries.get(catalog_id)
        if entry is None:
            return "unknown"
        return str(entry["authorization"])

    def add_catalog_suggestion(self, draft: dict) -> dict:
        """Add a new capability suggestion from an evolution proposal to the override file.

        Only L3 (requires Sir's approval) entries may be added this way. Writes
        atomically to self.path with mode 0600.  The entry is stored as a raw
        patch dict (no full _entry validation required — the override loader
        validates on next read).
        """
        if self.path is None:
            raise CatalogError("catalog_no_path")
        entry_id = draft.get("id", "")
        if not isinstance(entry_id, str) or not _ID.fullmatch(entry_id):
            raise CatalogError("invalid_catalog_id")
        if draft.get("authorization") not in (None, "L3"):
            raise CatalogError("override_relaxes_authorization", {"id": entry_id})
        # Build the patch: only safe, descriptive keys from the draft.
        patch: dict = {"authorization": "L3"}
        name = draft.get("name", "")
        if isinstance(name, str) and name.strip():
            patch["name"] = name.strip()[:200]
        source_url = draft.get("source_url", "")
        entry_name = patch.get("name") or entry_id
        # Build a complete install dict (all fields required by _entry).
        install_dict = {
            "source_urls": [source_url] if isinstance(source_url, str) and _URL.fullmatch(source_url) else [],
            "target_dir": "~/.jarvis-devices/capabilities/" + entry_id,
            "requirements": ["python3.10+"],
            "disk": "unknown",
            "memory": "unknown",
            "steps": ["Install " + entry_name + " on the device per source documentation."],
        }
        patch["install"] = install_dict
        # Complete verify dict (all fields required by _entry).
        patch["verify"] = {
            "commands": ["echo 'pending review'"],
            "expect": "pending review",
        }
        license_raw = draft.get("license", "")
        if isinstance(license_raw, str) and license_raw.strip():
            clean_lic = license_raw.strip()
            if clean_lic.startswith("license:"):
                clean_lic = clean_lic[len("license:"):]
            patch["license"] = {"name": clean_lic[:200], "control": "⚠️", "notes": ""}
        # platforms: suggestion applies to all platforms (Sir must review before install).
        patch["platforms"] = ["macos", "linux"]
        # Required non-empty text fields: use placeholder text so _entry validates.
        # Sir must review and fill these in before the entry is usable.
        patch["provides"] = patch.get("name") or entry_id
        patch["why_heavy"] = "pending-review"
        patch["size_hint"] = "unknown"
        patch["source_status"] = "unverified"
        patch["costs_money"] = False
        patch["notes"] = ""
        # Read-modify-write atomically.
        existing = self._read_override() or {}
        if existing.get("version") not in (None, 1):
            raise CatalogError("catalog_corrupt", {"reason": "version"})
        if not existing or "version" not in existing:
            from datetime import date
            existing = {
                "version": 1,
                "source": "self_evolution",
                "reviewed_on": date.today().isoformat(),
                "entries": {},
            }
        entries = existing.setdefault("entries", {})
        entries[entry_id] = patch
        body = (json.dumps(existing, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        import tempfile as _tf
        tmp_fd, tmp_path = _tf.mkstemp(
            dir=self.path.parent,
            prefix=f".{self.path.name}.",
            suffix=".tmp",
        )
        try:
            os.write(tmp_fd, body)
            os.fchmod(tmp_fd, 0o600)
            os.close(tmp_fd)
            tmp_fd = -1
            os.replace(tmp_path, self.path)
            tmp_path = None
        finally:
            if tmp_fd != -1:
                os.close(tmp_fd)
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        return patch

    def install_plan(self, catalog_id: str, device_id: str) -> dict[str, Any]:
        """Structured install plan for one device; executes nothing.

        The ``instruction`` field is the task text a device agent receives. It is
        assembled from the entry's own recorded steps, never authored here.
        """
        entry = self.get(catalog_id)
        if type(device_id) is not str or not device_id.strip():
            raise CatalogError("invalid_device_id")
        authorization = entry["authorization"]
        needs_approval = authorization != "L2.5"
        reasons: list[str] = []
        if authorization != "L2.5":
            reasons.append("authorization:" + authorization)
        if entry["license"]["control"] == "⚠️":
            reasons.append("license_constrained")
        if entry["source_status"] != "verified":
            reasons.append("source_unverified")
        if entry["costs_money"]:
            reasons.append("costs_money")
        instruction = "\n".join(
            [
                f"Install capability '{entry['id']}' ({entry['name']}) on device '{device_id}'.",
                "Do not install it anywhere else; do not modify the JARVIS server.",
                "Record every source you actually use, with version/commit and sha256.",
                "Install location: " + entry["install"]["target_dir"],
                "Steps:",
                *[f"{index}. {step}" for index, step in enumerate(entry["install"]["steps"], 1)],
                "Verify with:",
                *[f"- {command}" for command in entry["verify"]["commands"]],
                "Expected: " + entry["verify"]["expect"],
                "Report back: installed path, version, disk used, and the verify output.",
            ]
        )
        return {
            "catalog_id": entry["id"],
            "device_id": device_id,
            "name": entry["name"],
            "authorization": authorization,
            "requires_owner_approval": needs_approval,
            "approval_reasons": reasons,
            "platforms": list(entry["platforms"]),
            "license": deepcopy(entry["license"]),
            "costs_money": entry["costs_money"],
            "size_hint": entry["size_hint"],
            "target_dir": entry["install"]["target_dir"],
            "source_urls": list(entry["install"]["source_urls"]),
            "source_status": entry["source_status"],
            "requirements": list(entry["install"]["requirements"]),
            "disk": entry["install"]["disk"],
            "memory": entry["install"]["memory"],
            "steps": list(entry["install"]["steps"]),
            "verify": deepcopy(entry["verify"]),
            "instruction": instruction,
        }


def _patch_placeholder(entry_id: str) -> dict[str, Any]:
    """Required-field skeleton for a brand-new override entry (no invented content)."""
    return {
        "id": entry_id,
        "name": "",
        "provides": "",
        "why_heavy": "",
        "platforms": [],
        "license": {"name": "", "control": "⚠️", "notes": ""},
        "install": {
            "source_urls": [],
            "target_dir": "",
            "requirements": [],
            "disk": "",
            "memory": "",
            "steps": [],
        },
        "verify": {"commands": [], "expect": ""},
        "authorization": "L3",
        "costs_money": False,
        "size_hint": "",
        "source_status": "unverified",
        "notes": "",
    }


# --------------------------------------------------------------------- CLI
def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Capability catalog for device-side heavy capabilities (prints JSON)."
    )
    parser.add_argument("--data-dir", default=str(Path.home() / ".jarvis"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    show = commands.add_parser("show")
    show.add_argument("id")
    search = commands.add_parser("search")
    search.add_argument("keyword")
    plan = commands.add_parser("plan")
    plan.add_argument("id")
    plan.add_argument("--device", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        catalog = CapabilityCatalog(Path(cast(str, arguments.data_dir)))
        if arguments.command == "list":
            body: dict[str, Any] = {
                "ok": True,
                "entries": [
                    {
                        "id": entry["id"],
                        "name": entry["name"],
                        "authorization": entry["authorization"],
                        "control": entry["license"]["control"],
                        "size_hint": entry["size_hint"],
                        "costs_money": entry["costs_money"],
                    }
                    for entry in catalog.list()
                ],
                "overrides": catalog.overrides,
            }
        elif arguments.command == "show":
            body = {"ok": True, "entry": catalog.get(cast(str, arguments.id))}
        elif arguments.command == "search":
            body = {"ok": True, "entries": catalog.search(cast(str, arguments.keyword))}
        else:
            body = {
                "ok": True,
                "plan": catalog.install_plan(
                    cast(str, arguments.id), cast(str, arguments.device)
                ),
            }
    except CatalogError as exc:
        print(json.dumps({"ok": False, "error": exc.code, "detail": exc.detail}, ensure_ascii=False))
        return 1
    print(json.dumps(body, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
