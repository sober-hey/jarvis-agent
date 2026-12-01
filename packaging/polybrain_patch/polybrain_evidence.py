#!/usr/bin/env python3
"""PolyBrain evidence prefetch — JARVIS patch (not upstream).

Why this file exists
--------------------
Upstream's researcher is told "You MUST use web tools" and is expected to call
Hermes' own ``web_search`` / ``web_extract``.  On the JARVIS server those tools
route through the engine's default web backend (``ddgs``), which times out after
30 s per call and then falls back to a keyless rescue backend.  A single search
therefore costs ~31 s, every result is ~6 KB of context, and the researcher's
context hits the compression threshold repeatedly (each compression is a 50-80 s
LLM call).  That is how a single researcher task burns its 900 s budget with
zero output.

This module moves the search/fetch step out of the model loop:

  1. search  -> JARVIS ``packaging/search.py`` (DeepSeek Search API when
                ``DEEPSEEK_SEARCH_KEY`` / ``DEEPSEEK_SEARCH_KEY_FILE`` /
                ``~/.jarvis/deepseek-search.key`` is present, else the keyless
                360/Sogou HTML providers that are reachable from mainland ECS).
  2. fetch   -> the same module's ``fetch()`` (DeepSeek Fetch) when a key
                exists, else a direct urllib GET with a bounded HTML->text
                conversion.
  3. write   -> ``<run_dir>/raw_sources/NN_slug.md`` snapshots plus an
                ``INDEX.md`` that records the HTTP status of every URL, so a
                verifier can check reachability from data instead of guessing.

The researcher then reads local files (``read_file``) instead of network tools.
Secrets: this module never logs or echoes the key; it only asks the search
module whether a key is configured.
"""

from __future__ import annotations

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import importlib.util
import json
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterable
from datetime import UTC, datetime
from html import unescape
from pathlib import Path
from threading import Lock
from typing import Any

_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
_MAX_HTML_BYTES = 2_000_000
_DEFAULT_PER_SOURCE_CHARS = 6000
_DEFAULT_MAX_SOURCES = 6

_SEARCH_CANDIDATES = (
    _site_path("/opt/jarvis/packaging/search.py"),
    _site_path("/opt/jarvis-dev/packaging/search.py"),
)

_backend_lock = Lock()
_backend_cache: dict[str, Any] = {}


# ---------------------------------------------------------------------------
# JARVIS search backend loading
# ---------------------------------------------------------------------------

def load_search_backend(explicit: str | None = None):
    """Import JARVIS ``packaging/search.py``; return the module or None.

    Lookup order: ``POLYBRAIN_SEARCH_PY`` env value, ``explicit`` argument, then
    the two known production/dev paths.  Failure is soft: the caller falls back
    to Hermes' own web toolsets.
    """
    import os

    candidates: list[str] = []
    env_path = os.environ.get("POLYBRAIN_SEARCH_PY", "").strip()
    if env_path:
        candidates.append(env_path)
    if explicit:
        candidates.append(explicit)
    candidates.extend(_SEARCH_CANDIDATES)

    with _backend_lock:
        for raw in candidates:
            path = Path(raw).expanduser()
            if not path.is_file():
                continue
            key = str(path.resolve())
            if key in _backend_cache:
                return _backend_cache[key]
            spec = importlib.util.spec_from_file_location("jarvis_search_backend", path)
            if spec is None or spec.loader is None:
                continue
            module = importlib.util.module_from_spec(spec)
            try:
                spec.loader.exec_module(module)
            except Exception as exc:  # pragma: no cover - defensive
                print(f"[evidence] load {path} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
                continue
            if not callable(getattr(module, "search", None)):
                continue
            _backend_cache[key] = module
            return module
    return None


def backend_status() -> dict[str, Any]:
    """Describe which backend a run will use (no key material is read)."""
    backend = load_search_backend()
    if backend is None:
        return {"available": False, "module": None, "keyless": None}
    keyless = True
    resolver = getattr(backend, "_resolve_key", None)
    if callable(resolver):
        try:
            keyless = not bool(resolver())
        except Exception:
            keyless = True
    return {
        "available": True,
        "module": getattr(backend, "__file__", "?"),
        "keyless": keyless,
    }


# ---------------------------------------------------------------------------
# Hermes engine web tools (secondary backend)
# ---------------------------------------------------------------------------

_ENGINE_CANDIDATES = (_site_path("/opt/jarvis/components/agent_engine/upstream"),)


class EngineWebBackend:
    """Hermes 引擎自带的 web 工具适配器（次级后端）。

    ``packaging/search.py`` 在没有 DeepSeek key 时会退到无 key 网页后端并返回空；
    此时改用 Hermes 引擎自己的 ``web_search``/``web_extract``——它走
    ``web.search_backend`` 配置与无 key 免费环，服务器上实测可用。这里只做
    JSON 形状转换，不复制任何凭据。
    """

    def __init__(self, web_tools: Any) -> None:
        self.web_tools = web_tools
        self.name = "hermes_engine"

    def search(self, query: str, limit: int = 6) -> list[dict[str, Any]]:
        raw = self.web_tools.web_search_tool(query, int(limit))
        payload = json.loads(raw) if isinstance(raw, str) else (raw or {})
        data = payload.get("data") or {}
        rows = data.get("web") or []
        hits: list[dict[str, Any]] = []
        for row in rows:
            url = (row.get("url") or "").strip()
            if not url:
                continue
            hits.append({
                "url": url,
                "title": (row.get("title") or url).strip(),
                "snippet": (row.get("description") or "").strip(),
            })
        return hits

    def fetch(self, url: str, timeout: float = 20.0) -> tuple[str, int | None, str]:
        import asyncio

        raw = asyncio.run(self.web_tools.web_extract_tool([url]))
        payload = json.loads(raw) if isinstance(raw, str) else (raw or {})
        for row in payload.get("results") or []:
            text = row.get("content") or row.get("markdown") or row.get("text") or ""
            if text:
                return text, 200, ""
            err = row.get("error") or ""
            if err:
                return "", None, str(err)[:200]
        return "", None, "engine_extract_empty"


def load_engine_backend() -> EngineWebBackend | None:
    """导入 Hermes 引擎的 web 工具；失败返回 None（不影响主路径）。"""
    import os

    candidates = [os.environ.get("POLYBRAIN_ENGINE_DIR", "").strip(), *_ENGINE_CANDIDATES]
    with _backend_lock:
        for raw in candidates:
            if not raw:
                continue
            root = Path(raw).expanduser()
            if not (root / "tools" / "web_tools.py").is_file():
                continue
            key = f"engine:{root}"
            if key in _backend_cache:
                return _backend_cache[key]
            if str(root) not in sys.path:
                sys.path.insert(0, str(root))
            try:
                from tools import web_tools  # noqa: PLC0415
            except Exception as exc:
                print(f"[evidence] engine web tools unavailable ({root}): {type(exc).__name__}: {exc}", file=sys.stderr)
                continue
            backend = EngineWebBackend(web_tools)
            _backend_cache[key] = backend
            return backend
    return None


def engine_backend() -> EngineWebBackend | None:
    """``load_engine_backend`` 的绝不抛异常包装。

    干净环境（没有 HERMES_HOME、没有引擎目录、引擎导入期读配置失败）里必须
    退化成"没有引擎兜底"，而不是把异常带进证据预取。
    """
    try:
        return load_engine_backend()
    except Exception as exc:  # pragma: no cover - defensive
        print(f"[evidence] engine backend unavailable: {type(exc).__name__}: {exc}", file=sys.stderr)
        return None


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------

_TAG_RE = re.compile(r"<[^>]+>")
_DROP_RE = re.compile(r"(?is)<(script|style|noscript|svg)\b.*?</\1>")
_WS_RE = re.compile(r"[ \t\r\f\v]+")
_BLANK_RE = re.compile(r"\n{3,}")


def html_to_text(markup: str) -> str:
    """Bounded HTML -> plain text (titles, paragraphs, list items kept)."""
    text = _DROP_RE.sub(" ", markup)
    text = re.sub(r"(?i)</(p|div|li|tr|h[1-6]|br|section|article)>", "\n", text)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = _TAG_RE.sub("", text)
    text = unescape(text)
    text = _WS_RE.sub(" ", text)
    text = "\n".join(line.strip() for line in text.split("\n"))
    return _BLANK_RE.sub("\n\n", text).strip()


_UNSET = object()


def _fetch_via_backend(backend: Any, url: str, *, timeout: int = 20) -> tuple[str | None, int | None, str]:
    """只用注入/主后端的 ``fetch`` 抓一次；无后端、抛错、空结果都返回空文本。

    显式注入（``POLYBRAIN_SEARCH_PY``）的后端必须优先于引擎兜底：上一版的
    collect() 先试引擎，注入的 ``fetch`` 根本不会被调用，DeepSeek Fetch 上线后
    也永远用不上。
    """
    fetch = getattr(backend, "fetch", None)
    if not callable(fetch):
        return None, None, ""
    try:
        text = fetch(url, timeout=timeout) if _accepts_timeout(fetch) else fetch(url)
    except Exception as exc:
        return None, None, f"{type(exc).__name__}"
    if text and str(text).strip():
        return str(text).strip(), 200, ""
    return None, None, ""


def _direct_fetch(url: str, *, timeout: int = 20) -> tuple[str | None, int | None, str]:
    """Direct urllib GET with a bounded HTML->text conversion. Never raises."""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": _UA, "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", None) or 200
            ctype = (resp.headers.get_content_type() if resp.headers else "") or ""
            raw = resp.read(_MAX_HTML_BYTES)
            charset = (resp.headers.get_content_charset() if resp.headers else None) or "utf-8"
    except urllib.error.HTTPError as exc:
        return None, exc.code, f"HTTP {exc.code}"
    except Exception as exc:
        return None, None, f"{type(exc).__name__}: {exc}"

    body = raw.decode(charset, errors="replace")
    if "html" in ctype or body.lstrip().lower().startswith(("<!doctype html", "<html")):
        body = html_to_text(body)
    return body.strip() or None, status, ""


def fetch_url(url: str, *, timeout: int = 20, backend: Any = _UNSET) -> tuple[str | None, int | None, str]:
    """Fetch one URL. Returns ``(text, http_status, error)``.

    Order: the backend's ``fetch`` (DeepSeek Fetch when a key/injection exists)
    then a direct GET.  The engine web tools are NOT tried here — collect() owns
    the 主后端 -> 引擎 -> 直连 ordering so a URL is never fetched twice by the
    same layer.
    """
    if backend is _UNSET:
        backend = load_search_backend()
    text, status, _error = _fetch_via_backend(backend, url, timeout=timeout)
    if text:
        return text, status, ""
    return _direct_fetch(url, timeout=timeout)


def _accepts_timeout(func) -> bool:
    try:
        import inspect

        return "timeout" in inspect.signature(func).parameters
    except Exception:  # pragma: no cover - defensive
        return False


# ---------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------

def _slug(url: str, index: int) -> str:
    host = re.sub(r"^https?://", "", url).split("/")[0]
    path = re.sub(r"[^A-Za-z0-9]+", "-", url.split("/", 3)[-1] if url.count("/") > 3 else "").strip("-")
    base = re.sub(r"[^A-Za-z0-9.]+", "-", host).strip("-") or "source"
    tail = f"-{path[:40].strip('-')}" if path else ""
    return f"{index:02d}-{base}{tail}"


def _dedupe(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for item in items:
        url = str(item.get("url") or "").strip()
        if not url or url in seen or not url.startswith(("http://", "https://")):
            continue
        seen.add(url)
        out.append({"url": url, "title": str(item.get("title") or url).strip()})
    return out


def build_queries(objective: str, extra: Iterable[str] = (), limit: int = 4) -> list[str]:
    """Derive bounded search queries from the objective and task goals."""
    queries: list[str] = []
    raw = [objective, *extra]
    # 中文问题会漏掉英文权威文档（如 sqlite.org 官方页面），先把英文提示查询排在最前；
    # 抓取失败/过短的候选不会进来源表，所以顺序优化没有污染风险。
    if any("\u4e00" <= ch <= "\u9fff" for ch in str(objective or "")):
        tokens = re.findall(r"[A-Za-z][A-Za-z0-9_.+#-]{1,}", " ".join(raw))
        ascii_hint = " ".join(dict.fromkeys(tokens))[:80].strip()
        if len(ascii_hint) >= 6:
            queries.append(f"{ascii_hint} official documentation")
    for text in raw:
        clean = re.sub(r"\s+", " ", str(text or "")).strip()
        if not clean:
            continue
        for piece in (clean[:120], *re.findall(r"[A-Za-z][A-Za-z0-9_.+#-]{2,}(?:\s+[A-Za-z][A-Za-z0-9_.+#-]{2,}){0,2}", clean)[:2]):
            piece = piece.strip()
            if piece and piece not in queries and len(piece) >= 4:
                queries.append(piece)
            if len(queries) >= limit:
                return queries
    return queries


def collect(
    objective: str,
    *,
    extra_queries: Iterable[str] = (),
    outdir: Path | str,
    max_sources: int = _DEFAULT_MAX_SOURCES,
    per_source_chars: int = _DEFAULT_PER_SOURCE_CHARS,
    results_per_query: int = 6,
    fetch_timeout: int = 20,
    min_chars: int = 400,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Search + fetch + snapshot. Returns a summary dict (never raises).

    ``min_chars`` guards against counting a stalled/truncated fetch (e.g. a host
    that answers in 20 s with 3 KB of HTML) as a usable source:短于门槛的抓取
    会被记为 ``too_short`` 并继续尝试下一个候选来源，直到凑够 ``max_sources``。

    抓取顺序固定为「注入/主后端 → 引擎兜底 → 直连」，每个来源快照记录 ``via``。
    """
    started = time.monotonic()
    outdir = Path(outdir)
    summary: dict[str, Any] = {
        "ok": False,
        "reason": "",
        "queries": [],
        "sources": [],
        "index_path": "",
        "elapsed_sec": 0.0,
        "backend": backend_status(),
    }

    backend = load_search_backend()
    if backend is None:
        summary["reason"] = "search_backend_unavailable"
        return summary

    queries = build_queries(objective, extra_queries)
    summary["queries"] = queries
    if not queries:
        summary["reason"] = "no_queries"
        return summary

    found: list[dict[str, Any]] = []
    search_errors: list[str] = []
    for query in queries:
        if deadline is not None and time.monotonic() > deadline - 60:
            break
        try:
            hits = backend.search(query, results_per_query) or []
        except Exception as exc:
            search_errors.append(f"{query}: {type(exc).__name__}: {exc}")
            hits = []
        if not hits and not found:
            # 无 key 时 packaging/search.py 每个查询要 30+ 秒还拿不到结果，
            # 第一条就空说明这条路当前不可用，直接转引擎后端，不再逐条试错。
            search_errors.append(f"{query}: empty")
            break
        found.extend(hits)
    summary["search_errors"] = search_errors
    if found:
        summary["search_backend"] = "jarvis_search"

    if not found:
        # 主后端（packaging/search.py / POLYBRAIN_SEARCH_PY 注入）拿不到结果时才改用
        # Hermes 引擎自己的 web 工具：它走 web.search_backend 与无 key 免费环。
        engine = engine_backend()
        if engine is not None:
            for query in queries[:2]:
                if deadline is not None and time.monotonic() > deadline - 60:
                    break
                try:
                    hits = engine.search(query, results_per_query) or []
                except Exception as exc:
                    search_errors.append(f"engine:{query}: {type(exc).__name__}: {exc}")
                    continue
                found.extend(hits)
            summary["search_errors"] = search_errors
            if found:
                summary["search_backend"] = "hermes_engine"

    candidates = _dedupe(found)
    summary["candidates"] = len(candidates)
    if not candidates:
        summary["reason"] = "no_search_results" if not search_errors else "search_failed"
        return summary

    outdir.mkdir(parents=True, exist_ok=True)
    snapshots: list[dict[str, Any]] = []
    good = 0
    max_attempts = max(max_sources * 3, max_sources)
    for index, item in enumerate(candidates, start=1):
        if good >= max_sources or index > max_attempts:
            break
        url = item["url"]
        if deadline is not None and time.monotonic() > deadline - 30:
            snapshots.append({"url": url, "title": item["title"], "path": "", "chars": 0, "status": None, "error": "skipped_budget", "via": ""})
            continue
        text, status, error, via = "", None, "", ""
        # 顺序：注入/主后端（POLYBRAIN_SEARCH_PY 或 packaging/search.py）→ 引擎兜底
        # → 直连。注入的 fetch 必须第一个跑，否则 fake/DeepSeek Fetch 永远被短路；
        # 引擎只在主后端返回空时兜底（firecrawl 匿名端实测 2-3 秒，比直连快）。
        text, status, error = _fetch_via_backend(backend, url, timeout=fetch_timeout)
        if text:
            via = "jarvis_search"
        else:
            engine_fetch = engine_backend()
            if engine_fetch is not None:
                try:
                    text, status, error = engine_fetch.fetch(url, timeout=fetch_timeout)
                except Exception as exc:
                    error = f"engine_{type(exc).__name__}"
                    text = ""
                if text:
                    via = "hermes_engine"
        if not text:
            text, status, error = _direct_fetch(url, timeout=fetch_timeout)
            if text:
                via = "direct"
        if not text:
            snapshots.append({"url": url, "title": item["title"], "path": "", "chars": 0, "status": status, "error": error or "empty", "via": ""})
            continue
        if len(text) < min_chars:
            snapshots.append({"url": url, "title": item["title"], "path": "", "chars": len(text), "status": status, "error": "too_short", "via": via})
            continue
        clipped = text[:per_source_chars]
        path = outdir / f"{_slug(url, index)}.md"
        header = (
            f"<!-- source url: {url} -->\n"
            f"<!-- fetched_at: {datetime.now(UTC).isoformat(timespec='seconds')} "
            f"status: {status} chars: {len(clipped)} -->\n\n"
        )
        path.write_text(header + clipped, encoding="utf-8")
        snapshots.append(
            {
                "url": url,
                "title": item["title"],
                "path": str(path),
                "chars": len(clipped),
                "status": status,
                "error": "",
                "via": via,
            }
        )
        good += 1

    good_snaps = [s for s in snapshots if s["path"]]
    index_lines = [
        "# 抓取的来源快照（run 内本地文件）",
        "",
        f"- 后端: {summary['backend']['module']}（keyless={summary['backend']['keyless']}）",
        f"- 查询: {' / '.join(queries)}",
        f"- 抓取成功: {len(good_snaps)}/{len(snapshots)}；耗时 {round(time.monotonic() - started, 1)}s",
        "",
        "| # | 标题 | URL | 状态 | 字数 | 来源 | 快照文件 |",
        "|---|------|-----|------|------|------|----------|",
    ]
    for i, snap in enumerate(snapshots, start=1):
        title = snap["title"].replace("|", "/")[:80]
        state = snap["status"] if snap["status"] is not None else (snap["error"] or "error")
        index_lines.append(
            f"| {i} | {title} | {snap['url']} | {state} | {snap['chars']} | {snap.get('via') or '—'} | {snap['path'] or '—'} |"
        )
    index_path = outdir.parent / "INDEX.md"
    index_path.write_text("\n".join(index_lines) + "\n", encoding="utf-8")

    summary["index_path"] = str(index_path)
    summary["sources"] = snapshots
    summary["ok"] = bool(good)
    summary["reason"] = "" if good else "fetch_failed"
    summary["elapsed_sec"] = round(time.monotonic() - started, 1)
    return summary


def index_for_prompt(summary: dict[str, Any], per_source_chars: int = _DEFAULT_PER_SOURCE_CHARS) -> str:
    """Compact, prompt-sized rendering of a collect() summary."""
    if not summary.get("ok"):
        return ""
    lines = [
        f"可用来源：{len([s for s in summary['sources'] if s['path']])} 份本地快照（INDEX: {summary['index_path']}）",
    ]
    for i, snap in enumerate([s for s in summary["sources"] if s["path"]], start=1):
        body = ""
        try:
            body = Path(snap["path"]).read_text(encoding="utf-8")
        except Exception:
            body = ""
        lines.append("")
        lines.append(f"#### [{i}] {snap['title']}")
        lines.append(f"URL: {snap['url']}")
        lines.append(f"本地快照: {snap['path']}（{snap['chars']} 字，HTTP {snap['status']}）")
        if body:
            lines.append("--- 摘要 ---")
            lines.append(body[: min(1200, per_source_chars)])
    return "\n".join(lines)
